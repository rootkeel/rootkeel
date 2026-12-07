#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Install the agent on the Mac to share, from a checkout of the release you run. agent/install.sh
# runs this on macOS, with the same arguments:
# Usage: sudo agent/install.sh <ordinary-user> <machine.json> [--no-start] [--allow-root]
# <ordinary-user> is the account whose shell is shared; machine.json comes from rt enroll.
# --allow-root shares root's own shell instead, with full control of the machine.
# --no-start writes the launchd jobs without loading them; they start at the next boot.
# The session is named main unless RT_SESSION names another.
# Runs with macOS's own Bash 3.2.
set -euo pipefail
[ "$(uname -s)" = Darwin ] || { echo 'This installer is for macOS; run agent/install.sh' >&2; exit 1; }
[ "$(id -u)" = 0 ] || { echo 'Run installer as root' >&2; exit 1; }
owner=${1:?ordinary macOS user required}
source_credential=${2:?enrolled machine.json required}
shift 2
start_mode=start
allow_root=no
for option in "$@"; do
  case "$option" in
    --no-start) start_mode=--no-start ;;
    --allow-root) allow_root=yes ;;
    *) echo 'Expected optional --no-start or --allow-root' >&2; exit 1 ;;
  esac
done
owner_uid=$(id -u "$owner")
[ "$owner_uid" -ne 0 ] || [ "$allow_root" = yes ] \
  || { echo 'Shell must run as an ordinary user; pass --allow-root to share root' >&2; exit 1; }
project=$(cd "$(dirname "$0")/.." && pwd)
session=${RT_SESSION:-main}
[[ "$session" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]] || { echo 'RT_SESSION must be letters, digits, - and _' >&2; exit 1; }
# Keep in step with rootkeel/launchd.py.
account=_rtagent
prefix=/opt/rootkeel
state=/var/db/rootkeel
helper=/var/db/rootkeel-helper
logs=/var/log/rootkeel
daemons=/Library/LaunchDaemons
python_release=20261201
python_version=3.13.18
case "$(uname -m)" in
  arm64)
    zarch=aarch64; farch=arm64
    zsum=c029ba4fe1927b79ad9f0cdd59155c4dff80777863c85857d4d09b88b56f9891
    fsum=45be02b186860d375ed49a8941ae9569628a54bf14e67fc36b29c98c99dabcc6
    psum=268742d897c489ab565f7d6d00079ddf27cf5960abae4901dfb9abe51a774474 ;;
  x86_64)
    zarch=x86_64; farch=amd64
    zsum=8e8bea22737d1652278c51fc5c26c7c22c9855d0ebb9634a84b8873823093114
    fsum=1b1b4e2f1836e21e8733f1dddaacd4ed9ae67d7dbee39046b9d7b7eda6253637
    psum=da5273ffab2c8ea9dcade58c3f9fbf9df8cc43c7838b7d1e65b0a00b8c2e4e06 ;;
  *) echo 'Unsupported Mac architecture' >&2; exit 1 ;;
esac
# macOS has no distribution Python: a standalone CPython build, and the aiohttp wheels pinned in
# requirements/agent.txt, by SHA-256 like Zellij and frp. All of it stays root-owned, so the
# shared account cannot change the code that holds the machine credential.
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
curl -fsSLo "$scratch/python.tgz" "https://github.com/astral-sh/python-build-standalone/releases/download/$python_release/cpython-$python_version%2B$python_release-$zarch-apple-darwin-install_only_stripped.tar.gz"
printf '%s  %s\n' "$psum" "$scratch/python.tgz" | shasum -a 256 -c -
curl -fsSLo "$scratch/zellij.tgz" "https://github.com/zellij-org/zellij/releases/download/v0.45.1/zellij-$zarch-apple-darwin.tar.gz"
printf '%s  %s\n' "$zsum" "$scratch/zellij.tgz" | shasum -a 256 -c -
curl -fsSLo "$scratch/frp.tgz" "https://github.com/fatedier/frp/releases/download/v0.71.0/frp_0.71.0_darwin_$farch.tar.gz"
printf '%s  %s\n' "$fsum" "$scratch/frp.tgz" | shasum -a 256 -c -
tar -xzf "$scratch/python.tgz" -C "$scratch"
tar -xzf "$scratch/zellij.tgz" -C "$scratch" zellij
tar -xzf "$scratch/frp.tgz" -C "$scratch" --strip-components=1 "frp_0.71.0_darwin_$farch/frpc" "frp_0.71.0_darwin_$farch/LICENSE"
python=$scratch/python/bin/python3
# Snapshot and protect the same inode, even when the input lives in a directory
# writable by the shell. Never follow a substituted symlink as root.
"$python" - "$source_credential" "$scratch/machine.json" <<'PYINPUT'
import json, os, stat, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
with os.fdopen(fd, 'rb') as source:
    if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
        sys.exit("Credential must be a regular file")
    data = source.read(65537)
    if len(data) > 65536:
        sys.exit("Credential file is too large")
    config = json.loads(data)
    if not isinstance(config, dict) or not all(isinstance(config.get(k), str) and config[k]
                                               for k in ('id', 'credential', 'relay_host', 'domain')):
        sys.exit("Incomplete machine.json")
    os.fchown(source.fileno(), 0, 0)
    os.fchmod(source.fileno(), 0o600)
