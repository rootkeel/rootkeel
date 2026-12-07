# SPDX-License-Identifier: AGPL-3.0-only
"""The macOS launchd jobs: who each runs as, with what, and that both survive as launchd reads them."""
import os
import plistlib
import pwd
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rootkeel import launchd

ALICE = pwd.struct_passwd(("alice", "*", 501, 20, "Alice", "/Users/alice", "/bin/zsh"))
ROOT = pwd.struct_passwd(("root", "*", 0, 0, "System Administrator", "/var/root", "/bin/sh"))


class Group:
    def __init__(self, name):
        self.gr_name = name


class JobTests(unittest.TestCase):
    def setUp(self):
        users = patch("rootkeel.launchd.pwd.getpwnam", side_effect={"alice": ALICE, "root": ROOT}.__getitem__)
        groups = patch("rootkeel.launchd.grp.getgrgid", side_effect={20: Group("staff"), 0: Group("wheel")}.__getitem__)
        users.start()
        groups.start()
        self.addCleanup(users.stop)
        self.addCleanup(groups.stop)

    def test_terminal_runs_as_the_owner_with_their_home_and_shell(self):
        job = launchd.terminal_job("alice", "work", "/var/folders/ab/xyz/T/")
        self.assertEqual((job["Label"], job["UserName"], job["GroupName"], job["WorkingDirectory"]),
                         ("rootkeel-terminal", "alice", "staff", "/Users/alice"))
        self.assertEqual(job["ProgramArguments"], ["/opt/rootkeel/python/bin/python3", "-m", "rootkeel.terminal"])
        environment = job["EnvironmentVariables"]
        self.assertEqual({key: environment[key] for key in ("HOME", "USER", "SHELL", "RT_SESSION", "TMPDIR",
                                                             "RT_TERMINAL_SOCKET", "PYTHONPATH")},
                         {"HOME": "/Users/alice", "USER": "alice", "SHELL": "/bin/zsh", "RT_SESSION": "work",
                          "TMPDIR": "/var/folders/ab/xyz/T/", "RT_TERMINAL_SOCKET": "/var/db/rootkeel-helper/terminal.sock",
                          "PYTHONPATH": "/opt/rootkeel"})
        # The installed Zellij comes before any other on the PATH.
        self.assertTrue(environment["PATH"].startswith("/opt/rootkeel/bin:"))
        self.assertNotIn("TMPDIR", launchd.terminal_job("alice", "main")["EnvironmentVariables"])

    def test_both_jobs_restart_on_failure_and_leave_zellij_running(self):
        for job in (launchd.terminal_job("alice", "main"), launchd.agent_job("main")):
            self.assertEqual(job["KeepAlive"], {"SuccessfulExit": False})
            self.assertIs(job["RunAtLoad"], True)
            self.assertIs(job["AbandonProcessGroup"], True)
            self.assertEqual(job["Umask"], 0o077)
            self.assertEqual(job["StandardErrorPath"], job["StandardOutPath"])
            self.assertTrue(job["StandardOutPath"].startswith("/var/log/rootkeel/"))

    def test_agent_runs_as_its_own_account_without_core_dumps(self):
        job = launchd.agent_job("work")
        self.assertEqual((job["Label"], job["UserName"], job["GroupName"], job["WorkingDirectory"]),
                         ("rootkeel-agent", "_rtagent", "_rtagent", "/opt/rootkeel"))
        self.assertEqual(job["ProgramArguments"], ["/opt/rootkeel/python/bin/python3", "-m", "rootkeel.agent"])
        environment = job["EnvironmentVariables"]
        self.assertEqual((environment["HOME"], environment["RT_MACHINE_FILE"], environment["RT_SESSION"]),
                         ("/var/db/rootkeel", "/var/db/rootkeel/machine.json", "work"))
        # frpc only from the root-owned directory: /usr/local/bin may belong to an administrator.
        self.assertEqual(environment["PATH"], "/opt/rootkeel/bin:/usr/bin:/bin:/usr/sbin:/sbin")
        self.assertEqual(job["SoftResourceLimits"], {"Core": 0})
        self.assertEqual(job["HardResourceLimits"], {"Core": 0})

    def test_sharing_root_runs_the_terminal_as_root(self):
        job = launchd.terminal_job("root", "main")
        self.assertEqual((job["UserName"], job["GroupName"], job["EnvironmentVariables"]["HOME"]),
                         ("root", "wheel", "/var/root"))

    def test_written_jobs_parse_and_are_not_writable_by_others(self):
        with tempfile.TemporaryDirectory() as directory:
            mask = os.umask(0o022)
            try:
                launchd.write(directory, "alice", "main", "/var/folders/ab/xyz/T/")
            finally:
                os.umask(mask)
            self.assertEqual(sorted(os.listdir(directory)), ["rootkeel-agent.plist", "rootkeel-terminal.plist"])
            for name, job in (("rootkeel-terminal.plist", launchd.terminal_job("alice", "main", "/var/folders/ab/xyz/T/")),
                              ("rootkeel-agent.plist", launchd.agent_job("main"))):
                path = Path(directory) / name
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
                self.assertEqual(plistlib.loads(path.read_bytes()), job)
                self.assertTrue(path.read_bytes().startswith(b"<?xml"))


if __name__ == "__main__":
    unittest.main()
