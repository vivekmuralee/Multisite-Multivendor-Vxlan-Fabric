#!/usr/bin/env python3
"""Run IOS config commands in ONE interactive SSH session (Ansible's network_cli returns to
exec mode between tasks, so "configure terminal revert timer" cannot span several tasks).

Usage: ios_session.py <host> <user>   commands on stdin, one per line
Env:   IOS_PASSWORD  login password
       REDACT        optional secret to mask in the transcript (e.g. the TACACS+ key)
Prints the transcript; exit 1 if IOS reported an error ("% Invalid/Incomplete/Ambiguous").
"""
import os, re, sys, time
import paramiko

host, user = sys.argv[1], sys.argv[2]
commands = [l.rstrip("\n") for l in sys.stdin if l.strip()]
secret = os.environ.get("REDACT", "")

cli = paramiko.SSHClient()
cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
cli.connect(host, username=user, password=os.environ["IOS_PASSWORD"],
            look_for_keys=False, allow_agent=False, timeout=15)
ch = cli.invoke_shell(width=250)
PROMPT = re.compile(r"[\w.-]+(\([\w.-]+\))?[#>]\s*$")

def read_until_prompt(timeout=30):
    buf, end = "", time.time() + timeout
    while time.time() < end:
        if ch.recv_ready():
            buf += ch.recv(65535).decode(errors="replace")
            if PROMPT.search(buf):
                return buf
        else:
            time.sleep(0.1)
    raise TimeoutError("no prompt after: " + buf[-200:])

out = read_until_prompt()
ch.send("terminal length 0\n"); out += read_until_prompt()
ERR = re.compile(r"^% (Invalid|Incomplete|Ambiguous)", re.M)
for c in commands:
    ch.send(c + "\n")
    out += read_until_prompt()
    if ERR.search(out):
        # Stop at the first error - do not keep typing config into an unknown mode. Leave
        # config mode; a running revert timer still restores the previous config.
        out += "\n*** stopped: IOS rejected: " + c + "\n"
        ch.send("end\n")
        try:
            out += read_until_prompt(10)
        except TimeoutError:
            pass
        break
cli.close()

if secret:
    out = out.replace(secret, "<redacted>")
print(out)
sys.exit(1 if ERR.search(out) else 0)