with open(sys.argv[2], 'wb') as target:
    target.write(data)
os.chmod(sys.argv[2], 0o600)
PYINPUT
source_credential="$scratch/machine.json"
"$python" -m pip install --quiet --no-cache-dir --disable-pip-version-check --root-user-action ignore \
  --no-deps --require-hashes --only-binary :all: -r "$project/requirements/agent.txt"
"$python" -c 'import aiohttp'
# Dedicated hidden account, below the login window's range, that never joins the shell user's groups.
if ! dscl . -read "/Users/$account" >/dev/null 2>&1; then
  if dscl . -read "/Groups/$account" >/dev/null 2>&1; then
    agent_gid=$(dscl . -read "/Groups/$account" PrimaryGroupID | awk '{print $2}')
  else
    agent_gid=
  fi
  used=$({ dscl . -list /Users UniqueID; dscl . -list /Groups PrimaryGroupID; } | awk '{print $2}')
  agent_uid=
  for candidate in $(seq 300 499); do
    if ! printf '%s\n' "$used" | grep -qx "$candidate"; then agent_uid=$candidate; break; fi
  done
  [ -n "$agent_uid" ] || { echo 'No free system account id between 300 and 499' >&2; exit 1; }
  if [ -z "$agent_gid" ]; then
    agent_gid=$agent_uid
    dscl . -create "/Groups/$account"
    dscl . -create "/Groups/$account" PrimaryGroupID "$agent_gid"
    dscl . -create "/Groups/$account" RealName 'Rootkeel agent'
    dscl . -create "/Groups/$account" Password '*'
  fi
  dscl . -create "/Users/$account"
  dscl . -create "/Users/$account" UniqueID "$agent_uid"
  dscl . -create "/Users/$account" PrimaryGroupID "$agent_gid"
  dscl . -create "/Users/$account" NFSHomeDirectory "$state"
  dscl . -create "/Users/$account" UserShell /usr/bin/false
  dscl . -create "/Users/$account" RealName 'Rootkeel agent'
  dscl . -create "/Users/$account" Password '*'
  dscl . -create "/Users/$account" IsHidden 1
  dscacheutil -flushcache
fi
[ "$(id -u "$account")" != "$owner_uid" ] || { echo "Choose a shell user other than $account" >&2; exit 1; }
[ "$(id -u "$account")" -ne 0 ] || { echo "$account must not be root" >&2; exit 1; }
# Zellij puts its sockets in the owner's temporary directory, where the owner's own zellij looks.
if ! owner_tmpdir=$(sudo -u "$owner" /usr/bin/getconf DARWIN_USER_TEMP_DIR) || [ -z "$owner_tmpdir" ]; then
  echo "Cannot find the temporary directory of $owner" >&2; exit 1
fi
# An upgrade must retire the old jobs before changing their files. The Zellij session and its web
# server keep running, and the new terminal helper takes them over.
if [ "$start_mode" = start ]; then
  for job in rootkeel-agent rootkeel-terminal; do
    if launchctl print "system/$job" >/dev/null 2>&1; then launchctl bootout "system/$job" || true; fi
  done
fi
# Everything the jobs run, root-owned: whoever can write here can read the machine credential.
[ -d /opt ] || install -d -m755 -o root -g wheel /opt
install -d -m755 -o root -g wheel "$prefix"
"$python" - /opt "$prefix" <<'PYOWNER'
import os, stat, sys
for path in sys.argv[1:]:
    status = os.lstat(path)
    if not stat.S_ISDIR(status.st_mode) or status.st_uid != 0 or status.st_mode & 0o022:
        sys.exit(path + " must be a directory owned by root and writable by root alone")
