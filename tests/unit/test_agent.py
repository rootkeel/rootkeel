# SPDX-License-Identifier: AGPL-3.0-only
"""The agent's API: Zellij tokens per grant, session names, the frpc target it dials, and its process protection."""
import os
import resource
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from rootkeel.agent import Agent, protect_process


class FakeZellij:
    """Zellij's web token store, as reached through the terminal helper."""
    def __init__(self):
        self.valid, self.minted = {}, 0

    async def command(self, *args):
        assert args[:2] == ("zellij", "web"), args
        if args[2] == "--create-token":
            self.minted += 1
            name = f"token_{len(self.valid) + 1}"
            self.valid[name] = f"secret-{self.minted}"
            return f"{name}: {self.valid[name]}\n"
        if args[2] == "--list-tokens":
            return "".join(f"{name}: created at now\n" for name in self.valid)
        if args[2] == "--revoke-all-tokens":
            self.valid.clear()
            return "Revoked all tokens\n"
        if args[2] == "--revoke-token" and args[3] in self.valid:
            del self.valid[args[3]]
            return "Successfully revoked token.\n"
        raise web.HTTPServiceUnavailable(text="Zellij command failed")


class AgentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.agent = Agent({"credential": "m" * 40})
        app = web.Application(middlewares=[self.agent.authenticate])
        app.router.add_post("/_agent/token", self.agent.token)
        app.router.add_post("/_agent/revoke", self.agent.revoke)
        app.router.add_post("/_agent/sessions", self.agent.sessions)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.headers = {"Authorization": "Bearer " + "m" * 40}

    async def asyncTearDown(self):
        await self.client.close()

    async def test_idempotent_token_issue_and_revoke(self):
        gid = "g_" + "a" * 24
        with patch("rootkeel.agent.command", AsyncMock(return_value="token_1: private-token\n")) as command:
            first = await self.client.post("/_agent/token", headers=self.headers, json={"grant_id": gid})
            second = await self.client.post("/_agent/token", headers=self.headers, json={"grant_id": gid})
            self.assertEqual(await first.json(), await second.json())
            self.assertEqual(command.await_count, 1)
            result = await self.client.post("/_agent/revoke", headers=self.headers,
                                            json={"grant_id": gid, "name": "token_1"})
            self.assertEqual(result.status, 200)
            command.assert_awaited_with("zellij", "web", "--revoke-token", "token_1")

    async def test_sessions_lists_zellij_session_names(self):
        with patch("rootkeel.agent.command", AsyncMock(return_value="main\nscratch\n../x\n")) as command:
            result = await self.client.post("/_agent/sessions", headers=self.headers, json={})
            self.assertEqual(await result.json(), {"sessions": ["main", "scratch"]})
            command.assert_awaited_once_with("zellij", "list-sessions", "--short", "--no-formatting")
            self.assertEqual((await self.client.post("/_agent/sessions", json={})).status, 401)

    async def test_sessions_from_an_older_helper_are_not_implemented(self):
        # A helper that does not know an operation refuses it, as it refuses anything else it does not know.
        async def old_helper(request):
            if await request.json() == ["zellij", "list-sessions", "--short", "--no-formatting"]:
                raise web.HTTPBadRequest(text="Unsupported Zellij operation")
            return web.Response(text="token_1: token\n")
        helper = web.Application()
        helper.router.add_post("/token", old_helper)
        runner = web.AppRunner(helper)
        await runner.setup()
        with tempfile.TemporaryDirectory() as directory:
            socket = os.path.join(directory, "terminal.sock")
            await web.UnixSite(runner, socket).start()
            try:
                with patch.dict(os.environ, {"RT_TERMINAL_SOCKET": socket}):
                    result = await self.client.post("/_agent/sessions", headers=self.headers, json={})
                    self.assertEqual((result.status, await result.text()), (501, "The terminal helper is older than the agent"))
                    result = await self.client.post("/_agent/token", headers=self.headers, json={"grant_id": "g_" + "b" * 24})
                    self.assertEqual(await result.json(), {"name": "token_1", "token": "token"})
            finally:
                await runner.cleanup()

    async def restart(self):
        await self.client.close()
        await self.asyncSetUp()
        await self.agent.reset_tokens()

    async def test_restart_then_revoke_leaves_no_valid_token(self):
        zellij = FakeZellij()
        gid = "g_" + "a" * 24
        with patch("rootkeel.agent.command", zellij.command):
            name = (await (await self.client.post("/_agent/token", headers=self.headers, json={"grant_id": gid})).json())["name"]
            await self.restart()
            self.assertEqual(zellij.valid, {})
            result = await self.client.post("/_agent/revoke", headers=self.headers, json={"grant_id": gid, "name": name})
            self.assertEqual(result.status, 200)
        self.assertEqual(zellij.valid, {})

    async def test_unknown_grant_revoke_leaves_no_token_but_spares_live_grant(self):
        zellij = FakeZellij()
        live = "g_" + "a" * 24
        with patch("rootkeel.agent.command", zellij.command):
            # A token this agent does not know about, e.g. left behind by lost agent state.
            await zellij.command("zellij", "web", "--create-token")
            minted = await (await self.client.post("/_agent/token", headers=self.headers, json={"grant_id": live})).json()
            for name in ("token_1", minted["name"], "token_9"):
                result = await self.client.post("/_agent/revoke", headers=self.headers,
                                                json={"grant_id": "g_" + "b" * 24, "name": name})
                self.assertEqual(result.status, 200)
        self.assertEqual(zellij.valid, {minted["name"]: minted["token"]})

    async def test_credentials_required_and_malformed_mapping_rejected(self):
        result = await self.client.post("/_agent/token", json={"grant_id": "g_" + "a" * 24})
        self.assertEqual(result.status, 401)
        result = await self.client.post("/_agent/token", headers=self.headers, json={"grant_id": "../bad"})
        self.assertEqual(result.status, 400)


