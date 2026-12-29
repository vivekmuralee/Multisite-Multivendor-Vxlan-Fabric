#!/usr/bin/env bash
# Graceful power control for the 6-node kubeadm lab cluster (libvirt VMs on this host).
#
#   cluster-power.sh status     VM state, node state, pods that are not healthy
#   cluster-power.sh shutdown   stop every application tier by tier, cordon, power off workers, then masters
#   cluster-power.sh startup    power on masters, wait for the API, workers, uncordon, restore apps (reverse tiers),
#                               then validate (exit 0 only when every service check passes)
#   cluster-power.sh validate [--wait SECONDS]   service health checks, PASS/FAIL per service
#   cluster-power.sh remediate  apply the safe fixes below for whatever is failing, then validate
#                               (startup runs up to 3 remediation rounds by itself)
#   cluster-power.sh history [--last N]   failures, fixes and findings from the incident DB
#   cluster-power.sh report [--run ID]    startup summary (timeline, slow checks, failures, fixes,
#                               k8s warnings, comparison with earlier startups). Written
#                               automatically after every startup to
#                               ~/.local/state/cluster-power/reports/ (latest.md = newest)
#
# Every shutdown/startup/validate/remediate run, failing check and fix is recorded in SQLite
# (~/.local/state/cluster-power/cluster-power.db); see cluster_power_db.py.
#
# ubuntu-server VM (Kubespray cluster + Rancher), three modes:
#   startup (default)        sub-task: started first, checked in its own section; its result is
#                            reported separately and does NOT decide READY / the GNS3 go
#   --with-ubuntu-server     required: started first / shut down last, its checks decide READY
#   (or INCLUDE_UBUNTU_SERVER=1)
#   --without-ubuntu-server  off: never powered; on startup the sub-task is skipped
#   other actions, default   off: never powered; checks run as WARN only while it is up
# On a host reboot libvirt-guests shuts ubuntu-server down; the startup sub-task brings it back.
#
# Only the kubemaster-* / kubeworker-* VMs (and ubuntu-server with the option) are touched.
# GNS3 and anything else on the host are left alone. Kubelet graceful node shutdown is off on the nodes
# (shutdownGracePeriod: 0s), so before power-off every application is scaled to 0 here, tier by tier
# (apps, Prometheus/Alertmanager, operators, data stores, fabric services), and each tier's pods are
# given time to exit cleanly. Startup restores them in reverse order (see app_plan).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export KUBECONFIG="${KUBECONFIG_OVERRIDE:-$SCRIPT_DIR/../artifacts/kubeconfig}"
export LIBVIRT_DEFAULT_URI="${LIBVIRT_DEFAULT_URI:-qemu:///system}"

MASTERS=(kubemaster-1 kubemaster-2 kubemaster-3)
WORKERS=(kubeworker-1 kubeworker-2 kubeworker-3)
# Applications stopped before power-off and restored on startup: every Deployment / StatefulSet
# (and Prometheus / Alertmanager resources) outside the system namespaces below. The replica count
# is saved in ANNOTATION on the object. Tiers (stop 1->5, start 5->1):
#   1 apps   2 Prometheus/Alertmanager (operator CRs)   3 operators   4 data stores   5 fabric services
SYSTEM_NS_RE='^(kube-system|kube-public|kube-node-lease|calico-system|calico-apiserver|tigera-operator|metallb-system|cert-manager|local-path-storage|cattle-.*|fleet-.*)$'
DATA_RE='(postgres|valkey|redis|mysql|mariadb|memcached|mongo)'
FABRIC_NS_RE='^(netsvc|aaa|traefik)$'
TIER_NAMES=([1]="apps" [2]="Prometheus/Alertmanager" [3]="operators" [4]="data stores" [5]="fabric services")
APP_STOP_TIMEOUT=${APP_STOP_TIMEOUT:-300}    # per tier: wait for its pods to exit
APP_START_TIMEOUT=${APP_START_TIMEOUT:-600}  # per workload on startup: wait until all its replicas are ready
# start order inside the fabric tier (others: StatefulSets first, then by namespace/name)
FABRIC_ORDER=(netsvc/dns netsvc/ntp aaa/tacacs traefik/traefik)
ANNOTATION="lab.internal/replicas-before-shutdown"
VM_SHUTDOWN_TIMEOUT=${VM_SHUTDOWN_TIMEOUT:-240}
API_TIMEOUT=${API_TIMEOUT:-600}
NODE_TIMEOUT=${NODE_TIMEOUT:-600}
VALIDATE_TIMEOUT=${VALIDATE_TIMEOUT:-900}

# ubuntu-server: single-node Kubespray cluster running Rancher (manages this cluster as kube-lab)
US_VM=ubuntu-server
US_IP=192.168.122.100
US_KUBECONFIG=${US_KUBECONFIG:-$HOME/kubespray-lab/inventory/artifacts/admin.conf}
RANCHER_URL=https://rancher.lab.internal
RANCHER_CLUSTER_ID=c-m-mvwvt5w7     # kube-lab in Rancher
US_EXTRA_WAIT=${US_EXTRA_WAIT:-300}  # sub-task: extra wait for ubuntu-server after the cluster is READY
US_MODE=""
[[ "${INCLUDE_UBUNTU_SERVER:-0}" == 1 ]] && US_MODE=required
ARGS=()
for a in "$@"; do
  case "$a" in
    --with-ubuntu-server)    US_MODE=required ;;
    --without-ubuntu-server) US_MODE=off ;;
    *) ARGS+=("$a") ;;
  esac
done
set -- "${ARGS[@]+"${ARGS[@]}"}"
[[ -z "$US_MODE" ]] && { [[ "${1:-}" == startup ]] && US_MODE=subtask || US_MODE=off; }
us_included() { [[ "$US_MODE" != off ]]; }      # ubuntu-server is powered by this run
us_required() { [[ "$US_MODE" == required ]]; } # its checks decide READY
us_subtask()  { [[ "$US_MODE" == subtask ]]; }  # its checks are reported as a separate sub-task
US_FAILS=(); US_CHECKED=0

