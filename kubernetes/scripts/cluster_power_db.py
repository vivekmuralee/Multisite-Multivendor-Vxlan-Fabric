#!/usr/bin/env python3
"""Incident log for cluster-power.sh and the cluster-power agent (SQLite).

Default database: ~/.local/state/cluster-power/cluster-power.db (override: CLUSTER_POWER_DB).

Tables
  runs      one row per shutdown/startup/validate/remediate invocation
  failures  each failing check (final pass of a validation phase) and script errors
  fixes     each remediation step: who did it, what, why, the command, outcome and output
  findings  root-cause notes / open issues recorded by the agent, open or resolved
  events    startup milestones (api_ready, nodes_ready, ...) and transient check failures
            (failed during the wait, then recovered on their own), with seconds from run start
  k8s_warnings  Kubernetes Warning events raised during a startup (copied before they expire)

Writers (used by the script and the agent; --run defaults to the latest run)
  run-start --action A [--actor script|agent|user]           -> prints run id
  run-end   --run ID --rc N [--detail TEXT]
  failure   [--run ID] --phase P --check C --detail D
  fix       [--run ID] --actor A --check C --target T --action TEXT --reason TEXT
            [--command CMD] --outcome ok|failed [--output TEXT]
  finding   [--run ID] --check C --cause TEXT [--recommendation TEXT] [--status open|resolved]
  resolve   --finding ID [--note TEXT]
  event     [--run ID] --name N [--check C] [--seconds S] [--detail TEXT]
  k8s-warnings [--run ID]   reads `kubectl get events -A -o json` on stdin, keeps
            type=Warning events seen since the run started

Readers
  history [--last N]        recent runs with their failures, fixes and findings
  open                      findings still open
  query "SELECT ..."        read-only SQL (the database is opened read-only)
  report [--run ID] [--history N] [--write]
                            Markdown startup summary for one startup run (default: latest
                            startup) plus a comparison of the last N startups; --write saves
                            it under reports/ next to the DB and updates reports/latest.md
"""
import argparse
import os
import sqlite3
import sys
from datetime import datetime, timezone

DB = os.environ.get("CLUSTER_POWER_DB",
                    os.path.expanduser("~/.local/state/cluster-power/cluster-power.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, ended_at TEXT,
  action TEXT NOT NULL, actor TEXT NOT NULL DEFAULT 'script',
  result TEXT NOT NULL DEFAULT 'running', exit_code INTEGER, detail TEXT);
CREATE TABLE IF NOT EXISTS failures (
  id INTEGER PRIMARY KEY, run_id INTEGER REFERENCES runs(id), ts TEXT NOT NULL,
  phase TEXT, check_name TEXT NOT NULL, detail TEXT);
CREATE TABLE IF NOT EXISTS fixes (
  id INTEGER PRIMARY KEY, run_id INTEGER REFERENCES runs(id), ts TEXT NOT NULL,
  actor TEXT NOT NULL, check_name TEXT, target TEXT, action TEXT NOT NULL, reason TEXT,
  command TEXT, outcome TEXT NOT NULL, output TEXT);
CREATE TABLE IF NOT EXISTS findings (
  id INTEGER PRIMARY KEY, run_id INTEGER REFERENCES runs(id), ts TEXT NOT NULL,
  check_name TEXT, cause TEXT NOT NULL, recommendation TEXT,
  status TEXT NOT NULL DEFAULT 'open', resolved_at TEXT, resolution TEXT);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, run_id INTEGER REFERENCES runs(id), ts TEXT NOT NULL,
  name TEXT NOT NULL, check_name TEXT, seconds REAL, detail TEXT);
CREATE TABLE IF NOT EXISTS k8s_warnings (
  id INTEGER PRIMARY KEY, run_id INTEGER REFERENCES runs(id), reason TEXT, kind TEXT,
  namespace TEXT, object TEXT, count INTEGER, first_seen TEXT, last_seen TEXT, message TEXT);