class Extended(Agent):
    """An agent with one more operation, as a subclass adds one."""
    def routes(self):
        return super().routes() | {"echo": self.echo}

    async def echo(self, request):
        return web.json_response(await request.json())


class AgentApplicationTests(unittest.IsolatedAsyncioTestCase):
    """The routes behind the tunnel: the agent's operations, then Zellij's web server, but never for an operation."""
    HEADERS = {"Authorization": "Bearer " + "m" * 40}

    async def serve(self, agent):
        from rootkeel.agent import application
        client = TestClient(TestServer(application(agent)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def test_unknown_operations_are_refused_rather_than_passed_to_zellij(self):
        client = await self.serve(Agent({"credential": "m" * 40}))
        with patch("rootkeel.agent.forward", AsyncMock(return_value=web.Response(text="zellij"))) as zellij, \
                patch("rootkeel.agent.command", AsyncMock(return_value="main\n")):
            for method, path in (("POST", "/_agent/nosuch"), ("POST", "/_agent/token/extra"), ("GET", "/_agent/sessions"),
                                 ("POST", "/_agent/"), ("POST", "/_agent")):
                response = await client.request(method, path, headers=self.HEADERS, json={})
                self.assertEqual((response.status, await response.text()), (404, "Unknown agent operation"), path)
            zellij.assert_not_awaited()
            response = await client.post("/_agent/sessions", headers=self.HEADERS, json={})
            self.assertEqual(await response.json(), {"sessions": ["main"]})
            self.assertEqual(await (await client.get("/main", headers=self.HEADERS)).text(), "zellij")
        # The machine credential comes first, for operations known or not.
        self.assertEqual((await client.post("/_agent/nosuch", json={})).status, 401)

    async def test_a_subclass_serves_its_operation_and_announces_it(self):
        from rootkeel.agent import frpc_config
        agent = Extended({"credential": "m" * 40})
        client = await self.serve(agent)
        response = await client.post("/_agent/echo", headers=self.HEADERS, json={"x": 1})
        self.assertEqual(await response.json(), {"x": 1})
        self.assertEqual(agent.capabilities(), ["echo", "revoke", "sessions", "token"])
        text = frpc_config(FrpcTargetTests.MACHINE | {"relay_host": "relay.example.org"}, agent.capabilities())
        self.assertIn('metadatas.capabilities = "echo,revoke,sessions,token"\n', text)

    async def test_main_runs_a_subclass_and_stops_its_listeners_before_the_tunnel(self):
        import json
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from rootkeel import agent as module
        events = []

        class Recorded(Extended):
            async def start(self, app):
                events.append("start " + self.config["credential"])
                self.frpc = SimpleNamespace(returncode=1, wait=AsyncMock(return_value=1))  # The tunnel exits at once.

            async def stop(self, app):
                events.append("stop")
                await super().stop(app)

            async def listeners(self):
                async def stopped(app):
                    events.append("listener stopped")
                extra = web.Application()
                extra.on_cleanup.append(stopped)
                runner = web.AppRunner(extra)
                await runner.setup()
                events.append("listener started")
                return [runner]

        site = MagicMock(return_value=SimpleNamespace(start=AsyncMock()))
        with tempfile.TemporaryDirectory() as directory:
            machine = Path(directory) / "machine.json"
            machine.write_text(json.dumps({"credential": "m" * 40}))
            mask = os.umask(0o022)
            try:
                with patch.dict(os.environ, {"RT_MACHINE_FILE": str(machine)}), \
                        patch.object(module, "protect_process") as protect, patch.object(module.web, "TCPSite", site):
                    with self.assertRaisesRegex(RuntimeError, "frpc exited"):
                        await module.main(Recorded)
            finally:
                os.umask(mask)  # main() sets its own
        protect.assert_called_once_with()
        self.assertEqual(site.call_args.args[1:], ("127.0.0.1", 8083))
        self.assertEqual(events, ["start " + "m" * 40, "listener started", "listener stopped", "stop"])


class FrpcTargetTests(unittest.TestCase):
    MACHINE = {"id": "m_x", "credential": "c" * 40, "domain": "m_x.rt.internal"}

    def test_dials_enrolled_relay_host_and_port_only(self):
        from rootkeel.agent import frpc_config
        text = frpc_config(self.MACHINE | {"relay_host": "relay.staging.corp-example.net", "relay_port": 8443,
                                           "ca_file": "/etc/rt/staging-ca.crt"})
        self.assertIn('serverAddr = "relay.staging.corp-example.net"\nserverPort = 8443\n', text)
        self.assertIn('transport.tls.serverName = "relay.staging.corp-example.net"', text)
        # TLS trust must precede the proxy table to apply to the transport.
        self.assertLess(text.index("trustedCaFile"), text.index("[[proxies]]"))
        # The broker learns at the relay login which agent protocol this machine speaks.
        self.assertIn('metadatas.protocol = "1"\n', text)
        self.assertLess(text.index("metadatas.protocol"), text.index("[[proxies]]"))
        # And which operations it offers.
        self.assertIn('metadatas.capabilities = "revoke,sessions,token"\n', text)
        self.assertLess(text.index("metadatas.capabilities"), text.index("[[proxies]]"))

    def test_capability_names_are_plain(self):
        from rootkeel.agent import frpc_config
        target = self.MACHINE | {"relay_host": "relay.example.org"}
        for names in (["Token"], ["a,b"], ["x" * 33], [""], ["-x"], [7]):
            with self.assertRaises(ValueError, msg=names):
                frpc_config(target, names)
        self.assertIn('metadatas.capabilities = ""\n', frpc_config(target, []))

    def test_credential_without_port_defaults_to_https(self):
        from rootkeel.agent import frpc_config
        self.assertIn("serverPort = 443\n", frpc_config(self.MACHINE | {"relay_host": "relay.example.org"}))

    def test_incomplete_or_invalid_target_refused(self):
        from rootkeel.agent import frpc_config
        from rootkeel.config import ConfigError
        for change in ({}, {"relay_host": "10.0.0.5"}, {"relay_host": "relay.example.org", "relay_port": 0},
                       {"relay_host": "https://relay.example.org"}):
            with self.assertRaises(ConfigError, msg=change):
                frpc_config(self.MACHINE | change)


class TerminalSocketTests(unittest.TestCase):
    def test_terminal_socket_may_be_abstract(self):
        from rootkeel.agent import terminal_socket
        with patch.dict(os.environ, {"RT_TERMINAL_SOCKET": "@rootkeel/terminal"}):
            self.assertEqual(terminal_socket(), "\0rootkeel/terminal")
        with patch.dict(os.environ, {"RT_TERMINAL_SOCKET": "/run/x/terminal.sock"}):
            self.assertEqual(terminal_socket(), "/run/x/terminal.sock")


class ProtectProcessTests(unittest.TestCase):
    """Each platform's way to keep the agent's memory from debuggers and core dumps (test_process_isolation runs it for real)."""
    def protect(self, platform, result=0):
        libc = MagicMock()
        libc.prctl.return_value = libc.ptrace.return_value = result
        with patch("rootkeel.agent.sys.platform", platform), patch("rootkeel.agent.ctypes.CDLL", return_value=libc), \
                patch("resource.setrlimit") as setrlimit:
            protect_process()
        setrlimit.assert_called_once_with(resource.RLIMIT_CORE, (0, 0))
        return libc

    def test_linux_makes_the_process_undumpable(self):
        libc = self.protect("linux")
        libc.prctl.assert_called_once_with(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE, 0
        libc.ptrace.assert_not_called()

    def test_macos_refuses_debuggers(self):
        libc = self.protect("darwin")
        libc.ptrace.assert_called_once_with(31, 0, None, 0)  # PT_DENY_ATTACH
        libc.prctl.assert_not_called()

    def test_a_failure_stops_the_agent(self):
        for platform in ("linux", "darwin"):
            with self.assertRaises(OSError, msg=platform):
                self.protect(platform, result=-1)

    def test_other_platforms_are_refused(self):
        with patch("rootkeel.agent.sys.platform", "freebsd14"), patch("rootkeel.agent.ctypes.CDLL") as cdll:
            with self.assertRaisesRegex(RuntimeError, "Linux or macOS"):
                protect_process()
            cdll.assert_not_called()