PYOWNER
rm -rf "${prefix:?}/python" "${prefix:?}/rootkeel" "${prefix:?}/agent" "${prefix:?}/bin" "${prefix:?}/doc"
mv "$scratch/python" "$prefix/python"
install -d -m755 "$prefix/bin" "$prefix/doc"
install -m755 "$scratch/zellij" "$scratch/frpc" "$prefix/bin/"
cp -R "$project/rootkeel" "$project/agent" "$prefix/"
install -m644 "$project/notices/Zellij-MIT.txt" "$prefix/doc/zellij-LICENSE.md"
install -m644 "$scratch/LICENSE" "$prefix/doc/frp-LICENSE"
install -m644 "$project/LICENSE" "$project/THIRD_PARTY_NOTICES.md" "$prefix/doc/"
# Readable by the agent and the shared account whatever the checkout's umask was.
chown -R root:wheel "$prefix"
chmod -R u=rwX,go=rX "$prefix"
python=$prefix/python/bin/python3
install -d -m700 -o "$account" -g "$account" "$state"
chown "$account:$account" "$state"
chmod 700 "$state"
# Existing state, including the generated frpc config, stays the agent's alone.
"$python" - "$account" "$state" <<'PYSTATE'
import os, pwd, stat, sys
from pathlib import Path
account = pwd.getpwnam(sys.argv[1])
for name in ("machine.json", "frpc.toml", "ca.crt", "installed-packages.txt"):
    path = Path(sys.argv[2]) / name
    if not path.exists() and not path.is_symlink():
        continue
    if not stat.S_ISREG(path.lstat().st_mode):
        raise SystemExit("Agent state must contain regular files: " + name)
    os.chown(path, account.pw_uid, account.pw_gid, follow_symlinks=False)
    path.chmod(0o600)
PYSTATE
install -m600 -o "$account" -g "$account" "$source_credential" "$state/machine.json"
# Preserve private-CA enrollments when the CA originally lived in the user's
# home, which the agent's account cannot read.
"$python" - "$account" "$state/machine.json" <<'PYCA'
import json, os, pwd, shutil, sys
from pathlib import Path
path = Path(sys.argv[2])
config = json.loads(path.read_text())
if config.get("ca_file"):
    source = Path(config["ca_file"]).resolve()
    target = path.parent / "ca.crt"
    if not target.exists() or not os.path.samefile(source, target):
        shutil.copyfile(source, target)
    account = pwd.getpwnam(sys.argv[1])
    os.chown(target, account.pw_uid, account.pw_gid)
    target.chmod(0o600)
    config["ca_file"] = str(target)
    path.write_text(json.dumps(config))
PYCA
# The owner can create the helper socket; only the agent group can connect.
install -d -m2710 -o "$owner" -g "$account" "$helper"
chown "$owner:$account" "$helper"
chmod 2710 "$helper"
# launchd has no journal: each job writes its own log, which only it and root can read.
install -d -m755 -o root -g wheel "$logs"
touch "$logs/terminal.log" "$logs/agent.log"
chown "$owner:$(id -gn "$owner")" "$logs/terminal.log"
chown "$account:$account" "$logs/agent.log"
chmod 600 "$logs/terminal.log" "$logs/agent.log"
# Verify the enrollment target without printing the credential.
(cd "$prefix" && "$python" -c 'import json, sys; from rootkeel.agent import frpc_config
frpc_config(json.load(open(sys.argv[1])))' "$state/machine.json")
(cd "$prefix" && "$python" -m rootkeel.launchd "$daemons" "$owner" "$session" "$owner_tmpdir")
chown root:wheel "$daemons/rootkeel-terminal.plist" "$daemons/rootkeel-agent.plist"
if [ "$start_mode" = start ]; then
  for job in rootkeel-terminal rootkeel-agent; do
    launchctl enable "system/$job"
    launchctl bootstrap system "$daemons/$job.plist"
  done
fi
{ "$python" --version; "$python" -m pip list --format=freeze --disable-pip-version-check; } > "$state/installed-packages.txt"
chown "$account:$account" "$state/installed-packages.txt"
chmod 600 "$state/installed-packages.txt"
target=$("$python" -c 'import json, sys; c = json.load(open(sys.argv[1]))
print("%s via %s:%s" % (c.get("environment", "unnamed environment"), c["relay_host"], c.get("relay_port", 443)))' \
  "$state/machine.json")
printf 'Agent installed for %s; enrolled with %s; session %s; loopback ports 8082/8083.\n' "$owner" "$target" "$session"
