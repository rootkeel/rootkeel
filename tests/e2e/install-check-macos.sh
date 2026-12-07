#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# The agent installer on macOS, then its launchd jobs running. Runs as root on a disposable Mac,
# such as a GitHub-hosted macOS runner: it creates the _rtagent account and changes /opt/rootkeel,
# /var/db/rootkeel*, /var/log/rootkeel and /Library/LaunchDaemons/rootkeel-*.plist.
# Usage: sudo install-check-macos.sh <unpacked agent bundle> <machine.json> <account to share>
# machine.json names a server the check never reaches, and the CA file it names must exist.
# Installs with --no-start and checks the pinned binaries, the credential's protection and the
# generated jobs; then installs again, which loads the jobs, and checks that the terminal helper
# started the session and Zellij's web server, that the agent reached the helper and runs frpc as
# its own account, and that the session survives a restart of the helper.
set -euo pipefail
bundle=${1:?unpacked agent bundle required}
credential=${2:?machine.json required}
owner=${3:?account to share required}
where="macOS $(sw_vers -productVersion) $(uname -m)"
logs() { for log in /var/log/rootkeel/*.log; do echo "== $log" >&2; cat "$log" >&2 || true; done; }
fail() { echo "FAIL $where: $*" >&2; logs; exit 1; }
pass() { echo "PASS $where: $*"; }
state=/var/db/rootkeel
socket=/var/db/rootkeel-helper/terminal.sock
owner_home=$(dscl . -read "/Users/$owner" NFSHomeDirectory | awk '{print $2}')
owner_group=$(id -gn "$owner")
# The credential as rt enroll leaves it in the owner's home.
install -m 600 -o "$owner" -g "$owner_group" "$credential" "$owner_home/machine.json"

if "$bundle/agent/install.sh" root "$owner_home/machine.json" --no-start > /tmp/install.log 2>&1; then
  fail 'the installer shared root without --allow-root'
fi
grep -q -- 'pass --allow-root to share root' /tmp/install.log || fail "root refusal: $(cat /tmp/install.log)"
pass 'the installer refuses root unless --allow-root is given'
"$bundle/agent/install.sh" "$owner" "$owner_home/machine.json" --no-start > /tmp/install.log 2>&1 \
  || { cat /tmp/install.log >&2; fail 'agent/install.sh failed'; }
tail -n 1 /tmp/install.log
[ "$(/opt/rootkeel/bin/zellij --version)" = 'zellij 0.45.1' ] || fail "zellij is $(/opt/rootkeel/bin/zellij --version)"
[ "$(/opt/rootkeel/bin/frpc --version)" = 0.71.0 ] || fail "frpc is $(/opt/rootkeel/bin/frpc --version)"
python=/opt/rootkeel/python/bin/python3
[ "$("$python" --version)" = 'Python 3.13.18' ] || fail "Python is $("$python" --version)"
(cd /opt/rootkeel && PYTHONPATH=/opt/rootkeel "$python" -c 'import rootkeel.agent, rootkeel.terminal') \
  || fail 'the installed agent does not import'
pass 'installer put checksum-verified Zellij 0.45.1, frpc 0.71.0 and Python 3.13.18 with aiohttp in place'

writable=$(find /opt/rootkeel ! -type l \( ! -user root -o -perm -g+w -o -perm -o+w \) -print | head -5)
[ -z "$writable" ] || fail "not root's alone under /opt/rootkeel: $writable"
pass 'everything the jobs run is owned and writable by root alone'

[ "$(stat -f %Su:%Lp "$state/machine.json")" = _rtagent:600 ] || fail 'machine.json is not _rtagent:600'
[ "$(stat -f %Su:%Lp "$state/ca.crt")" = _rtagent:600 ] || fail 'the CA copy is not _rtagent:600'
[ "$(stat -f %Su:%Lp "$state")" = _rtagent:700 ] || fail "$state is not _rtagent:700"
[ "$(stat -f %Su:%Sg:%Lp "$owner_home/machine.json")" = root:wheel:600 ] || fail 'the enrollment copy was not taken from the owner'
for file in "$state/machine.json" "$owner_home/machine.json"; do
  if sudo -u "$owner" cat "$file" >/dev/null 2>&1; then fail "the shell's account can read $file"; fi
done
[ "$(id -u _rtagent)" != 0 ] || fail '_rtagent is root'
[ "$(id -u _rtagent)" -lt 500 ] || fail '_rtagent is not a system account'
"$python" -c 'import json, sys; c = json.load(open(sys.argv[1])); sys.exit(c["ca_file"] != "/var/db/rootkeel/ca.crt")' \
  "$state/machine.json" || fail 'machine.json does not name the agent copy of the CA'
pass 'machine credential and CA are readable by _rtagent only, not by the shell account'

for job in rootkeel-terminal rootkeel-agent; do
  plist=/Library/LaunchDaemons/$job.plist
  plutil -lint "$plist" >/dev/null || fail "plutil rejects $plist"
  [ "$(stat -f %Su:%Sg:%Lp "$plist")" = root:wheel:644 ] || fail "$plist is not root:wheel:644"
done
[ "$(plutil -extract UserName raw /Library/LaunchDaemons/rootkeel-terminal.plist)" = "$owner" ] || fail 'the terminal job does not run as the owner'
[ "$(plutil -extract UserName raw /Library/LaunchDaemons/rootkeel-agent.plist)" = _rtagent ] || fail 'the agent job does not run as _rtagent'
pass 'the generated rootkeel-terminal and rootkeel-agent jobs lint'

# The installer again, as an upgrade would run it with the installed credential, loading the jobs.
"$bundle/agent/install.sh" "$owner" "$state/machine.json" > /tmp/install.log 2>&1 \
  || { cat /tmp/install.log >&2; fail 'agent/install.sh failed to start the jobs'; }
helper() { curl -sS --max-time 10 --unix-socket "$socket" "$@"; }
sessions() { helper -X POST -H 'Content-Type: application/json' \
  -d '["zellij", "list-sessions", "--short", "--no-formatting"]' http://localhost/token; }
agent_status() { curl -s --max-time 5 -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:8083/_agent/sessions || true; }
# The agent listens only once the helper is ready, it has revoked old Zellij tokens through it,
# written frpc's configuration and started frpc.
for _ in $(seq 120); do
  [ "$(agent_status)" = 401 ] && break
  sleep 1
done
[ "$(helper http://localhost/ready)" = ready ] || fail 'the terminal helper is not ready'
[ "$(agent_status)" = 401 ] || fail 'the agent did not start, or answers without the machine credential'
[ -e "$state/frpc.toml" ] || fail 'the agent did not write the frpc configuration'
sessions | grep -qx main || fail "no session main: $(sessions)"
pass 'the terminal helper started session main, and the agent revoked Zellij tokens through it'

agent_pid=$(launchctl print system/rootkeel-agent | awk '$1 == "pid" {print $3}')
[ -n "$agent_pid" ] || fail 'the agent job is not running'
[ "$(ps -o user= -p "$agent_pid" | tr -d ' ')" = _rtagent ] || fail 'the agent does not run as _rtagent'
pgrep -u _rtagent -x frpc >/dev/null || fail 'frpc does not run as _rtagent'
[ "$(stat -f %Su:%Lp "$state/frpc.toml")" = _rtagent:600 ] || fail 'frpc.toml is not _rtagent:600'
if sudo -u "$owner" cat "$state/frpc.toml" >/dev/null 2>&1; then fail "the shell's account can read frpc.toml"; fi
[ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8082/)" != 000 ] || fail "Zellij's web server does not answer"
pass 'the agent runs as _rtagent with frpc, refuses requests without the credential, and Zellij serves on loopback'

launchctl kickstart -k system/rootkeel-terminal
for _ in $(seq 60); do
  [ "$(helper http://localhost/ready 2>/dev/null)" = ready ] && break
  sleep 1
done
sessions | grep -qx main || fail "session main did not survive a restart of the terminal helper: $(sessions)"
[ "$(sessions | grep -c .)" = 1 ] || fail "a restart of the terminal helper started another session: $(sessions)"
pass 'session main survives a restart of the terminal helper'