CREATE INDEX IF NOT EXISTS failures_check ON failures(check_name);
CREATE INDEX IF NOT EXISTS fixes_check ON fixes(check_name);
"""


def now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def connect(readonly=False):
    if readonly:
        if not os.path.exists(DB):
            sys.exit(f"no database yet at {DB}")
        return sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=10)
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    con = sqlite3.connect(DB, timeout=10)
    con.executescript(SCHEMA)
    return con


def latest_run(con):
    row = con.execute("SELECT max(id) FROM runs").fetchone()
    if not row or row[0] is None:
        return con.execute("INSERT INTO runs(started_at, action, actor) VALUES (?,?,?)",
                           (now(), "manual", "agent")).lastrowid
    return row[0]


def clip(s, n=4000):
    return None if s is None else (s if len(s) <= n else s[:n] + " …[truncated]")


def parse_ts(s):
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def secs(a, b):
    return int((parse_ts(b) - parse_ts(a)).total_seconds()) if a and b else None


def fmt_s(n):
    return "—" if n is None else (f"{n // 60}m{n % 60:02d}s" if n >= 60 else f"{n}s")


def md_table(head, rows):
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join("" if v is None else str(v).replace("|", "\\|").replace("\n", " ") for v in r) + " |"
            for r in rows]
    return "\n".join(out)


def startup_stats(con, rid):
    r = con.execute("SELECT started_at, ended_at, result, actor FROM runs WHERE id=?", (rid,)).fetchone()
    ev = {n: t for n, t in con.execute("SELECT name, min(ts) FROM events WHERE run_id=? GROUP BY name", (rid,))}
    return {
        "run": rid, "started": r[0], "ended": r[1], "result": r[2], "actor": r[3],
        "total": secs(r[0], r[1]),
        "api": secs(r[0], ev.get("api_ready")), "nodes": secs(r[0], ev.get("nodes_ready")),
        "ready": secs(r[0], ev.get("validation_ready")),
        "transient": con.execute("SELECT count(*) FROM events WHERE run_id=? AND name='transient' "
                                 "AND coalesce(check_name,'') NOT LIKE 'ubuntu-server:%'", (rid,)).fetchone()[0],
        "failures": con.execute("SELECT count(*) FROM failures WHERE run_id=? "
                                "AND check_name NOT LIKE 'ubuntu-server:%'", (rid,)).fetchone()[0],
        "us_result": (con.execute("SELECT detail FROM events WHERE run_id=? AND name='ubuntu_server_subtask' "
                                  "ORDER BY id DESC LIMIT 1", (rid,)).fetchone() or ["—"])[0],
        "us_ready": secs(r[0], ev.get("ubuntu_server_ready")),
        "fixes": con.execute("SELECT count(*) FROM fixes WHERE run_id=?", (rid,)).fetchone()[0],
        "warnings": con.execute("SELECT coalesce(sum(count),0) FROM k8s_warnings WHERE run_id=?", (rid,)).fetchone()[0],
    }


def report(con, rid, history):
    rid = rid or con.execute("SELECT max(id) FROM runs WHERE action='startup'").fetchone()[0]
    if rid is None:
        return "No startup runs recorded yet."
    st = startup_stats(con, rid)
    L = [f"# Kube cluster startup report — run {rid}", "",
         f"- **Result:** {st['result']}  (started by {st['actor']})",
         f"- **Started:** {st['started']}   **Finished:** {st['ended'] or 'still running'}"
         f"   **Total:** {fmt_s(st['total'])}",
         f"- **ubuntu-server sub-task:** {st['us_result']}"
         + (f" (ready at +{fmt_s(st['us_ready'])})" if st['us_ready'] is not None else ""),
         f"- **Summary (kube cluster):** {st['transient']} check(s) recovered on their own, {st['failures']} failure(s) left at the end "
         f"of a phase, {st['fixes']} fix(es) applied, {st['warnings']} Kubernetes warning event(s)", ""]

    L += ["## Timeline", ""]
    rows = [(e[0][11:19], f"+{fmt_s(secs(st['started'], e[0]))}", e[1], e[2] or "")
            for e in con.execute("SELECT ts, name, detail FROM events WHERE run_id=? AND name!='transient' ORDER BY id", (rid,))]
    L += [md_table(["Time", "Since start", "Milestone", "Detail"], rows) if rows else "_no milestones recorded_", ""]

    L += ["## Checks that were slow to pass (recovered without a fix)", ""]
    rows = list(con.execute("SELECT check_name, seconds, detail FROM events WHERE run_id=? AND name='transient' "
                     "AND coalesce(check_name,'') NOT LIKE 'ubuntu-server:%' ORDER BY seconds DESC", (rid,)))
    L += [md_table(["Check", "Failing for", "Last error while failing"], [(c, fmt_s(int(s or 0)), d) for c, s, d in rows])
          if rows else "_none_", ""]

    L += ["## Failures", ""]
    rows = list(con.execute("SELECT ts, phase, check_name, detail FROM failures WHERE run_id=? "
                            "AND check_name NOT LIKE 'ubuntu-server:%' ORDER BY id", (rid,)))
    L += [md_table(["Time", "Phase", "Check", "Detail"], [(t[11:19], p, c, d) for t, p, c, d in rows]) if rows else "_none_", ""]

    us_ev = list(con.execute("SELECT ts, name, detail FROM events WHERE run_id=? AND (name LIKE 'ubuntu_server%' "
                             "OR (name='transient' AND check_name LIKE 'ubuntu-server:%')) ORDER BY id", (rid,)))
    us_fail = list(con.execute("SELECT ts, phase, check_name, detail FROM failures WHERE run_id=? "
                               "AND check_name LIKE 'ubuntu-server:%' ORDER BY id", (rid,)))
    if us_ev or us_fail:
        L += ["## Sub-task: ubuntu-server (Kubespray + Rancher)", "",
              f"**Result:** {st['us_result']}. This sub-task does not decide the GNS3 go/no-go.", ""]
        rows = [(t[11:19], f"+{fmt_s(secs(st['started'], t))}", n, d or "") for t, n, d in us_ev if n != "transient"]
        if rows:
            L += [md_table(["Time", "Since start", "Milestone", "Detail"], rows), ""]
        rows = list(con.execute("SELECT check_name, seconds, detail FROM events WHERE run_id=? AND name='transient' "
                                "AND check_name LIKE 'ubuntu-server:%' ORDER BY seconds DESC", (rid,)))
        if rows:
            L += ["**Slow to pass (recovered without a fix)**", "",
                  md_table(["Check", "Failing for", "Last error while failing"], [(c, fmt_s(int(x or 0)), d) for c, x, d in rows]), ""]
        if us_fail:
            L += ["**Failures**", "", md_table(["Time", "Phase", "Check", "Detail"], [(t[11:19], p, c, d) for t, p, c, d in us_fail]), ""]

    L += ["## Fixes applied", ""]
    rows = list(con.execute("SELECT ts, actor, action, reason, outcome FROM fixes WHERE run_id=? ORDER BY id", (rid,)))
    L += [md_table(["Time", "By", "Action", "Reason", "Outcome"], [(t[11:19], *r) for t, *r in rows]) if rows else "_none_", ""]

    L += ["## Findings", ""]
    rows = list(con.execute("SELECT id, check_name, cause, recommendation, status FROM findings WHERE run_id=? ORDER BY id", (rid,)))
    L += [md_table(["#", "Check", "Cause", "Recommendation", "Status"], rows) if rows else "_none_", ""]

    L += ["## Kubernetes warning events during the power-up", ""]
    rows = list(con.execute(
        "SELECT reason, sum(count), count(DISTINCT coalesce(namespace||'/', '')||object), "
        "group_concat(DISTINCT coalesce(namespace||'/', '')||object), max(message) "
        "FROM k8s_warnings WHERE run_id=? GROUP BY reason ORDER BY sum(count) DESC", (rid,)))
    if rows:
        L += [md_table(["Reason", "Events", "Objects", "Objects (sample)", "Example message"],
                       [(r, n, o, ", ".join((objs or "").split(",")[:4]) + (" …" if o > 4 else ""), (m or "")[:160])
                        for r, n, o, objs, m in rows]), "",
              "_Probe failures (`Unhealthy`) and `BackOff` right after boot are normal while apps start; "
              "they matter when they repeat across startups or the run ends NOT_READY._", ""]
    else:
        L += ["_none captured_", ""]

    runs = [r[0] for r in con.execute("SELECT id FROM runs WHERE action='startup' AND id<=? ORDER BY id DESC LIMIT ?",
                                      (rid, history))]
    L += [f"## Last {len(runs)} startup(s)", ""]
    rows = []
    for r in reversed(runs):
        s = startup_stats(con, r)
        rows.append((s["run"], s["started"][:16].replace("T", " "), s["result"], fmt_s(s["total"]), fmt_s(s["api"]),
                     fmt_s(s["nodes"]), fmt_s(s["ready"]), s["transient"], s["failures"], s["fixes"], s["warnings"],
                     (s["us_result"] or "—").split(":")[0] + (f" (+{fmt_s(s['us_ready'])})" if s["us_ready"] is not None else "")))
    L += [md_table(["Run", "Started", "Result", "Total", "API up", "Nodes Ready", "READY", "Slow checks",
                    "Failures", "Fixes", "K8s warnings", "ubuntu-server"], rows), ""]

    if len(runs) > 1:
        ph = ",".join("?" * len(runs))
        L += ["## Recurring issues across these startups", ""]
        rows = list(con.execute(f"""
            SELECT check_name, count(DISTINCT run_id) AS n, group_concat(DISTINCT kind) FROM (
              SELECT run_id, check_name, 'slow' AS kind FROM events WHERE name='transient' AND run_id IN ({ph})
              UNION ALL SELECT run_id, check_name, 'failed' FROM failures WHERE run_id IN ({ph}))
            GROUP BY check_name HAVING n > 1 ORDER BY n DESC""", runs + runs))
        L += [md_table(["Check", "Startups affected", "How"], [(c, f"{n}/{len(runs)}", k) for c, n, k in rows])
              if rows else "_no check failed or was slow in more than one startup_", ""]
        rows = list(con.execute(f"""
            SELECT reason, coalesce(namespace||'/', '')||object, count(DISTINCT run_id) n, sum(count)
            FROM k8s_warnings WHERE run_id IN ({ph}) AND reason NOT IN ('Rebooted')
            GROUP BY 1, 2 HAVING n > 1 ORDER BY n DESC, 4 DESC LIMIT 15""", runs))
        L += ["**Warning events seen in more than one startup**", "",
              md_table(["Reason", "Object", "Startups", "Events"], [(r, o, f"{n}/{len(runs)}", c) for r, o, n, c in rows])
              if rows else "_none_", ""]
        rows = list(con.execute(f"SELECT action, count(*) FROM fixes WHERE run_id IN ({ph}) GROUP BY action HAVING count(*) > 1 "
                                "ORDER BY 2 DESC", runs))
        if rows:
            L += ["**Fixes needed more than once**", "", md_table(["Fix", "Times"], rows), ""]
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("run-start"); p.add_argument("--action", required=True); p.add_argument("--actor", default="script")
    p = sp.add_parser("run-end"); p.add_argument("--run", type=int, required=True); p.add_argument("--rc", type=int, required=True); p.add_argument("--detail")
    p = sp.add_parser("failure"); p.add_argument("--run", type=int); p.add_argument("--phase"); p.add_argument("--check", required=True); p.add_argument("--detail")
    p = sp.add_parser("fix")
    for a in ("--check", "--target", "--reason", "--command", "--output"):
        p.add_argument(a)
    p.add_argument("--run", type=int); p.add_argument("--actor", default="script")
    p.add_argument("--action", required=True); p.add_argument("--outcome", required=True, choices=["ok", "failed"])
    p = sp.add_parser("finding"); p.add_argument("--run", type=int); p.add_argument("--check"); p.add_argument("--cause", required=True)
    p.add_argument("--recommendation"); p.add_argument("--status", default="open", choices=["open", "resolved"])
    p = sp.add_parser("resolve"); p.add_argument("--finding", type=int, required=True); p.add_argument("--note")
    p = sp.add_parser("event"); p.add_argument("--run", type=int); p.add_argument("--name", required=True)
    p.add_argument("--check"); p.add_argument("--seconds", type=float); p.add_argument("--detail")
    p = sp.add_parser("k8s-warnings"); p.add_argument("--run", type=int)
    p = sp.add_parser("report"); p.add_argument("--run", type=int); p.add_argument("--history", type=int, default=10)
    p.add_argument("--write", action="store_true")
    p = sp.add_parser("history"); p.add_argument("--last", type=int, default=5)
    sp.add_parser("open")
    p = sp.add_parser("query"); p.add_argument("sql")
    a = ap.parse_args()

    if a.cmd == "report":
        con = connect()   # read/write only so --write can create the reports dir next to the DB
        text = report(con, a.run, a.history)
        if a.write:
            rid = a.run or con.execute("SELECT max(id) FROM runs WHERE action='startup'").fetchone()[0]
            d = os.path.join(os.path.dirname(DB), "reports"); os.makedirs(d, exist_ok=True)
            started = con.execute("SELECT started_at FROM runs WHERE id=?", (rid,)).fetchone()[0]
            path = os.path.join(d, f"startup-{started[:10]}-run{rid}.md")
            open(path, "w").write(text)
            latest = os.path.join(d, "latest.md")
            if os.path.lexists(latest): os.remove(latest)
            os.symlink(os.path.basename(path), latest)
            print(path)
        else:
            print(text)
        return

    if a.cmd in ("history", "open", "query"):
        con = connect(readonly=True)
        if a.cmd == "query":
            cur = con.execute(a.sql)
            cols = [d[0] for d in cur.description or []]
            print("\t".join(cols))
            for r in cur:
                print("\t".join("" if v is None else str(v) for v in r))
        elif a.cmd == "open":
            for r in con.execute("SELECT id, run_id, ts, check_name, cause, recommendation FROM findings "
                                 "WHERE status='open' ORDER BY id"):
                print(f"#{r[0]} run {r[1]} {r[2]} [{r[3]}]\n   cause: {r[4]}\n   recommend: {r[5]}")
        else:
            runs = con.execute("SELECT id, started_at, ended_at, action, actor, result, detail FROM runs "
                               "ORDER BY id DESC LIMIT ?", (a.last,)).fetchall()
            for r in reversed(runs):
                print(f"=== run {r[0]}  {r[3]} by {r[4]}  {r[1]} -> {r[2] or '…'}  result={r[5]}"
                      + (f"  ({r[6]})" if r[6] else ""))
                for f in con.execute("SELECT ts, phase, check_name, detail FROM failures WHERE run_id=? ORDER BY id", (r[0],)):
                    print(f"  FAIL  {f[0][11:19]} [{f[1]}] {f[2]}: {f[3]}")
                for f in con.execute("SELECT ts, actor, action, reason, outcome FROM fixes WHERE run_id=? ORDER BY id", (r[0],)):
                    print(f"  FIX   {f[0][11:19]} ({f[1]}) {f[2]} — {f[3] or ''} => {f[4]}")
                for f in con.execute("SELECT id, check_name, cause, recommendation, status FROM findings WHERE run_id=? ORDER BY id", (r[0],)):
                    print(f"  NOTE  #{f[0]} [{f[1]}] {f[2]} | {f[3] or ''} ({f[4]})")
        return

    con = connect()
    with con:
        if a.cmd == "run-start":
            print(con.execute("INSERT INTO runs(started_at, action, actor) VALUES (?,?,?)",
                              (now(), a.action, a.actor)).lastrowid)
        elif a.cmd == "run-end":
            action = con.execute("SELECT action FROM runs WHERE id=?", (a.run,)).fetchone()
            action = action[0] if action else ""
            if action in ("startup", "validate", "remediate"):
                result = "READY" if a.rc == 0 else "NOT_READY"
            else:
                result = "OK" if a.rc == 0 else "FAILED"
            con.execute("UPDATE runs SET ended_at=?, exit_code=?, result=?, detail=coalesce(?, detail) WHERE id=?",
                        (now(), a.rc, result, a.detail, a.run))
        elif a.cmd == "failure":
            con.execute("INSERT INTO failures(run_id, ts, phase, check_name, detail) VALUES (?,?,?,?,?)",
                        (a.run or latest_run(con), now(), a.phase, a.check, clip(a.detail)))
        elif a.cmd == "fix":
            con.execute("INSERT INTO fixes(run_id, ts, actor, check_name, target, action, reason, command, outcome, output) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (a.run or latest_run(con), now(), a.actor, a.check, a.target, a.action, a.reason,
                         a.command, a.outcome, clip(a.output)))
        elif a.cmd == "finding":
            fid = con.execute("INSERT INTO findings(run_id, ts, check_name, cause, recommendation, status) VALUES (?,?,?,?,?,?)",
                              (a.run or latest_run(con), now(), a.check, a.cause, a.recommendation, a.status)).lastrowid
            print(fid)
        elif a.cmd == "event":
            con.execute("INSERT INTO events(run_id, ts, name, check_name, seconds, detail) VALUES (?,?,?,?,?,?)",
                        (a.run or latest_run(con), now(), a.name, a.check, a.seconds, clip(a.detail)))
        elif a.cmd == "k8s-warnings":
            rid = a.run or latest_run(con)
            since = parse_ts(con.execute("SELECT started_at FROM runs WHERE id=?", (rid,)).fetchone()[0])
            import json
            n = 0
            for e in json.load(sys.stdin).get("items", []):
                if e.get("type") != "Warning":
                    continue
                last = e.get("lastTimestamp") or (e.get("series") or {}).get("lastObservedTime") or e.get("eventTime")
                first = e.get("firstTimestamp") or e.get("eventTime") or last
                if not last or parse_ts(last) < since:
                    continue
                o = e.get("involvedObject", {})
                con.execute("INSERT INTO k8s_warnings(run_id, reason, kind, namespace, object, count, first_seen, last_seen, message) "
                            "VALUES (?,?,?,?,?,?,?,?,?)",
                            (rid, e.get("reason"), o.get("kind"), o.get("namespace"), o.get("name"),
                             e.get("count") or (e.get("series") or {}).get("count") or 1, first, last,
                             clip((e.get("message") or "").strip(), 500)))
                n += 1
            print(n)
        elif a.cmd == "resolve":
            con.execute("UPDATE findings SET status='resolved', resolved_at=?, resolution=? WHERE id=?",
                        (now(), a.note, a.finding))


if __name__ == "__main__":
    main()