if command -v kubectl >/dev/null 2>&1; then KUBECTL=kubectl
elif [[ -x "$HOME/kubespray-lab/inventory/artifacts/kubectl" ]]; then KUBECTL="$HOME/kubespray-lab/inventory/artifacts/kubectl"
else echo "ERROR: no kubectl found" >&2; exit 1; fi
k() { "$KUBECTL" --request-timeout=15s "$@"; }
ks() { "$KUBECTL" --kubeconfig "$US_KUBECONFIG" --request-timeout=15s "$@"; }   # ubuntu-server cluster

log()  { printf '%s  %s\n' "$(date +%H:%M:%S)" "$*"; }

# Incident database (SQLite, see cluster_power_db.py). Logging never breaks a power operation.
RUN_ID=""
db() { python3 -I "$SCRIPT_DIR/cluster_power_db.py" "$@" 2>/dev/null || true; }
fail() {
  log "ERROR: $*" >&2
  [[ -n "$RUN_ID" ]] && db failure --run "$RUN_ID" --phase "${VALIDATE_PHASE:-$ACTION}" --check error --detail "$*"
  exit 1
}

# ev NAME [DETAIL]: startup milestone in the incident DB (times are taken by the DB)
ev() { [[ -n "$RUN_ID" ]] && db event --run "$RUN_ID" --name "$1" --detail "${2:-}"; return 0; }

vm_state() { virsh domstate "$1" 2>/dev/null | head -1; }

api_up() { k get --raw=/readyz >/dev/null 2>&1; }

# app_plan: one line per application workload, sorted by tier:
#   TIER KIND NAMESPACE NAME REPLICAS SAVED     (KIND deploy|sts|prometheus|alertmanager, SAVED "-" if none)
# StatefulSets owned by a Prometheus/Alertmanager resource are left to the operator.
app_plan() {
  { k get deploy,sts -A -o json; echo; k get prometheus,alertmanager -A -o json 2>/dev/null || echo '{"items":[]}'; } |
  SYS="$SYSTEM_NS_RE" DATA="$DATA_RE" FAB="$FABRIC_NS_RE" ANN="$ANNOTATION" ORDER="${FABRIC_ORDER[*]}" python3 -c '
import json, os, re, sys
txt, dec, i, items = sys.stdin.read(), json.JSONDecoder(), 0, []
while True:
    while i < len(txt) and txt[i].isspace(): i += 1
    if i >= len(txt): break
    obj, i = dec.raw_decode(txt, i); items += obj.get("items", [])
short = {"Deployment": "deploy", "StatefulSet": "sts", "Prometheus": "prometheus", "Alertmanager": "alertmanager"}
rows = []
for o in items:
    kind, m = o.get("kind"), o["metadata"]
    ns, name = m["namespace"], m["name"]
    if kind not in short or re.match(os.environ["SYS"], ns): continue
    if kind == "StatefulSet" and {r.get("kind") for r in m.get("ownerReferences", [])} & {"Prometheus", "Alertmanager"}: continue
    rep = o.get("spec", {}).get("replicas")
    rep = 1 if rep is None else rep
    saved = (m.get("annotations") or {}).get(os.environ["ANN"]) or "-"
    if kind in ("Prometheus", "Alertmanager"): tier = 2
    elif kind == "Deployment" and re.search(r"(^|-)operator$", name): tier = 3
    elif kind == "StatefulSet" or re.search(os.environ["DATA"], name): tier = 4
    elif re.match(os.environ["FAB"], ns): tier = 5
    else: tier = 1
    order = os.environ["ORDER"].split()
    rank = order.index(f"{ns}/{name}") if f"{ns}/{name}" in order else len(order)
    rank = rank * 2 + (0 if kind == "StatefulSet" else 1)       # StatefulSets (databases) before Deployments
    rows.append((tier, rank, ns, name, short[kind], rep, saved))
for t, _, ns, name, kind, rep, saved in sorted(rows): print(t, kind, ns, name, rep, saved)
'
}
# scale_app KIND NS NAME N  (operator CRs are scaled through spec.replicas)
scale_app() {
  case "$1" in
    deploy|sts) k -n "$2" scale "$1/$3" --replicas="$4" >/dev/null ;;
    *) k -n "$2" patch "$1" "$3" --type merge -p "{\"spec\":{\"replicas\":$4}}" >/dev/null ;;
  esac
}
# app_selector KIND NS NAME -> label selector of its pods (for a CR: of the StatefulSet it owns)
app_selector() {
  local kind=$1 name=$3
  case "$kind" in prometheus|alertmanager) name="$kind-$name"; kind=sts ;; esac
  k -n "$2" get "$kind" "$name" -o go-template='{{range $k,$v := .spec.selector.matchLabels}}{{$k}}={{$v}},{{end}}' 2>/dev/null | sed 's/,$//'
}

