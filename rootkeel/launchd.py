# SPDX-License-Identifier: AGPL-3.0-only
"""The agent's two launchd jobs on macOS, in place of the systemd units agent/install.sh writes on Linux.

agent/install-macos.sh runs, with the Python it installed:

    python3 -m rootkeel.launchd DIRECTORY OWNER SESSION [TMPDIR]

which writes rootkeel-terminal.plist (the terminal helper and its Zellij session, as OWNER) and
rootkeel-agent.plist (the tunnel, as the agent's own account) into DIRECTORY, /Library/LaunchDaemons.
Both are LaunchDaemons, so they start at boot without anyone logging in. TMPDIR, the owner's own
temporary directory, puts Zellij's sockets where the owner's own `zellij attach` looks for them.
Standard library only.
"""
import grp
import os
import plistlib
import pwd
import sys
from pathlib import Path

PREFIX = "/opt/rootkeel"
PYTHON = PREFIX + "/python/bin/python3"
STATE = "/var/db/rootkeel"
SOCKET = "/var/db/rootkeel-helper/terminal.sock"
LOGS = "/var/log/rootkeel"
AGENT_ACCOUNT = "_rtagent"
# Root-owned binaries first: /usr/local/bin may belong to an administrator (Homebrew on Intel Macs).
PATH = PREFIX + "/bin:/usr/bin:/bin:/usr/sbin:/sbin"
SHELL_PATH = PREFIX + "/bin:/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def job(name, user, group, directory, environment):
    """One daemon running `python3 -m rootkeel.<name>` as user:group."""
    return {
        "Label": "rootkeel-" + name,
        "UserName": user,
        "GroupName": group,
        "ProgramArguments": [PYTHON, "-m", "rootkeel." + name],
        "WorkingDirectory": directory,
        "EnvironmentVariables": environment | {"PATH": environment.get("PATH", PATH), "PYTHONPATH": PREFIX,
                                               "RT_TERMINAL_SOCKET": SOCKET, "TERM": "xterm-256color"},
        "RunAtLoad": True,
        # Restarted when it fails, not when it is stopped (systemd's Restart=on-failure, RestartSec=3).
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 3,
        # The Zellij server and live shell outlive a restart of the job (systemd's KillMode=process).
        "AbandonProcessGroup": True,
        "Umask": 0o077,
        "StandardOutPath": f"{LOGS}/{name}.log",
        "StandardErrorPath": f"{LOGS}/{name}.log",
    }


def terminal_job(owner, session, tmpdir=None):
    account = pwd.getpwnam(owner)
    environment = {"HOME": account.pw_dir, "USER": owner, "LOGNAME": owner, "RT_SESSION": session,
                   "SHELL": account.pw_shell or "/bin/zsh", "LANG": "en_US.UTF-8", "PATH": SHELL_PATH}
    if tmpdir:
        environment["TMPDIR"] = tmpdir
    return job("terminal", owner, grp.getgrgid(account.pw_gid).gr_name, account.pw_dir, environment)


def agent_job(session):
    environment = {"HOME": STATE, "RT_MACHINE_FILE": STATE + "/machine.json", "RT_SESSION": session,
                   "SHELL": "/bin/sh"}
    definition = job("agent", AGENT_ACCOUNT, AGENT_ACCOUNT, PREFIX, environment)
    definition["SoftResourceLimits"] = definition["HardResourceLimits"] = {"Core": 0}
    return definition


def write(directory, owner, session, tmpdir=None):
    """Writes both jobs into directory, root-owned and not writable by others, as launchd requires."""
    for definition in (terminal_job(owner, session, tmpdir), agent_job(session)):
        path = Path(directory) / (definition["Label"] + ".plist")
        partial = path.with_name("." + path.name + ".new")
        partial.write_bytes(plistlib.dumps(definition))
        partial.chmod(0o644)
        os.replace(partial, path)


if __name__ == "__main__":
    if len(sys.argv) not in (4, 5):
        sys.exit(__doc__)
    write(*sys.argv[1:])
