#!/usr/bin/env bash
# PostToolUse hook (Write|Edit): validate dashboard JSON and Ansible syntax.
# Exit 2 + stderr feeds the error back to Claude.
set -uo pipefail
root="$(cd "$(dirname "$0")/../.." && pwd)"
f="$(jq -r '.tool_input.file_path // .tool_response.filePath // empty')"
[ -n "$f" ] || exit 0
case "$f" in "$root"/*) rel="${f#"$root"/}" ;; *) exit 0 ;; esac

case "$rel" in
  *.json)
    out="$(jq empty "$f" 2>&1)" || { echo "Invalid JSON in $rel: $out" >&2; exit 2; }
    ;;
  arista/*.yml|cumulus/*.yml|kubernetes/*.yml|arista/*.yaml|cumulus/*.yaml|kubernetes/*.yaml)
    vendor="${rel%%/*}"
    sub="${rel#*/}"
    # A top-level playbook is checked directly; anything else via site.yml.
    if [[ "$sub" != */* && "$sub" != requirements.yml ]]; then pb="$sub"; else pb="site.yml"; fi
    out="$(cd "$root/$vendor" && "$root/.venv/bin/ansible-playbook" "$pb" --syntax-check 2>&1)" \
      || { echo "ansible-playbook --syntax-check failed ($vendor/$pb) after editing $rel:" >&2; echo "$out" | grep -vE "CryptographyDeprecationWarning|algorithms\.TripleDES" | tail -25 >&2; exit 2; }
    ;;
esac
exit 0