# stop_apps: scale every application to 0, tier by tier, waiting for each tier's pods to exit.
stop_apps() {
  local plan tier kind ns name rep saved sel end left
  plan=$(app_plan) || { log "WARNING: could not list applications; skipping app shutdown"; return 0; }
  for tier in 1 2 3 4 5; do
    local -a sels=() names=()
    while read -r -u 3 t kind ns name rep saved; do
      [[ "$t" == "$tier" ]] || continue
      if (( rep > 0 )); then
        k -n "$ns" annotate "$kind" "$name" --overwrite "$ANNOTATION=$rep" >/dev/null
        scale_app "$kind" "$ns" "$name" 0
        names+=("$ns/$name($rep)")
      elif [[ "$saved" == "-" ]]; then
        continue                      # already 0 by choice: stays 0 after startup
      fi
      sel=$(app_selector "$kind" "$ns" "$name"); [[ -n "$sel" ]] && sels+=("$ns|$sel")
    done 3<<<"$plan"
    (( ${#names[@]} )) || continue
    log "stopping tier $tier (${TIER_NAMES[$tier]}): ${names[*]}"
    end=$((SECONDS + APP_STOP_TIMEOUT))
    for sel in "${sels[@]}"; do
      ns=${sel%%|*}; sel=${sel#*|}
      left=$(( end - SECONDS )); (( left < 5 )) && left=5
      [[ -z "$(k -n "$ns" get pods -l "$sel" -o name 2>/dev/null)" ]] && continue
      k -n "$ns" wait pod -l "$sel" --for=delete --timeout="${left}s" >/dev/null 2>&1 \
        || log "WARNING: $ns pods ($sel) still present after ${APP_STOP_TIMEOUT}s; continuing"
    done
    log "tier $tier stopped"
  done
}

# wait_app_ready KIND NS NAME WANT: wait until WANT replicas are ready (for a Prometheus or
# Alertmanager resource: the StatefulSet its operator manages). Returns 1 after APP_START_TIMEOUT.
wait_app_ready() {
  local kind=$1 ns=$2 name=$3 want=$4 end=$((SECONDS + APP_START_TIMEOUT)) ready
  case "$kind" in prometheus|alertmanager) name="$kind-$name"; kind=sts ;; esac
  while :; do
    ready=$(k -n "$ns" get "$kind" "$name" -o jsonpath='{.status.readyReplicas}' 2>/dev/null || true)
    (( ${ready:-0} >= want )) && return 0
    (( SECONDS > end )) && return 1
    sleep 5
  done
}

# restore_apps: start the applications that have a saved replica count ONE AT A TIME, tier 5 -> 1
# (fabric services, data stores, operators, Prometheus/Alertmanager, apps). Each must have all
# its replicas ready before the next one starts; after APP_START_TIMEOUT it is logged as a
# WARNING and the next one starts anyway (validation reports what is still down).
restore_apps() {
  local plan tier kind ns name rep saved t0 secs n=0 slow=()
  plan=$(app_plan) || { log "WARNING: could not list applications; nothing restored"; return 0; }
  for tier in 5 4 3 2 1; do
    local first=1
    while read -r -u 3 t kind ns name rep saved; do
      [[ "$t" == "$tier" && "$saved" != "-" ]] || continue
      (( first )) && { log "starting tier $tier (${TIER_NAMES[$tier]})"; first=0; }
      t0=$SECONDS
      if ! restore_replicas "$kind" "$ns" "$name" "$saved"; then
        log "WARNING: could not scale $kind $ns/$name to $saved"; slow+=("$ns/$name"); continue
      fi
      if wait_app_ready "$kind" "$ns" "$name" "$saved"; then
        secs=$((SECONDS - t0))
        log "  $ns/$name ready ($saved/$saved) in ${secs}s"
        ev app_restored "tier $tier $ns/$name replicas 0 -> $saved, ready in ${secs}s"
      else
        log "  WARNING: $ns/$name not ready after ${APP_START_TIMEOUT}s; starting the next one (validation will report it)"
        ev app_restored "tier $tier $ns/$name replicas 0 -> $saved, NOT ready after ${APP_START_TIMEOUT}s"
        slow+=("$ns/$name")
      fi
      n=$((n + 1))
    done 3<<<"$plan"
  done
  (( n )) && log "applications started: $n$( (( ${#slow[@]} )) && echo ", not ready in time: ${slow[*]}")"
  return 0
}

wait_api() {
  local end=$((SECONDS + API_TIMEOUT))
  until api_up; do
    (( SECONDS > end )) && fail "API at 192.168.122.90:6443 not ready after ${API_TIMEOUT}s"
    sleep 5
  done
  log "API server is ready"
}

wait_nodes_ready() {
  local end=$((SECONDS + NODE_TIMEOUT)) notready
  while :; do
    notready=$(k get nodes --no-headers 2>/dev/null | awk '$2 !~ /^Ready/ {print $1}' | xargs)
    [[ -z "$notready" ]] && k get nodes --no-headers >/dev/null 2>&1 && break
    (( SECONDS > end )) && fail "nodes not Ready after ${NODE_TIMEOUT}s: $notready"
    sleep 5
  done
  log "all nodes Ready"
}

shutdown_vms() {
  local vm end pending
  for vm in "$@"; do
    if [[ "$(vm_state "$vm")" == "running" ]]; then
      log "virsh shutdown $vm"; virsh shutdown "$vm" >/dev/null
    else
      log "$vm is already $(vm_state "$vm")"
    fi
  done
  end=$((SECONDS + VM_SHUTDOWN_TIMEOUT))
  while :; do
    pending=()
    for vm in "$@"; do [[ "$(vm_state "$vm")" == "shut off" ]] || pending+=("$vm"); done
    (( ${#pending[@]} == 0 )) && break
    (( SECONDS > end )) && fail "still running after ${VM_SHUTDOWN_TIMEOUT}s: ${pending[*]} (inspect them; force with: virsh destroy <vm>)"
    sleep 5
  done
  log "shut off: $*"
}

start_vms() {
  local vm
  for vm in "$@"; do
    if [[ "$(vm_state "$vm")" == "running" ]]; then log "$vm already running"
    else log "virsh start $vm"; virsh start "$vm" >/dev/null; fi
  done
}

cmd_status() {
  echo "== VMs"
  for vm in "${MASTERS[@]}" "${WORKERS[@]}"; do printf '  %-14s %s\n' "$vm" "$(vm_state "$vm")"; done
  printf '  %-14s %s  (%s)\n' "$US_VM" "$(vm_state "$US_VM")" \
    "$(us_included && echo "mode: $US_MODE" || echo "not managed by this command; startup brings it up as a sub-task")"
  echo "== Nodes"
  if api_up; then
    k get nodes -o wide | sed 's/^/  /'
    echo "== Pods not Running/Completed"
    k get pods -A --no-headers | awk '$4 != "Running" && $4 != "Completed" {print "  "$0}' || true
    echo "== Applications stopped for a shutdown (saved replica counts, restored on startup)"
    app_plan | awk '$6 != "-" {printf "  tier %s  %-13s %s/%s  replicas=%s saved=%s\n", $1, $2, $3, $4, $5, $6; n++}
                    END {if (!n) print "  none"}' || true
  else
    echo "  API not reachable"
  fi
}

cmd_shutdown() {
  # any playbook run (this repo, or Kubespray from ~/kubespray-lab against ubuntu-server)
  if pgrep -af 'python[0-9.]* [^ ]*ansible-playbook' >/dev/null; then
    fail "an ansible-playbook run is in progress ($(pgrep -af 'python[0-9.]* [^ ]*ansible-playbook' | head -1 | cut -c1-120)); not shutting down"
  fi
  if api_up; then
    stop_apps
    log "cordon all nodes"
    k cordon "${WORKERS[@]}" "${MASTERS[@]}" >/dev/null
  else
    log "WARNING: API not reachable; skipping app shutdown and cordon, powering off VMs only"
  fi
  log "powering off workers"
  shutdown_vms "${WORKERS[@]}"
  log "powering off control plane"
  shutdown_vms "${MASTERS[@]}"
  if us_included; then
    log "powering off $US_VM (Kubespray cluster + Rancher)"
    shutdown_vms "$US_VM"
  fi
  local hint=""; us_included && hint=" --with-ubuntu-server"
  log "cluster is off. Run '$0 startup$hint' after the host is back."
}

cmd_startup() {
  if us_included; then
    log "[$US_VM sub-task] powering on $US_VM first (Kubespray + Rancher), mode: $US_MODE"
    if start_vms "$US_VM"; then ev ubuntu_server_started "$US_VM ($US_MODE)"
    else log "WARNING: could not start $US_VM; continuing with the kube cluster"
         ev ubuntu_server_start_failed "virsh start $US_VM failed"; fi
  fi
  log "powering on control plane"
  start_vms "${MASTERS[@]}"; ev masters_started "${MASTERS[*]}"
  wait_api; ev api_ready "192.168.122.90:6443 /readyz"
  log "powering on workers"
  start_vms "${WORKERS[@]}"; ev workers_started "${WORKERS[*]}"
  wait_nodes_ready; ev nodes_ready "$(k get nodes --no-headers | wc -l) nodes Ready"
  log "uncordon all nodes"
  k uncordon "${MASTERS[@]}" "${WORKERS[@]}" >/dev/null; ev uncordoned
  log "starting applications one at a time (tier 5 -> 1)"
  restore_apps
  log "startup done; validating services (waits up to ${VALIDATE_TIMEOUT}s for apps such as GitLab)"
  VALIDATE_PHASE="startup validation"
  cmd_validate --wait "$VALIDATE_TIMEOUT" && { ev validation_ready "$VALIDATE_PHASE"; return 0; }
  ev validation_not_ready "$VALIDATE_PHASE: ${FAILS[*]}"
  local round
  for round in 1 2 3; do
    log "=== remediation round $round of 3"
    FIX_ROUND="round $round"
    cmd_remediate
    VALIDATE_PHASE="after remediation round $round"
    cmd_validate --wait 300 && { ev validation_ready "$VALIDATE_PHASE"; return 0; }
    ev validation_not_ready "$VALIDATE_PHASE: ${FAILS[*]}"
  done
  log "still NOT READY after 3 remediation rounds; needs investigation"
  return 1
}

# ---------------------------------------------------------------- validation
LAB_CA="$SCRIPT_DIR/../artifacts/lab-root-ca.crt"
# Prometheus jobs that scrape the GNS3 fabric: down until the GNS3 lab is started.
FABRIC_JOBS_RE='^(bgp-prometheus-json-exporter|snmp-prometheus-snmp-exporter|gnmic-targets|eos.*)$'
FAILS=()
declare -A FAIL_DETAIL=()

chk() {  # chk "name" command...  -> PASS/FAIL line, failures collected in FAILS
  local name=$1; shift
  local out
  if out=$("$@" 2>&1); then printf '  PASS  %-34s %s\n' "$name" "${out%%$'\n'*}"
  else printf '  FAIL  %-34s %s\n' "$name" "${out%%$'\n'*}"; FAILS+=("$name"); FAIL_DETAIL[$name]=$out; fi
}
info() { printf '  INFO  %-34s %s\n' "$1" "$2"; }

v_vms() {
  local vm bad=() all=("${MASTERS[@]}" "${WORKERS[@]}")
  us_required && all+=("$US_VM")
  for vm in "${all[@]}"; do [[ "$(vm_state "$vm")" == running ]] || bad+=("$vm"); done
  (( ${#bad[@]} == 0 )) && echo "${#all[@]}/${#all[@]} running" || { echo "not running: ${bad[*]}"; return 1; }
}
v_api() { k get --raw='/readyz' >/dev/null && echo "readyz ok via 192.168.122.90"; }
# Generic cluster checks; $1 is the kubectl wrapper (k = this cluster, ks = ubuntu-server).
# kubectl errors are failures (an unreachable API must never read as "nothing is broken").
kget() { local out; out=$("$@" 2>&1) || { echo "kubectl: ${out%%$'\n'*}"; return 1; }; printf '%s\n' "$out"; }
g_nodes() {
  local out bad; out=$(kget "$1" get nodes --no-headers) || { echo "$out"; return 1; }
  bad=$(awk '$2 != "Ready" {print $1"("$2")"}' <<<"$out" | xargs)
  [[ -z "$bad" ]] && echo "$(wc -l <<<"$out")/$(wc -l <<<"$out") Ready, schedulable" || { echo "$bad"; return 1; }
}
g_workloads() {
  local o1 o2 bad
  o1=$(kget "$1" get deploy,sts -A --no-headers) || { echo "$o1"; return 1; }
  o2=$(kget "$1" get ds -A --no-headers) || { echo "$o2"; return 1; }
  bad=$( { awk 'NF {split($3,a,"/"); if (a[1]!=a[2]) print $1"/"$2"("$3")"}' <<<"$o1"
           awk 'NF && $5 != $3 {print $1"/"$2"("$5"/"$3")"}' <<<"$o2"; } | xargs)
  [[ -z "$bad" ]] && echo "$(( $(grep -c . <<<"$o1") + $(grep -c . <<<"$o2") )) Deployments/StatefulSets/DaemonSets ready" || { echo "$bad"; return 1; }
}
g_pods() {
  local out bad; out=$(kget "$1" get pods -A --no-headers) || { echo "$out"; return 1; }
  bad=$(awk 'NF==0 || $4=="Completed" {next} {split($3,a,"/"); if ($4!="Running" || a[1]!=a[2]) print $1"/"$2"("$4" "$3")"}' <<<"$out" | xargs)
  [[ -z "$bad" ]] && echo "all pods Running and ready" || { echo "$bad"; return 1; }
}
g_certs() {
  local out bad; out=$(kget "$1" get certificate -A --no-headers) || { echo "$out"; return 1; }
  bad=$(awk 'NF && $3 != "True" {print $1"/"$2}' <<<"$out" | xargs)
  [[ -z "$bad" ]] && echo "all Certificates Ready" || { echo "not ready: $bad"; return 1; }
}
v_dns_local() { local a; a=$(dig +short +time=2 +tries=2 @192.168.122.64 gw.lab.internal); [[ "$a" == 192.168.122.1 ]] && echo "gw.lab.internal -> $a" || { echo "got '$a'"; return 1; }; }
v_dns_fwd()   { local a; a=$(dig +short +time=2 +tries=2 @192.168.122.64 kubernetes.io | head -1); [[ -n "$a" ]] && echo "kubernetes.io -> $a" || { echo "no answer (internet/forwarder?)"; return 1; }; }
v_ntp() {
  python3 - <<'EOF'
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(3)
s.sendto(b"\x1b" + 47 * b"\0", ("192.168.122.65", 123))
st = s.recv(48)[1]
print(f"192.168.122.65 stratum {st}")
raise SystemExit(0 if 0 < st < 16 else 1)
EOF
}
v_tcp()  { nc -z -w3 "$1" "$2" 2>/dev/null && echo "$1:$2 open" || { echo "$1:$2 closed"; return 1; }; }
v_http() {  # v_http url expected-code [curl args...]
  local url=$1 want=$2 code; shift 2
  code=$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$@" "$url")
  [[ "$code" == "$want" ]] && echo "HTTP $code" || { echo "HTTP $code (want $want) $url"; return 1; }
}
v_gitlab() {
  v_http https://gitlab.apps.lab.internal/users/sign_in 200 --cacert "$LAB_CA" \
    --resolve gitlab.apps.lab.internal:443:192.168.122.66
}
v_prom_targets() {
  curl -s -m 10 'http://192.168.122.61:9090/api/v1/targets?state=active' | FABRIC_JOBS_RE="$FABRIC_JOBS_RE" python3 -c '
import json, os, re, sys
fab = re.compile(os.environ["FABRIC_JOBS_RE"])
t = json.load(sys.stdin)["data"]["activeTargets"]
core = [x for x in t if not fab.match(x["labels"].get("job", ""))]
down = sorted({x["labels"].get("job") for x in core if x["health"] != "up"})
fdown = sorted({x["labels"].get("job") for x in t if fab.match(x["labels"].get("job", "")) and x["health"] != "up"})
up = sum(1 for x in core if x["health"] == "up")
print(f"{up}/{len(core)} cluster targets up" + (f"; down: {down}" if down else ""))
print(",".join(fdown), file=open(os.environ.get("FABRIC_OUT", "/dev/null"), "w"))
sys.exit(1 if down else 0)'
}

# --- ubuntu-server checks (read-only; no SSH key on that VM, so everything is probed remotely)
v_us_ssh() { local b; b=$(timeout 5 bash -c "exec 3<>/dev/tcp/$US_IP/22; head -c 60 <&3" 2>/dev/null | tr -d '\r\n'); [[ "$b" == SSH-* ]] && echo "$b" || { echo "no SSH banner on $US_IP:22"; return 1; }; }
v_us_api() { ks get --raw=/readyz >/dev/null && echo "readyz ok via $US_IP:6443"; }
v_rancher_ping() {
  local a h; a=$(curl -sk -m 10 "$RANCHER_URL/ping"); h=$(curl -sk -m 10 "$RANCHER_URL/healthz")
  [[ "$a" == pong && "$h" == ok ]] && echo "/ping pong, /healthz ok" || { echo "/ping '$a', /healthz '$h'"; return 1; }
}
v_rancher_tls() {
  local end left
  end=$(echo | openssl s_client -connect "$US_IP:443" -servername "${RANCHER_URL#https://}" 2>/dev/null | openssl x509 -noout -enddate 2>/dev/null | cut -d= -f2)
  [[ -n "$end" ]] || { echo "no certificate from $US_IP:443"; return 1; }
  left=$(( ( $(date -d "$end" +%s) - $(date +%s) ) / 86400 ))
  (( left >= 14 )) && echo "valid for $left more days" || { echo "expires in $left days ($end)"; return 1; }
}
v_rancher_kubelab() {
  local r c
  r=$(kget ks get clusters.management.cattle.io "$RANCHER_CLUSTER_ID" -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}') || { echo "$r"; return 1; }
  c=$(ks get clusters.management.cattle.io "$RANCHER_CLUSTER_ID" -o jsonpath='{.status.conditions[?(@.type=="Connected")].status}')
  [[ "$r" == True && "$c" == True ]] && echo "kube-lab Ready and Connected" || { echo "kube-lab Ready=$r Connected=$c"; return 1; }
}
v_us_prometheus() {
  curl -s -m 5 "http://$US_IP:9090/-/ready" >/dev/null || { echo "http://$US_IP:9090 not ready"; return 1; }
  curl -s -m 10 "http://$US_IP:9090/api/v1/targets?state=active" | python3 -c '
import json, sys
t = json.load(sys.stdin)["data"]["activeTargets"]
down = sorted({x["labels"].get("job", "?") + "/" + x["labels"].get("instance", "?") for x in t if x["health"] != "up"})
print(f"ready, {len(t)-len(down)}/{len(t)} targets up" + (f"; down: {down}" if down else ""))
sys.exit(1 if down else 0)'
}

# uchk: an ubuntu-server check. Required (FAIL) with --with-ubuntu-server, otherwise WARN only.
uchk() {
  local name="$US_VM: $1"; shift
  if us_required; then chk "$name" "$@"; return; fi
  local out
  if us_subtask; then   # FAIL, but collected separately so it doesn't decide READY
    if out=$("$@" 2>&1); then printf '  PASS  %-34s %s\n' "$name" "${out%%$'\n'*}"
    else printf '  FAIL  %-34s %s\n' "$name" "${out%%$'\n'*}"; US_FAILS+=("$name"); FAIL_DETAIL[$name]=$out; fi
    return
  fi
  if out=$("$@" 2>&1); then printf '  PASS  %-34s %s\n' "$name" "${out%%$'\n'*}"
  else printf '  WARN  %-34s %s\n' "$name" "${out%%$'\n'*}"; fi
}

us_checks() {
  if ! us_included && [[ "$(vm_state "$US_VM")" != running ]]; then
    info "$US_VM" "$(vm_state "$US_VM") (not included; add --with-ubuntu-server to manage and require it)"
    return
  fi
  US_CHECKED=1
  local how="not required: WARN only"
  us_required && how="required"
  us_subtask && how="startup sub-task: reported separately, does not decide READY"
  echo "== $US_VM (Kubespray + Rancher), $how"
  uchk "VM"                  v_vm_running "$US_VM"
  uchk "SSH"                 v_us_ssh
  uchk "Kubespray API"       v_us_api
  uchk "Kubespray node"      g_nodes ks
  uchk "Kubespray workloads" g_workloads ks
  uchk "Kubespray pods"      g_pods ks
  uchk "Certificates"        g_certs ks
  uchk "Rancher API"         v_rancher_ping
  uchk "Rancher UI"          v_http "$RANCHER_URL/dashboard/" 200 -k
  uchk "Rancher TLS cert"    v_rancher_tls
  uchk "Rancher -> kube-lab" v_rancher_kubelab
  uchk "Prometheus :9090"    v_us_prometheus
}
v_vm_running() { [[ "$(vm_state "$1")" == running ]] && echo running || { echo "$(vm_state "$1")"; return 1; }; }

run_checks() {
  FAILS=(); FAIL_DETAIL=(); US_FAILS=()
  echo "== Infrastructure"
  chk "VMs"                        v_vms
  chk "API server"                 v_api
  chk "Nodes"                      g_nodes k
  chk "Workloads"                  g_workloads k
  chk "Pods"                       g_pods k
  chk "cert-manager certificates"  g_certs k
  echo "== Application services"
  chk "DNS local (netsvc/dns)"     v_dns_local
  chk "DNS forward (internet)"     v_dns_fwd
  chk "NTP (netsvc/ntp)"           v_ntp
  chk "TACACS+ (aaa/tacacs)"       v_tcp 192.168.122.63 49
  chk "GitLab HTTPS via Traefik"   v_gitlab
  chk "GitLab SSH via Traefik"     v_tcp 192.168.122.66 22
  chk "Grafana"                    v_http http://192.168.122.60/api/health 200
  chk "Prometheus"                 v_http http://192.168.122.61:9090/-/ready 200
  chk "Alertmanager"               v_http http://192.168.122.62:9093/-/ready 200
  local fab; fab=$(mktemp)
  FABRIC_OUT=$fab chk "Prometheus scrape targets"  v_prom_targets
  echo "== Informational"
  [[ -s $fab && -n "$(tr -d '\n' <"$fab")" ]] \
    && info "Fabric scrape jobs down" "$(cat "$fab") (expected until the GNS3 lab is up)" \
    || info "Fabric scrape jobs" "all up"
  rm -f "$fab"
  us_checks
}

# ---------------------------------------------------------------- remediation
# Safe, idempotent fixes only. Never deletes PVCs/PVs, never touches etcd, kubeadm,
# Helm releases or cluster config, never force-kills a VM, never touches ubuntu-server.
ANSIBLE="$SCRIPT_DIR/../../.venv/bin/ansible"
STUCK_AGE=${STUCK_AGE:-600}   # seconds a pod must stay not-ready before it counts as stuck
# validate check name -> workload restarted when the check fails while its pods look fine
declare -A CHECK_WORKLOAD=(
  ["DNS local (netsvc/dns)"]="netsvc deploy/dns"
  ["DNS forward (internet)"]="netsvc deploy/dns"
  ["NTP (netsvc/ntp)"]="netsvc deploy/ntp"
  ["TACACS+ (aaa/tacacs)"]="aaa deploy/tacacs"
  ["GitLab SSH via Traefik"]="traefik deploy/traefik"
  ["Grafana"]="monitoring deploy/kps-grafana"
)
# fix CHECK TARGET ACTION REASON -- command args...   runs the command and records it
fix() {
  local check=$1 target=$2 action=$3 reason=$4; shift 5
  local out rc=0
  log "FIX: $action ($reason)"
  out=$("$@" 2>&1) || rc=$?
  (( rc == 0 )) || log "  failed (rc=$rc): ${out%%$'\n'*}"
  db fix --run "$RUN_ID" --actor script --check "$check" --target "$target" --action "$action" \
    --reason "${FIX_ROUND:+[$FIX_ROUND] }$reason" --command "$*" \
    --outcome "$([[ $rc == 0 ]] && echo ok || echo failed)" --output "$out"
  return 0
}
restart_node_runtime() {
  cd "$SCRIPT_DIR/.." && "$ANSIBLE" "$1" -b -o -m ansible.builtin.shell \
    -a "systemctl restart containerd && systemctl restart kubelet"
}
restore_replicas() {  # kind ns name replicas
  scale_app "$1" "$2" "$3" "$4" && k -n "$2" annotate "$1" "$3" "${ANNOTATION}-" >/dev/null
}

cmd_remediate() {
  local vm n d ns name rep
  # 0. ubuntu-server (only with --with-ubuntu-server): start it if off; nothing inside it is changed
  if us_included && [[ "$(vm_state "$US_VM")" != running ]]; then
    fix "$US_VM: VM" "$US_VM" "start VM $US_VM" "VM was '$(vm_state "$US_VM")'" -- virsh start "$US_VM"
  fi
  # 1. kube VMs that are not running
  for vm in "${MASTERS[@]}" "${WORKERS[@]}"; do
    [[ "$(vm_state "$vm")" == running ]] && continue
    fix VMs "$vm" "start VM $vm" "VM was '$(vm_state "$vm")'" -- virsh start "$vm"
  done
  wait_api
  # 2. NotReady nodes: restart containerd + kubelet on them (repo ansible config)
  for n in $(k get nodes --no-headers | awk '$2 !~ /^Ready/ {print $1}'); do
    fix Nodes "$n" "restart containerd and kubelet on $n" "node NotReady" -- restart_node_runtime "$n"
  done
  # 3. cordoned nodes
  for n in $(k get nodes --no-headers | awk '$2 ~ /SchedulingDisabled/ {print $1}'); do
    fix Nodes "$n" "uncordon $n" "node left cordoned" -- k uncordon "$n"
  done
  # 4. applications whose saved replica count was not restored (data stores first: tier 5 -> 1)
  local t kind saved
  while read -r -u 3 t kind ns name rep saved; do
    [[ "$saved" == "-" ]] && continue
    fix Workloads "$ns/$name" "scale $kind $ns/$name to saved replicas $saved" "replicas not restored after shutdown" \
      -- restore_replicas "$kind" "$ns" "$name" "$saved"
  done 3< <(app_plan | sort -s -k1,1nr)
  # 5. stuck pods owned by a controller: delete so they are recreated (no --force)
  k get pods -A -o json | STUCK_AGE="$STUCK_AGE" python3 -c '
import json, os, sys, datetime as dt
now = dt.datetime.now(dt.timezone.utc); age = int(os.environ["STUCK_AGE"])
bad_reasons = {"CrashLoopBackOff", "Error", "ImagePullBackOff", "ErrImagePull",
               "CreateContainerError", "CreateContainerConfigError", "ContainerCannotRun"}
for p in json.load(sys.stdin)["items"]:
    m, st = p["metadata"], p.get("status", {})
    if not m.get("ownerReferences") or m.get("deletionTimestamp"): continue
    phase = st.get("phase")
    if phase in ("Succeeded",): continue
    # time since the pod last changed Ready state (pod objects keep their creation time across reboots)
    rc = next((c for c in st.get("conditions", []) if c["type"] == "Ready"), None)
    started = dt.datetime.fromisoformat(((rc or {}).get("lastTransitionTime") or m["creationTimestamp"]).replace("Z", "+00:00"))
    cs = st.get("containerStatuses", []) + st.get("initContainerStatuses", [])
    reasons = {(c.get("state", {}).get("waiting") or {}).get("reason") for c in cs}
    why = None
    if phase == "Failed" or phase == "Unknown": why = phase
    elif reasons & bad_reasons: why = ",".join(sorted(reasons & bad_reasons))
    elif (now - started).total_seconds() > age and (phase == "Pending" or
          (phase == "Running" and cs and not all(c.get("ready") for c in st.get("containerStatuses", [])))):
        # only restart Running-but-unready pods that have stayed so for a while
        why = f"{phase} not ready > {age}s"
    if why: print(m["namespace"], m["name"], why)
' | while read -r ns name why; do
    fix Pods "$ns/$name" "delete stuck pod $ns/$name" "$why" -- k -n "$ns" delete pod "$name" --wait=false
  done
  # 6. service checks failing while their workload is up: rollout restart the workload
  local c wl restarted=" " speaker=0
  for c in "${FAILS[@]}"; do
    wl=${CHECK_WORKLOAD[$c]:-}
    if [[ -n "$wl" && "$restarted" != *" $wl "* ]]; then
      fix "$c" "${wl%% *}/${wl#* }" "rollout restart ${wl%% *}/${wl#* }" "check '$c' failing: ${FAIL_DETAIL[$c]:-}" \
        -- k -n "${wl%% *}" rollout restart "${wl#* }"
      restarted+="$wl "
    fi
    case "$c" in "DNS"*|"NTP"*|"TACACS"*|"GitLab"*|"Grafana"|"Prometheus"|"Alertmanager") speaker=1 ;; esac
  done
  # 7. LoadBalancer IP not answering: MetalLB speaker may not be announcing after the reboot
  if (( speaker )) && [[ "${REMEDIATE_ROUND_SPEAKER:-0}" == 0 ]]; then
    fix "LoadBalancer IPs" metallb-system/speaker "rollout restart metallb-system/ds/speaker" \
      "service LoadBalancer IPs not answering: ${FAILS[*]}" -- k -n metallb-system rollout restart ds/speaker
    export REMEDIATE_ROUND_SPEAKER=1
  fi
  log "remediation round complete"
}

cmd_validate() {
  local wait=0
  [[ "${1:-}" == "--wait" ]] && wait=${2:-600}
  local end=$((SECONDS + wait)) c us_end=""
  local -A first_fail=() last_err=()
  while :; do
    run_checks >/dev/null 2>&1 || true
    for c in "${FAILS[@]}" "${US_FAILS[@]}"; do
      [[ -n "${first_fail[$c]:-}" ]] || first_fail[$c]=$SECONDS
      last_err[$c]=${FAIL_DETAIL[$c]}
    done
    if [[ "$ACTION" == startup ]]; then   # milestones for the startup report, once each
      (( ${#FAILS[@]} == 0 )) && [[ -z "${EV_KUBE_READY:-}" ]] && { EV_KUBE_READY=1; ev kube_cluster_ready; }
      us_subtask && (( US_CHECKED && ${#US_FAILS[@]} == 0 )) && [[ -z "${EV_US_READY:-}" ]] \
        && { EV_US_READY=1; ev ubuntu_server_ready "Kubespray, Rancher, kube-lab connected, Prometheus"; }
    fi
    if (( ${#FAILS[@]} == 0 )); then
      (( ${#US_FAILS[@]} == 0 )) && break
      # cluster READY; give the ubuntu-server sub-task a bounded extra wait
      [[ -n "$us_end" ]] || us_end=$(( SECONDS + US_EXTRA_WAIT < end ? SECONDS + US_EXTRA_WAIT : end ))
      (( SECONDS >= us_end )) && break
      log "cluster READY; waiting for $US_VM sub-task: ${US_FAILS[*]}; retry in 20s"
    else
      (( SECONDS >= end )) && break
      log "waiting: ${#FAILS[@]} check(s) failing (${FAILS[*]})${US_FAILS[*]:+; $US_VM sub-task: ${#US_FAILS[@]}}; retry in 20s"
    fi
    (( SECONDS >= end )) && break
    sleep 20
  done
  run_checks
  echo
  # checks that failed during the wait but pass now: slow to come up, recovered without a fix
  local still=" ${FAILS[*]} ${US_FAILS[*]} "
  for c in "${!first_fail[@]}"; do
    [[ "$still" == *" $c "* ]] && continue
    [[ -n "$RUN_ID" ]] && db event --run "$RUN_ID" --name transient --check "$c" \
      --seconds "$((SECONDS - first_fail[$c]))" --detail "${last_err[$c]}"
  done
  if us_subtask && (( US_CHECKED )); then
    if (( ${#US_FAILS[@]} == 0 )); then
      echo "SUBTASK $US_VM: READY - Kubespray cluster, Rancher (managing kube-lab) and Prometheus healthy."
    else
      echo "SUBTASK $US_VM: NOT READY - ${#US_FAILS[@]} check(s) failing: ${US_FAILS[*]} (does not block the GNS3 lab)"
      for c in "${US_FAILS[@]}"; do
        db failure --run "$RUN_ID" --phase "${VALIDATE_PHASE:-validate} ($US_VM sub-task)" --check "$c" --detail "${FAIL_DETAIL[$c]}"
      done
    fi
  fi
  if (( ${#FAILS[@]} == 0 )); then
    echo "RESULT: READY - cluster and all services healthy. Safe to start the GNS3 lab and project."
  else
    echo "RESULT: NOT READY - ${#FAILS[@]} check(s) failing: ${FAILS[*]}"
    local c
    for c in "${FAILS[@]}"; do
      db failure --run "$RUN_ID" --phase "${VALIDATE_PHASE:-validate}" --check "$c" --detail "${FAIL_DETAIL[$c]}"
    done
    return 1
  fi
}

# On exit: close the run in the DB; after a startup also keep the Kubernetes Warning events
# of the power-up (they expire after ~1h) and write the startup summary report.
finish_run() {
  [[ -n "$RUN_ID" ]] || return 0
  if [[ "$ACTION" == startup ]]; then
    local n
    n=$(k get events -A --field-selector type=Warning -o json 2>/dev/null | db k8s-warnings --run "$RUN_ID")
    log "captured ${n:-0} Kubernetes warning event(s) from this power-up"
  fi
  local detail=""
  if [[ "$ACTION" == startup ]] && us_subtask; then
    local res
    if (( ! US_CHECKED )); then res="NOT_CHECKED"
    elif (( ${#US_FAILS[@]} == 0 )); then res="READY"
    else res="NOT_READY: ${US_FAILS[*]}"; fi
    ev ubuntu_server_subtask "$res"
    detail="ubuntu-server sub-task: $res"
  fi
  db run-end --run "$RUN_ID" --rc "$1" ${detail:+--detail "$detail"}
  if [[ "$ACTION" == startup ]]; then
    local path
    path=$(db report --run "$RUN_ID" --write)
    if [[ -n "$path" ]]; then
      echo
      sed -n '1,6p' "$path"
      echo
      log "startup report: $path  (latest: $(dirname "$path")/latest.md, or: $0 report)"
    fi
  fi
}

ACTION=${1:-}
case "$ACTION" in
  shutdown|startup|validate|remediate)
    RUN_ID=$(db run-start --action "$ACTION" --actor "${CP_ACTOR:-script}")
    trap 'rc=$?; finish_run "$rc"; exit $rc' EXIT
    [[ -n "$RUN_ID" ]] && log "incident log: run $RUN_ID (kubernetes/scripts/cluster_power_db.py history)"
    us_included && { ev option "ubuntu-server mode: $US_MODE"; log "$US_VM mode: $US_MODE"; } ;;
esac

case "$ACTION" in
  history)  shift; python3 -I "$SCRIPT_DIR/cluster_power_db.py" history "$@" ;;
  report)   shift; python3 -I "$SCRIPT_DIR/cluster_power_db.py" report "$@" ;;
  status)   cmd_status ;;
  shutdown) cmd_shutdown ;;
  startup)  cmd_startup ;;
  validate) shift; cmd_validate "$@" ;;
  remediate) VALIDATE_PHASE="before remediation"; cmd_validate || true
             FIX_ROUND="manual"; cmd_remediate
             VALIDATE_PHASE="after remediation"; cmd_validate --wait 300 ;;
  *) echo "usage: $0 {status|shutdown|startup|validate [--wait SECONDS]|remediate|history [--last N]|report [--run ID] [--history N]} [--with-ubuntu-server|--without-ubuntu-server]" >&2; exit 2 ;;
esac
