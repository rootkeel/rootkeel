# SPDX-License-Identifier: AGPL-3.0-only
"""Execute rt's public main with controlled network/process boundaries."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import signal
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

loader = importlib.machinery.SourceFileLoader("rt_cli", str(Path(__file__).resolve().parents[2] / "rt"))
spec = importlib.util.spec_from_loader(loader.name, loader)
rt = importlib.util.module_from_spec(spec)
loader.exec_module(rt)


class CLITests(unittest.TestCase):
    def run_main(self, request, child=None, url="https://term.test", extra=(), sleep=None):
        with tempfile.TemporaryDirectory() as directory:
            credential = Path(directory) / "owner"
            credential.write_text("private-owner")
            args = ["rt", "attach", "main", "--url", url, "--credential-file", str(credential), *extra]
            with patch.object(sys, "argv", args), patch.object(rt, "request", request), \
                 patch.object(rt.subprocess, "check_output", return_value="zellij 0.45.1\n"), \
                 patch.object(rt.subprocess, "Popen", child or Mock()), patch.object(rt.time, "sleep", sleep or Mock()), \
                 contextlib.redirect_stderr(io.StringIO()) as stderr:
                result = rt.main()
                return result, stderr.getvalue()

    def test_server_mismatch_refused_before_grant_or_native_process(self):
        request = Mock(return_value=b"0.44.3")
        child = Mock()
        result, message = self.run_main(request, child)
        self.assertEqual(result, 2)
        self.assertIn("Server version mismatch", message)
        self.assertEqual(request.call_count, 1)
        child.assert_not_called()

    def test_leading_hyphen_capability_and_reconnect_policy(self):
        grant = {"id": "g_" + "a" * 24, "token": "-finite-capability", "url": "https://owner.term.test/g/" + "g_" + "a" * 24 + "/main", "expires": time.time() + 60}
        state_checks = 0
        def request(base, path, credential, data=None, ca=None):
            nonlocal state_checks
            if path == "/api/version":
                return b"0.45.1"
            if path == "/api/grants":
                return json.dumps(grant).encode()
            if path == "/api/state":
                state_checks += 1
                record = {**grant, "revoked": "revoked" if state_checks > 1 else None}
                return json.dumps({"grants": [record]}).encode()
            if path == "/api/revoke":
                return b'{"ok":true}'
            raise AssertionError(path)
        child = Mock()
        result, message = self.run_main(request, child)
        self.assertEqual(result, 0)
        argv = child.call_args.args[0]
        self.assertIn("--token=-finite-capability", argv)
        self.assertNotIn("--token", argv)
        self.assertEqual(child.call_count, 1)  # No new process after revoke.
        self.assertIn("Grant ended: revoked", message)
        self.assertNotIn(grant["token"], message)
        self.assertFalse(Path(child.call_args.kwargs["env"]["HOME"]).exists())

    def test_open_grant_reconnects_past_the_old_limits_until_revoked(self):
        clock = [1000.0]
        # Permanent: the broker ends a grant only when it is revoked (or an operator set a time limit).
        grant = {"id": "g_" + "a" * 24, "token": "capability", "url": "https://owner.term.test/g/" + "g_" + "a" * 24 + "/main",
                 "expires": 1000.0 + 100 * 365 * 86400, "permanent": True}
        state_checks, revoked = 0, []
        def request(base, path, credential, data=None, ca=None):
            nonlocal state_checks
            if path == "/api/version":
                return b"0.45.1"
            if path == "/api/grants":
                self.assertNotIn("ttl", data)
                self.assertNotIn("idle", data)
                return json.dumps(grant).encode()
            if path == "/api/state":
                state_checks += 1
                record = {**grant, "idle": None, "revoked": "revoked" if state_checks > 3 else None}
                return json.dumps({"grants": [record]}).encode()
            if path == "/api/revoke":
                revoked.append(clock[0])
                return b'{"ok":true}'
            raise AssertionError(path)
        def dropped(*args, **kwargs):
            clock[0] += 9 * 3600  # Each connection drops after longer than the old eight-hour cap.
            return Mock()
        child = Mock(side_effect=dropped)
        with patch.object(rt.time, "time", lambda: clock[0]):
            result, message = self.run_main(request, child)
        self.assertEqual(result, 0)
        self.assertEqual(child.call_count, 3)  # The same grant reconnected twice, with no new grant.
        self.assertEqual(message.count("Disconnected; retrying"), 3)
        self.assertIn("Grant ended: revoked", message)
        self.assertEqual(revoked, [1000.0 + 3 * 9 * 3600])

    def test_attach_shows_the_services_reason_when_access_ends(self):
        grant = {"id": "g_" + "a" * 24, "token": "capability", "url": "https://owner.term.test/g/" + "g_" + "a" * 24 + "/main",
                 "expires": 1e12, "permanent": True}
        refused = b"Host not allowed"
        for status, body, shown, hinted in ((403, refused, "Access ended (403): " + refused.decode(), False),
                                            (401, b"Owner credential required", "Access ended (401): Owner credential required", True)):
            def request(base, path, credential, data=None, ca=None):
                if path == "/api/version":
                    return b"0.45.1"
                if path == "/api/grants":
                    return json.dumps(grant).encode()
                if path == "/api/state":
                    raise urllib.error.HTTPError(base + path, status, "Refused", {}, io.BytesIO(body))
                if path == "/api/revoke":
                    return b'{"ok":true}'
                raise AssertionError(path)
            result, message = self.run_main(request, Mock())
            self.assertEqual(result, 0)
            self.assertIn(shown, message)
            self.assertNotIn("revoked", message)
            self.assertEqual("run rt login" in message, hinted)

    def test_operator_time_limit_still_ends_attach(self):
        clock = [1000.0]
        grant = {"id": "g_" + "a" * 24, "token": "capability", "url": "https://owner.term.test/g/" + "g_" + "a" * 24 + "/main",
                 "expires": 1060.0, "permanent": False}
        def request(base, path, credential, data=None, ca=None):
            if path == "/api/version":
                return b"0.45.1"
            if path in ("/api/grants", "/api/state"):
                return json.dumps(grant if path == "/api/grants" else {"grants": [{**grant, "revoked": None}]}).encode()
            if path == "/api/revoke":
                return b'{"ok":true}'
            raise AssertionError(path)
        def dropped(*args, **kwargs):
            clock[0] += 120
            return Mock()
        child = Mock(side_effect=dropped)
        with patch.object(rt.time, "time", lambda: clock[0]):
            result, message = self.run_main(request, child)
        self.assertEqual((result, child.call_count), (0, 1))
        self.assertIn("Grant ended: expired", message)

    def test_grants_lists_open_grants(self):
        state = {"grants": [{"id": "g_" + "a" * 24, "machine": "m_x", "session": "main", "expires": 1e12, "permanent": True, "revoked": None},
                            {"id": "g_" + "b" * 24, "machine": "m_x", "session": "old", "expires": 1e12, "permanent": True, "revoked": "revoked"}]}
        result, out, err = self.run_cli(["grants"], lambda base, path, *rest, **kw: json.dumps(state).encode())
        self.assertEqual(result, 0)
        self.assertIn("g_" + "a" * 24 + "  m_x      main     when revoked", out)
        self.assertNotIn("g_" + "b" * 24, out)
        self.assertIn("rt revoke GRANT", out)

    def grant_server(self, grant, calls):
        def request(base, path, credential, data=None, ca=None):
            calls.append((base, path))
            if path == "/api/version":
                return b"0.45.1"
            if path == "/api/grants":
                return json.dumps(grant).encode()
            if path == "/api/state":
                # Attach once, then end as revoked.
                ended = sum(p == "/api/state" for _, p in calls) > 1
                return json.dumps({"grants": [{**grant, "revoked": "revoked" if ended else None}]}).encode()
            if path == "/api/revoke":
                return b'{"ok":true}'
            raise AssertionError(path)
        return request

    def test_non_default_origin_attach_url(self):
        origin = "https://term.staging.corp-example.net:8443"
        grant = {"id": "g_" + "a" * 24, "token": "capability", "expires": time.time() + 60,
                 "url": "https://owner.term.staging.corp-example.net:8443/g/" + "g_" + "a" * 24 + "/main"}
        calls, child = [], Mock()
        result, message = self.run_main(self.grant_server(grant, calls), child, url=origin + "/")
        self.assertEqual(result, 0)
        self.assertEqual(child.call_args.args[0][1], "attach")
        self.assertTrue(child.call_args.args[0][2].startswith("http://127.0.0.1:"))
        self.assertTrue(child.call_args.args[0][2].endswith("/main"))
        self.assertTrue(all(base == origin for base, _ in calls))

    def test_attach_url_from_another_environment_refused_and_grant_revoked(self):
        path = "/g/" + "g_" + "a" * 24 + "/main"
        for url in ("https://term.dev.corp-example.net/main", "https://term.staging.corp-example.net/main",
                    "https://term.staging.corp-example.net:8443/other", "https://term.staging.corp-example.net:8443" + path,
                    "https://owner.term.dev.corp-example.net:8443" + path, "https://owner.term.staging.corp-example.net" + path,
                    "https://a.b.term.staging.corp-example.net:8443" + path, "https://owner.staging.corp-example.net:8443" + path,
                    "https://alice.term.staging.corp-example.net:8443" + path):
            grant = {"id": "g_" + "a" * 24, "token": "capability", "url": url, "expires": time.time() + 60}
            calls, child = [], Mock()
            result, message = self.run_main(self.grant_server(grant, calls), child,
                                            url="https://term.staging.corp-example.net:8443")
            self.assertEqual(result, 2, url)
            child.assert_not_called()
            self.assertIn("is not on https://term.staging.corp-example.net:8443", message)
            self.assertEqual(calls[-1][1], "/api/revoke")

    def test_attach_url_on_an_owner_host_the_server_reports(self):
        # A server that serves each owner on a host of their own reports the domain of those hosts with the grant.
        path = "/g/" + "g_" + "a" * 24 + "/main"
        for url, domain in (("https://alice.corp-example.net:8443" + path, "corp-example.net"),
                            ("https://alice.term.corp-example.net:8443" + path, "term.corp-example.net"),
                            ("https://owner.corp-example.net:8443" + path, "corp-example.net"),
                            ("https://0wner-2.corp-example.net:8443" + path, "corp-example.net")):
            grant = {"id": "g_" + "a" * 24, "token": "capability", "url": url, "terminal_domain": domain,
                     "expires": time.time() + 60}
            calls, child = [], Mock()
            result, message = self.run_main(self.grant_server(grant, calls), child,
                                            url="https://term.corp-example.net:8443")
            self.assertEqual(result, 0, url)
            self.assertEqual(child.call_args.args[0][1], "attach")

    def test_attach_url_off_the_reported_owner_hosts_refused_and_grant_revoked(self):
        path = "/g/" + "g_" + "a" * 24 + "/main"
        base = "https://term.corp-example.net:8443"
        for url, domain, origin in (
                # Never the API's own host.
                ("https://term.corp-example.net:8443" + path, "corp-example.net", base),
                # Unreported, only owner.<base host>.
                ("https://alice.corp-example.net:8443" + path, None, base),
                ("https://alice.term.corp-example.net:8443" + path, None, base),
                # The domain must be the base's host or its parent, and the URL one label below it.
                ("https://alice.other-example.net:8443" + path, "other-example.net", base),
                ("https://alice.net:8443" + path, "net", base),
                ("https://alice.corp-example.net:8443" + path, "term.corp-example.net", base),
                ("https://a.b.corp-example.net:8443" + path, "corp-example.net", base),
                ("https://a.b.corp-example.net:8443" + path, "b.corp-example.net", base),
                ("https://alice.term.test" + path, "test", "https://term.test"),
                ("https://alice.test" + path, "test", "https://term.test"),
                # The parent only of a host of three labels or more, so never a one-label suffix.
                ("https://alice.org" + path, "org", "https://duckdns.org"),
                ("https://alice.uk" + path, "uk", "https://co.uk"),
                # The base's scheme and port, a valid label, a domain that is text.
                ("https://alice.corp-example.net" + path, "corp-example.net", base),
                ("https://alice.corp-example.net:9443" + path, "corp-example.net", base),
                ("http://alice.corp-example.net:8443" + path, "corp-example.net", base),
                ("https://-alice.corp-example.net:8443" + path, "corp-example.net", base),
                ("https://al_ice.corp-example.net:8443" + path, "corp-example.net", base),
                ("https://" + "a" * 64 + ".corp-example.net:8443" + path, "corp-example.net", base),
                ("https://alice.corp-example.net:8443" + path, ["corp-example.net"], base),
                ("https://alice.corp-example.net:8443" + path, "", base),
                # No domains below an address.
                ("https://1.0.113.10" + path, "0.113.10", "https://203.0.113.10"),
                ("https://alice.203.0.113.10" + path, "203.0.113.10", "https://203.0.113.10")):
            grant = {"id": "g_" + "a" * 24, "token": "capability", "url": url, "terminal_domain": domain,
                     "expires": time.time() + 60}
            calls, child = [], Mock()
            result, message = self.run_main(self.grant_server(grant, calls), child, url=origin)
            self.assertEqual(result, 2, (url, domain))
            child.assert_not_called()
            self.assertIn("is not on " + origin, message)
            self.assertEqual(calls[-1][1], "/api/revoke")

    def run_cli(self, argv, request):
        with tempfile.TemporaryDirectory() as directory:
            credential = Path(directory) / "owner"
            credential.write_text("private-owner")
            args = ["rt", *argv, "--url", "https://term.test", "--credential-file", str(credential)]
            with patch.object(sys, "argv", args), patch.object(rt, "request", request), \
                    contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
                return rt.main(), stdout.getvalue(), stderr.getvalue()

    def test_grant_and_revoke_show_the_servers_reason(self):
        gid = "g_" + "a" * 24
        for argv, code, body, shown in (
                (["grant", "nosuch"], 404, b"No session nosuch on machine m_x. Existing sessions: main.",
                 "rt grant refused (404): No session nosuch on machine m_x. Existing sessions: main."),
                (["revoke", gid], 404, b"No such session grant", "rt revoke refused (404): No such session grant"),
                (["grant", "main"], 429, b"Grant limit reached", "rt grant refused (429): Grant limit reached"),
                # Only printable text: no terminal control sequences from a response body.
                (["revoke", gid], 403, b"\x1b[2JOrigin \x07not allowed", "rt revoke refused (403):  [2JOrigin  not allowed"),
                # A proxy's HTML error page gives way to its status reason.
                (["grant", "main"], 502, b"<html><body>nginx</body></html>", "rt grant refused (502): Bad Gateway")):
            def request(base, path, credential, data=None, ca=None):
                raise urllib.error.HTTPError(base + path, code, "Bad Gateway" if code == 502 else "Error", {}, io.BytesIO(body))
            result, out, err = self.run_cli(argv, request)
            self.assertEqual((result, out), (1, ""), argv)
            self.assertEqual(err.strip(), shown)
            self.assertNotIn("private-owner", err)

    def test_grant_qr_shows_a_code_that_signs_a_phone_in(self):
        gid = "g_" + "b" * 24
        grant = {"id": gid, "token": "Secret-Token_123", "machine": "m_x", "url": "https://owner.term.test/g/" + gid + "/main",
                 "expires": time.time() + 60, "permanent": True}
        calls = []
        def request(base, path, credential, data=None, ca=None):
            calls.append((path, data))
            return json.dumps(grant).encode()
        result, out, err = self.run_cli(["grant", "main", "--qr"], request)
        self.assertEqual((result, err), (0, ""))
        self.assertEqual(calls, [("/api/grants", {"session": "main"})])
        *code, url, note = out.splitlines()
        # The credential travels only inside the code, in the URL fragment, which browsers never send to a server.
        self.assertNotIn("Secret-Token_123", out)
        self.assertEqual(url, grant["url"])
        self.assertEqual(note, "Scan it with a phone's camera to open session main there, signed in. Whoever scans it can "
                               f"use that terminal, so treat it like a password; end it with rt revoke {gid}.")
        # Dark on light whatever the terminal's colours: each line sets both, and resets them at its end.
        self.assertTrue(all(line.startswith("\x1b[30;107m") and line.endswith("\x1b[0m") for line in code))
        cells = [line.removeprefix("\x1b[30;107m").removesuffix("\x1b[0m") for line in code]
        modules = [[cell in "▀█" for cell in line] for line in cells], [[cell in "▄█" for cell in line] for line in cells]
        modules = [row for pair in zip(*modules) for row in pair]
        expected = rt.qr_matrix((grant["url"] + "#token=Secret-Token_123").encode())
        size, border = len(expected), rt.QR_BORDER
        self.assertEqual(border, 4)
        # A light border of four modules on every side (the last line's lower half is light too).
        self.assertEqual({len(line) for line in cells}, {size + 2 * border})
        self.assertEqual(len(modules), size + 2 * border + 1)
        self.assertFalse(any(any(row) for row in modules[:border] + modules[border + size:]))
        self.assertFalse(any(any(row[:border] + row[border + size:]) for row in modules))
        self.assertEqual([row[border:border + size] for row in modules[border:border + size]], expected)

    def test_grant_qr_on_an_owner_host_the_server_reports(self):
        gid = "g_" + "b" * 24
        grant = {"id": gid, "token": "Secret-Token_123", "url": "https://alice.term.test/g/" + gid + "/main",
                 "terminal_domain": "term.test"}
        result, out, err = self.run_cli(["grant", "main", "--qr"], Mock(return_value=json.dumps(grant).encode()))
        self.assertEqual((result, err), (0, ""))
        self.assertEqual(out.splitlines()[-2], grant["url"])
        for domain in (None, "test", "alice.term.test"):
            calls = []
            def request(base, path, credential, data=None, ca=None):
                calls.append(path)
                return json.dumps(grant | {"terminal_domain": domain}).encode()
            result, out, err = self.run_cli(["grant", "main", "--qr"], request)
            self.assertEqual((result, out, calls), (2, "", ["/api/grants", "/api/revoke"]), domain)
            self.assertIn("is not on https://term.test; the grant was revoked", err)

    def test_grant_qr_refuses_a_url_off_this_server_and_revokes_the_grant(self):
        gid = "g_" + "b" * 24
        for url in ("https://owner.evil.test/g/" + gid + "/main", "https://owner.term.test/g/" + gid + "/main#x",
                    "https://owner.term.test/g/" + gid + "/other", "http://owner.term.test/g/" + gid + "/main"):
            calls = []
            def request(base, path, credential, data=None, ca=None):
                calls.append(path)
                return json.dumps({"id": gid, "token": "Secret-Token_123", "url": url}).encode()
            result, out, err = self.run_cli(["grant", "main", "--qr"], request)
            self.assertEqual((result, out), (2, ""), url)
            self.assertEqual(calls, ["/api/grants", "/api/revoke"])
            self.assertIn("is not on https://term.test; the grant was revoked", err)
            self.assertNotIn("Secret-Token_123", err)

    def test_qr_goes_with_grant_only(self):
        request = Mock()
        for action in (["attach", "main"], ["grants"], ["revoke", "g_" + "b" * 24]):
            with self.assertRaises(SystemExit) as raised:
                self.run_cli([*action, "--qr"], request)
            self.assertEqual(raised.exception.code, 2)
        request.assert_not_called()

    def test_grant_without_qr_still_prints_the_json(self):
        grant = {"id": "g_" + "b" * 24, "token": "Secret-Token_123", "url": "https://owner.term.test/g/g_" + "b" * 24 + "/main"}
        result, out, _ = self.run_cli(["grant", "main"], Mock(return_value=json.dumps(grant).encode()))
        self.assertEqual((result, json.loads(out)), (0, grant))

    def test_unknown_session_is_created_only_when_asked(self):
        sent = []
        def request(base, path, credential, data=None, ca=None):
            sent.append((path, data))
            return b'{"id": "g_x"}'
        self.assertEqual(self.run_cli(["grant", "main"], request)[0], 0)
        self.assertEqual(self.run_cli(["grant", "scratch", "--create"], request)[0], 0)
        self.assertEqual(sent, [("/api/grants", {"session": "main"}),
                                ("/api/grants", {"session": "scratch", "create": True})])
        calls, child = [], Mock()
        grant = {"id": "g_" + "a" * 24, "token": "capability", "expires": time.time() + 60,
                 "url": "https://owner.term.test/g/" + "g_" + "a" * 24 + "/main"}
        server = self.grant_server(grant, calls)
        def recording(base, path, credential, data=None, ca=None):
            sent.append((path, data))
            return server(base, path, credential, data, ca)
        self.run_main(recording, child, extra=["--create"])
        self.assertIn(("/api/grants", {"session": "main", "create": True}), sent)

    def gateway_capture(self):
        gateways, enter = [], rt.NativeGateway.__enter__
        def capture(gateway):
            gateways.append(gateway)
            return enter(gateway)
        return gateways, patch.object(rt.NativeGateway, "__enter__", capture)

    def test_detach_ends_attach_without_reconnecting(self):
        grant = {"id": "g_" + "a" * 24, "token": "capability", "expires": time.time() + 600,
                 "url": "https://owner.term.test/g/" + "g_" + "a" * 24 + "/main"}
        calls = []
        def request(base, path, credential, data=None, ca=None):
            calls.append(path)
            if path == "/api/state":  # Revoked only after several reconnects: never, when detaching works.
                return json.dumps({"grants": [{**grant, "revoked": "revoked" if calls.count(path) > 3 else None}]}).encode()
            return self.grant_server(grant, [])(base, path, credential, data, ca)
        gateways, capture = self.gateway_capture()
        # Zellij closed the WebSocket on purpose (Ctrl+Alt+g, d): the native client exits once.
        child = Mock(side_effect=lambda *args, **kwargs: setattr(gateways[0], "ended", True) or Mock())
        with capture:
            result, message = self.run_main(request, child)
        self.assertEqual((result, child.call_count), (0, 1))
        self.assertIn("Detached from session main, or it ended; not reconnecting.", message)
        self.assertNotIn("retrying", message)
        self.assertEqual(calls[-1], "/api/revoke")

    def test_dropped_connection_reconnects_and_ctrl_c_while_waiting_stops(self):
        grant = {"id": "g_" + "a" * 24, "token": "capability", "expires": time.time() + 600,
                 "url": "https://owner.term.test/g/" + "g_" + "a" * 24 + "/main"}
        calls = []
        def request(base, path, credential, data=None, ca=None):
            calls.append(path)
            if path == "/api/state":
                return json.dumps({"grants": [{**grant, "revoked": None}]}).encode()
            return self.grant_server(grant, [])(base, path, credential, data, ca)
        child = Mock()  # The connection dropped: no close frame, so the gateway did not see one.
        result, message = self.run_main(request, child, sleep=Mock(side_effect=[None, KeyboardInterrupt]))
        self.assertEqual((result, child.call_count), (0, 2))
        self.assertEqual(message.count("Disconnected; retrying"), 2)
        self.assertIn("Stopped; the session keeps running on the machine.", message)
        self.assertEqual(calls[-1], "/api/revoke")

    def test_closing_the_terminal_window_revokes_the_grant(self):
        grant = {"id": "g_" + "a" * 24, "token": "capability", "expires": 1e12, "permanent": True,
                 "url": "https://owner.term.test/g/" + "g_" + "a" * 24 + "/main"}
        for number in (signal.SIGHUP, signal.SIGTERM):
            with self.subTest(signal=number.name):
                for restore in (signal.SIGHUP, signal.SIGTERM):
                    self.addCleanup(signal.signal, restore, signal.getsignal(restore))
                calls = []
                def request(base, path, credential, data=None, ca=None):
                    calls.append((path, data))
                    if path == "/api/state":
                        return json.dumps({"grants": [{**grant, "revoked": None}]}).encode()
                    return self.grant_server(grant, [])(base, path, credential, data, ca)
                process = Mock()
                # The signal arrives while attached; the second wait is rt terminating the native client.
                waits = iter([lambda: signal.raise_signal(number), lambda: None])
                process.wait.side_effect = lambda: next(waits)()
                result, message = self.run_main(request, Mock(return_value=process))
                self.assertEqual(result, 0)
                process.terminate.assert_called_once()
                self.assertIn("Stopped; the session keeps running on the machine.", message)
                self.assertEqual(calls[-1], ("/api/revoke", {"id": grant["id"]}))

    def test_enrollment_bound_to_requested_environment(self):
        for origin, expected in (("https://term.staging.corp-example.net:8443", 0), ("https://term.dev.corp-example.net", 2)):
            enrolled = {"id": "m_x", "credential": "c" * 40, "relay_host": "relay.staging.corp-example.net",
                        "relay_port": 8443, "environment": "staging", "origin": origin, "domain": "m_x.rt.internal"}
            with tempfile.TemporaryDirectory() as directory:
                target = Path(directory) / "machine.json"
                args = ["rt", "enroll", str(target), "--url", "https://term.staging.corp-example.net:8443"]
                with patch.object(sys, "argv", args), patch.object(rt, "request", Mock(return_value=json.dumps(enrolled).encode())), \
                     patch.object(rt.getpass, "getpass", return_value="code"), \
                     contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(rt.main(), expected, origin)
                self.assertEqual(target.exists(), expected == 0)
                if expected:
                    # The refused credential is live on that server; name it for revocation, never print it.
                    self.assertIn("rt machine-revoke m_x ", stderr.getvalue())
                    self.assertNotIn("c" * 40, stderr.getvalue() + stdout.getvalue())
                if expected == 0:
                    self.assertEqual(json.loads(target.read_text())["relay_port"], 8443)
                    self.assertIn("environment staging", stdout.getvalue())
                    self.assertIn("relay.staging.corp-example.net:8443", stdout.getvalue())


class MachineCLITests(unittest.TestCase):
    """Several machines per owner: rt machines lists them, --machine picks one for grant, attach and machine-revoke."""

    def run_cli(self, argv, request, env=None):
        with tempfile.TemporaryDirectory() as directory:
            credential = Path(directory) / "owner"
            credential.write_text("private-owner")
            args = ["rt", *argv, "--url", "https://term.test", "--credential-file", str(credential)]
            with patch.object(sys, "argv", args), patch.object(rt, "request", request), patch.dict(os.environ, env or {}), \
                    contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
                return rt.main(), stdout.getvalue(), stderr.getvalue()

    def test_machines_lists_names_and_state(self):
        state = {"grants": [], "machines": [
            {"id": "m_" + "a" * 24, "name": "laptop", "enabled": True, "enrolled": 1791900000, "protocol": 1},
            {"id": "m_" + "b" * 24, "name": None, "enabled": False, "enrolled": 1791800000, "protocol": None}]}
        result, out, _ = self.run_cli(["machines"], lambda *args, **kwargs: json.dumps(state).encode())
        self.assertEqual(result, 0)
        self.assertRegex(out, r"m_a{24}\s+laptop\s+enabled\s")
        self.assertRegex(out, r"m_b{24}\s+-\s+revoked\s")
        result, out, _ = self.run_cli(["machines"], lambda *args, **kwargs: b'{"grants": [], "machines": []}')
        self.assertIn("No machine is enrolled yet", out)

    def test_machine_is_sent_with_grants_and_machine_revoke(self):
        sent = []

        def request(base, path, credential, data=None, ca=None):
            sent.append((path, data))
            return b'{"id": "g_x", "ok": true, "machine": "m_x"}'
        self.assertEqual(self.run_cli(["grant", "main", "--machine", "laptop"], request)[0], 0)
        self.assertEqual(self.run_cli(["grant", "main"], request, env={"RT_MACHINE": "desktop"})[0], 0)
        self.assertEqual(self.run_cli(["grant", "main"], request)[0], 0)
        self.assertEqual(self.run_cli(["machine-revoke", "laptop"], request)[0], 0)
        result, out, _ = self.run_cli(["machine-revoke", "--machine", "m_x"], request)
        self.assertIn("Revoked machine m_x", out)
        self.assertEqual(sent, [("/api/grants", {"session": "main", "machine": "laptop"}),
                                ("/api/grants", {"session": "main", "machine": "desktop"}),
                                ("/api/grants", {"session": "main"}),
                                ("/api/machine-revoke", {"machine": "laptop"}),
                                ("/api/machine-revoke", {"machine": "m_x"})])

    def test_several_machines_without_a_choice_shows_the_servers_list(self):
        def request(base, path, credential, data=None, ca=None):
            raise urllib.error.HTTPError(base + path, 409, "Conflict", {}, io.BytesIO(
                b"Several machines are enrolled; choose one with --machine: laptop, desktop"))
        result, _, err = self.run_cli(["grant", "main"], request)
        self.assertEqual(result, 1)
        self.assertIn("choose one with --machine: laptop, desktop", err)

    def test_attach_checks_the_version_of_the_granted_machine(self):
        grant = {"id": "g_" + "a" * 24, "token": "capability", "machine": "m_" + "c" * 24, "expires": 1e12, "permanent": True,
                 "url": "https://owner.term.test/g/" + "g_" + "a" * 24 + "/main"}
        calls = []

        def request(base, path, credential, data=None, ca=None):
            calls.append((path, data))
            if path.startswith("/api/version"):
                return b"0.45.1"
            if path == "/api/grants":
                return json.dumps(grant).encode()
            if path == "/api/state":
                ended = sum(p == "/api/state" for p, _ in calls) > 1
                return json.dumps({"grants": [{**grant, "revoked": "revoked" if ended else None}]}).encode()
            return b'{"ok": true}'
        with tempfile.TemporaryDirectory() as directory:
            credential = Path(directory) / "owner"
            credential.write_text("private-owner")
            args = ["rt", "attach", "main", "--machine", "laptop", "--url", "https://term.test", "--credential-file", str(credential)]
            with patch.object(sys, "argv", args), patch.object(rt, "request", request), \
                    patch.object(rt.subprocess, "check_output", return_value="zellij 0.45.1\n"), \
                    patch.object(rt.subprocess, "Popen", Mock()), patch.object(rt.time, "sleep", Mock()), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(rt.main(), 0)
        paths = [path for path, _ in calls]
        # Before the grant, the machine asked for; afterwards, the one the grant opened.
        self.assertEqual(paths[0], "/api/version?machine=laptop")
        self.assertEqual(calls[1], ("/api/grants", {"session": "main", "machine": "laptop"}))
        self.assertIn("/api/version?machine=m_" + "c" * 24, paths)

    def test_enrollment_names_the_machine_and_prints_the_code_once(self):
        sent = []

        def request(base, path, credential, data=None, ca=None):
            sent.append((path, data))
            return json.dumps({"code": "one-use-code", "expires_in": 300, "name": "laptop"}).encode()
        result, out, _ = self.run_cli(["enrollment", "--name", "laptop"], request)
        self.assertEqual(result, 0)
        self.assertEqual(sent, [("/api/enrollment", {"name": "laptop"})])
        self.assertEqual(out.count("one-use-code"), 1)
        self.assertIn("valid 5 minutes", out)
        self.run_cli(["enrollment"], request)
        self.assertEqual(sent[-1], ("/api/enrollment", {}))


class LoginCLITests(unittest.TestCase):
    """rt login: the owner credential, checked against the server, then saved privately and used by default."""

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        environment = patch.dict(os.environ, {"HOME": home.name})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("RT_URL", "RT_CREDENTIAL_FILE", "RT_MACHINE"):
            os.environ.pop(name, None)
        self.credential, self.origin, self.calls = "c" * 64, "https://term.test", []

    def server(self, base, path, credential, data=None, ca=None):
        self.calls.append((base, path, credential, data))
        if path == "/api/sign-in":  # A server that offers the owner credential only.
            return b'{"methods": ["owner-credential"]}'
        if path == "/api/state":
            if credential != self.credential:
                raise urllib.error.HTTPError(base + path, 401, "Unauthorized", {}, io.BytesIO(b"Owner credential required"))
            return b'{"machines": [], "grants": []}'
        raise AssertionError(path)

    def rt(self, *argv, typed=None, request=None):
        typed = self.credential if typed is None else typed
        with patch.object(sys, "argv", ["rt", *argv]), patch.object(rt, "request", request or self.server), \
                patch.object(rt.sys.stdin, "isatty", return_value=True), \
                patch.object(rt.getpass, "getpass", return_value=typed) as prompt, \
                contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
            result = rt.main()
        return result, stdout.getvalue(), stderr.getvalue(), prompt.call_count

    def mode(self, path):
        return path.stat().st_mode & 0o777

    def test_login_saves_a_private_credential_and_rt_then_just_works(self):
        (self.home / ".config" / "rt").mkdir(parents=True, mode=0o755)
        (self.home / ".config" / "rt").chmod(0o755)
        result, out, err, prompts = self.rt("login", "--url", self.origin)
        self.assertEqual((result, prompts), (0, 1), err)
        self.assertIn("Signed in to term.test", out)
        self.assertIn("No machine is enrolled yet", out)
        self.assertNotIn(self.credential, out + err)
        # Checked against the server before anything is saved, once rt asked how to sign in.
        self.assertEqual(self.calls, [(self.origin, "/api/sign-in", "", None), (self.origin, "/api/state", self.credential, None)])
        directory = self.home / ".config" / "rt" / "term.test"
        self.assertEqual((directory / "credential").read_text(), self.credential + "\n")
        self.assertEqual([self.mode(p) for p in (directory.parent, directory, directory / "credential")], [0o700, 0o700, 0o600])
        self.assertEqual(((directory.parent / "url").read_text(), self.mode(directory.parent / "url")), (self.origin + "\n", 0o600))
        self.assertEqual(sorted(p.name for p in directory.iterdir()), ["credential"])
        # No RT_URL and no RT_CREDENTIAL_FILE: rt finds both, and prompts for nothing.
        self.calls.clear()
        result, out, err, prompts = self.rt("grants")
        self.assertEqual((result, prompts, self.calls), (0, 0, [(self.origin, "/api/state", self.credential, None)]))
        # RT_CREDENTIAL_FILE, when set, still wins.
        owner = self.home / "owner-credential"
        owner.write_text("other-credential\n")
        self.calls.clear()
        self.rt("grants", "--credential-file", str(owner))
        self.assertEqual(self.calls[0][2], "other-credential")

    def test_login_reads_a_piped_credential(self):
        with patch.object(sys, "argv", ["rt", "login", "--url", self.origin]), patch.object(rt, "request", self.server), \
                patch.object(rt.sys, "stdin", io.StringIO(self.credential + "\n")), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(rt.main(), 0)
        self.assertTrue((self.home / ".config/rt/term.test/credential").is_file())

    def test_each_server_keeps_its_own_credential(self):
        self.origin = "https://term.staging.corp-example.net:8443"
        self.assertEqual(self.rt("login", "--url", self.origin)[0], 0)
        self.assertTrue((self.home / ".config/rt/term.staging.corp-example.net:8443/credential").is_file())
        self.assertFalse((self.home / ".config/rt/term.test").exists())

    def test_a_refused_or_malformed_credential_saves_nothing(self):
        for typed, code, shown in (("w" * 64, 1, "rt login refused (401): Owner credential required"),
                                   ("short", 2, "at least 32 characters"),
                                   ("c" * 40 + " " + "c" * 10, 2, "at least 32 characters")):
            result, out, err, _ = self.rt("login", "--url", self.origin, typed=typed)
            self.assertEqual(result, code, typed)
            self.assertIn(shown, err)
            self.assertIn("Nothing was saved", err)
            self.assertFalse((self.home / ".config" / "rt").exists())
            self.assertNotIn(typed, out + err)

    def test_logout_deletes_only_rts_own_file(self):
        self.assertEqual(self.rt("login", "--url", self.origin)[0], 0)
        result, out, _, _ = self.rt("logout")
        self.assertEqual(result, 0)
        self.assertIn("Signed out of term.test", out)
        self.assertFalse((self.home / ".config" / "rt" / "term.test").exists())
        self.assertFalse((self.home / ".config" / "rt" / "url").exists())
        # Nothing left, and no network call either way.
        self.calls.clear()
        self.assertEqual(self.rt("logout", "--url", self.origin)[0], 1)
        self.assertEqual(self.calls, [])
        # A file you named is never deleted.
        owner = self.home / "owner-credential"
        owner.write_text(self.credential + "\n")
        self.assertEqual(self.rt("logout", "--url", self.origin, "--credential-file", str(owner))[0], 1)
        self.assertTrue(owner.exists())


class DeviceCLITests(unittest.TestCase):
    """rt login's device flow, rt device approve and revoke, rt devices, and rt logout of a device."""

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        environment = patch.dict(os.environ, {"HOME": home.name})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("RT_URL", "RT_CREDENTIAL_FILE", "RT_MACHINE"):
            os.environ.pop(name, None)
        self.origin, self.calls = "https://term.test", []
        self.credential = rt.DEVICE_PREFIX + "d" * 43
        self.answers = ["authorization_pending", "slow_down", None]  # device-token's answers, in turn
        self.started = {"device_code": "device-secret", "user_code": "BCDF-GHJK", "expires_in": 600, "interval": 5}

    def refused(self, path, status, body):
        return urllib.error.HTTPError(self.origin + path, status, "Refused", {}, io.BytesIO(json.dumps(body).encode()))

    def server(self, base, path, credential, data=None, ca=None):
        self.calls.append((path, credential, data))
        if path == "/api/sign-in":
            return b'{"methods": ["device", "owner-credential"]}'
        if path == "/api/device-code":
            return json.dumps(self.started).encode()
        if path == "/api/device-token":
            answer = self.answers.pop(0)
            if answer:
                raise self.refused(path, 400, {"error": answer, "error_description": "The code expired."})
            return json.dumps({"credential": self.credential, "device": "d_" + "1" * 24, "name": data and "laptop"}).encode()
        if path == "/api/devices":
            return json.dumps({"devices": [{"id": "d_" + "1" * 24, "name": "laptop", "created": 1, "last_used": 2,
                                            "current": True},
                                           {"id": "d_" + "2" * 24, "name": "phone", "created": 1, "current": False}]}).encode()
        if path == "/api/device-lookup":
            return b'{"name": "phone", "requested": 1700000000, "expires": 1700000600}'
        if path in ("/api/device-approve", "/api/device-revoke"):
            return b'{"ok": true}'
        if path == "/api/state":
            return b'{"machines": [], "grants": []}'
        raise AssertionError(path)

    def rt(self, *argv, tty=True, typed="", answer="y", request=None):
        sleep = Mock()
        with patch.object(sys, "argv", ["rt", *argv]), patch.object(rt, "request", request or self.server), \
                patch.object(rt.sys.stdin, "isatty", return_value=tty), patch.object(rt.time, "sleep", sleep), \
                patch.object(rt.getpass, "getpass", return_value=typed), patch("builtins.input", return_value=answer), \
                patch.object(rt.socket, "gethostname", return_value="laptop"), \
                contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
            result = rt.main()
        return result, stdout.getvalue(), stderr.getvalue(), [call.args[0] for call in sleep.call_args_list]

    def saved(self):
        path = self.home / ".config" / "rt" / "term.test" / "credential"
        return (path.read_text().strip(), path.stat().st_mode & 0o777) if path.exists() else None

    def test_login_shows_a_code_and_keeps_the_approved_credential(self):
        result, out, err, sleeps = self.rt("login", "--url", self.origin)
        self.assertEqual(result, 0, err)
        self.assertIn("approve code BCDF-GHJK within 10 minutes", out)
        self.assertIn("rt device approve BCDF-GHJK", out)
        self.assertIn("python3 -m rootkeel.admin device-approve BCDF-GHJK", out)
        self.assertIn("Signed in to term.test as laptop", out)
        self.assertNotIn(self.credential, out + err)
        self.assertEqual(self.saved(), (self.credential, 0o600))
        self.assertEqual((self.home / ".config" / "rt" / "url").read_text(), self.origin + "\n")
        self.assertEqual(self.calls[1], ("/api/device-code", "", {"name": "laptop"}))
        # It waits the server's interval between polls, and longer once asked to slow down.
        self.assertEqual(sleeps, [5, 5, 10])
        # Later commands use it.
        self.calls.clear()
        self.assertEqual(self.rt("grants")[0], 0)
        self.assertEqual(self.calls, [("/api/state", self.credential, None)])

    def test_login_names_the_computer_and_shows_the_servers_page(self):
        self.started["verification_uri"] = "https://term.test/approve"
        result, out, _, _ = self.rt("login", "--url", self.origin, "--name", "work laptop")
        self.assertEqual(result, 0)
        self.assertIn("or open https://term.test/approve and enter the code", out)
        self.assertEqual(self.calls[1][2], {"name": "work laptop"})

    def test_an_expired_login_saves_nothing(self):
        self.answers = ["expired_token"]
        result, _, err, _ = self.rt("login", "--url", self.origin)
        self.assertEqual(result, 1)
        self.assertIn("rt login ended: The code expired. Nothing was saved.", err)
        self.assertIsNone(self.saved())

    def test_the_owner_credential_still_signs_in(self):
        # Asked for, or piped in, or the only way a server (or an older one) offers.
        typed = "c" * 64
        result, _, _, _ = self.rt("login", "--url", self.origin, "--owner-credential", typed=typed)
        self.assertEqual((result, self.saved()), (0, (typed, 0o600)))
        self.assertEqual([path for path, _, _ in self.calls], ["/api/state"])

        def older(base, path, credential, data=None, ca=None):
            if path == "/api/sign-in":
                raise self.refused(path, 401, "Owner credential required")
            return self.server(base, path, credential, data, ca)
        self.calls.clear()
        self.assertEqual(self.rt("login", "--url", self.origin, typed=typed, request=older)[0], 0)
        self.assertEqual([path for path, _, _ in self.calls], ["/api/state"])

    def test_device_approve_shows_the_request_and_asks_first(self):
        result, out, _, _ = self.rt("device", "approve", "BCDF-GHJK", "--url", self.origin, "--credential-file", "/dev/null")
        self.assertEqual(result, 0)
        self.assertIn("Sign-in of phone, asked", out)
        self.assertIn("Approved", out)
        self.assertEqual([path for path, _, _ in self.calls], ["/api/device-lookup", "/api/device-approve"])
        self.assertEqual(self.calls[1][2], {"code": "BCDF-GHJK"})
        self.calls.clear()
        result, out, _, _ = self.rt("device", "approve", "BCDF-GHJK", "--url", self.origin, "--credential-file", "/dev/null",
                                    answer="n")
        self.assertEqual((result, [path for path, _, _ in self.calls]), (1, ["/api/device-lookup"]))
        # Without a terminal to ask on, only --yes approves.
        with self.assertRaises(SystemExit):
            self.rt("device", "approve", "BCDF-GHJK", "--url", self.origin, "--credential-file", "/dev/null", tty=False)
        self.calls.clear()
        self.assertEqual(self.rt("device", "approve", "BCDF-GHJK", "--yes", "--url", self.origin, "--credential-file",
                                 "/dev/null", tty=False)[0], 0)
        self.assertEqual(self.calls[-1][0], "/api/device-approve")

    def test_device_revoke_and_list(self):
        args = ("--url", self.origin, "--credential-file", "/dev/null")
        self.assertIn("Signed out device d_2", self.rt("device", "revoke", "d_" + "2" * 24, *args)[1])
        self.assertEqual(self.calls[-1], ("/api/device-revoke", "", {"id": "d_" + "2" * 24}))
        out = self.rt("devices", *args)[1]
        self.assertRegex(out, r"d_1{24} \*\s+laptop")
        self.assertIn("* this computer", out)
        for argv in (("device", "approve"), ("device", "deny", "BCDF-GHJK"), ("device", "list", "x"),
                     ("grants", "one", "two")):
            with self.assertRaises(SystemExit):
                self.rt(*argv, *args)

    def test_logout_revokes_this_computers_device(self):
        self.assertEqual(self.rt("login", "--url", self.origin)[0], 0)
        self.calls.clear()
        result, out, _, _ = self.rt("logout")
        self.assertEqual(result, 0)
        self.assertIn("device credential is revoked and deleted, and the session grants and links it issued (such as "
                      "rt grant --qr links) have ended", out)
        self.assertEqual(self.calls, [("/api/devices", self.credential, None),
                                      ("/api/device-revoke", self.credential, {"id": "d_" + "1" * 24})])
        self.assertIsNone(self.saved())
        # Offline, it is still deleted here, with how to revoke it elsewhere.
        self.answers = [None]
        self.assertEqual(self.rt("login", "--url", self.origin)[0], 0)
        offline = Mock(side_effect=urllib.error.URLError("unreachable"))
        result, _, err, _ = self.rt("logout", request=offline)
        self.assertEqual(result, 0)
        self.assertIn("could not revoke it", err)
        self.assertIsNone(self.saved())

    def test_the_device_prefix_is_the_brokers(self):
        from rootkeel import devices
        self.assertEqual(rt.DEVICE_PREFIX, devices.PREFIX)


class ExternalCommandTests(unittest.TestCase):
    """rt NAME runs rt-NAME from PATH for a NAME rt does not know, the way git does."""

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        environment = patch.dict(os.environ, {"HOME": home.name})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("RT_URL", None)

    def test_an_unknown_command_runs_rt_name(self):
        with patch.object(sys, "argv", ["rt", "hello", "world", "--loud"]), \
                patch.object(rt.shutil, "which", return_value="/opt/bin/rt-hello") as which, \
                patch.object(rt.os, "execve", side_effect=SystemExit(0)) as execve, self.assertRaises(SystemExit):
            rt.main()
        which.assert_called_once_with("rt-hello")
        execve.assert_called_once_with("/opt/bin/rt-hello", ["/opt/bin/rt-hello", "world", "--loud"], dict(os.environ))

    def run_rt_name(self, environment, frozen):
        """Runs rt hello as rt from source or, frozen, as the standalone rt unpacked in /tmp/_MEIabc; the environment
        rt-hello gets."""
        for name in rt.BUNDLE_LIBRARY_PATHS:  # setUp restores the environment
            os.environ.pop(name, None)
            os.environ.pop(name + "_ORIG", None)
        os.environ.update(environment)
        bundle = patch.multiple(rt.sys, create=True, frozen=True, _MEIPASS="/tmp/_MEIabc") if frozen \
            else contextlib.nullcontext()
        with bundle, patch.object(sys, "argv", ["rt", "hello"]), \
                patch.object(rt.shutil, "which", return_value="/opt/bin/rt-hello"), \
                patch.object(rt.os, "execve", side_effect=SystemExit(0)) as execve, self.assertRaises(SystemExit):
            rt.main()
        return execve.call_args.args[2]

    def test_standalone_rt_gives_rt_name_the_callers_library_path(self):
        env = self.run_rt_name({"LD_LIBRARY_PATH": "/tmp/_MEIabc:/opt/lib", "LD_LIBRARY_PATH_ORIG": "/opt/lib",
                                "DYLD_LIBRARY_PATH": "/tmp/_MEIabc:/opt/dylib", "DYLD_LIBRARY_PATH_ORIG": "/opt/dylib",
                                "RT_TEST": "kept"}, frozen=True)
        self.assertEqual(env["LD_LIBRARY_PATH"], "/opt/lib")
        self.assertEqual(env["DYLD_LIBRARY_PATH"], "/opt/dylib")
        self.assertNotIn("LD_LIBRARY_PATH_ORIG", env)
        self.assertNotIn("DYLD_LIBRARY_PATH_ORIG", env)
        self.assertEqual(env["RT_TEST"], "kept")

    def test_standalone_rt_drops_a_library_path_the_caller_did_not_have(self):
        env = self.run_rt_name({"LD_LIBRARY_PATH": "/tmp/_MEIabc"}, frozen=True)
        self.assertNotIn("LD_LIBRARY_PATH", env)

    def test_standalone_rt_keeps_a_library_path_it_did_not_set(self):
        env = self.run_rt_name({"DYLD_LIBRARY_PATH": "/opt/dylib"}, frozen=True)
        self.assertEqual(env["DYLD_LIBRARY_PATH"], "/opt/dylib")

    def test_rt_from_source_passes_its_environment_unchanged(self):
        env = self.run_rt_name({"LD_LIBRARY_PATH": "/opt/lib", "LD_LIBRARY_PATH_ORIG": "/elsewhere"}, frozen=False)
        self.assertEqual(env, dict(os.environ))

    def test_known_names_options_and_missing_commands_stay_rts(self):
        for argv in (["rt", "grants"], ["rt", "--url"], ["rt", "Hello"], ["rt", "nosuch"]):
            with patch.object(sys, "argv", argv), patch.object(rt.shutil, "which", return_value=None) as which, \
                    patch.object(rt.os, "execve") as execve, contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as stopped:
                rt.main()
            self.assertEqual(stopped.exception.code, 2, argv)
            execve.assert_not_called()
            if argv[1] != "nosuch":
                which.assert_not_called()


class QRTests(unittest.TestCase):
    """rt's own QR encoder, against matrices made with the qrcodegen reference implementation (byte mode, error
    correction level M, not raised to a higher level when it would fit): every version size from the smallest to 40,
    the version information from 7 on, 16-bit lengths from 10 on, and several blocks of two lengths."""

    def test_matrices_match_the_reference(self):
        fixtures = json.loads((Path(__file__).parent / "qr_fixtures.json").read_text())
        self.assertEqual(len(fixtures), 12)
        for fixture in fixtures:
            size = len(fixture["rows"])
            expected = [[bit == "1" for bit in format(int(row, 16), f"0{size}b")] for row in fixture["rows"]]
            self.assertEqual(size, fixture["version"] * 4 + 17)
            self.assertEqual(rt.qr_matrix(fixture["text"].encode()), expected, (fixture["version"], fixture["mask"]))

    def test_versions_hold_their_capacity_at_level_m(self):
        # Bytes each version holds at level M (ISO/IEC 18004 table 7): one more takes the next version.
        for version, capacity in ((1, 14), (2, 26), (6, 106), (7, 122), (9, 180), (10, 213), (40, 2331)):
            self.assertEqual(len(rt.qr_matrix(b"a" * capacity)), version * 4 + 17)
            if version < 40:
                self.assertEqual(len(rt.qr_matrix(b"a" * (capacity + 1))), version * 4 + 21)
        with self.assertRaises(ValueError):
            rt.qr_matrix(b"a" * 2332)

    def test_alignment_pattern_positions(self):
        # ISO/IEC 18004 annex E.
        for version, centres in ((1, []), (2, [6, 18]), (7, [6, 22, 38]), (14, [6, 26, 46, 66]),
                                 (32, [6, 34, 60, 86, 112, 138]), (36, [6, 24, 50, 76, 102, 128, 154]),
                                 (40, [6, 30, 58, 86, 114, 142, 170])):
            self.assertEqual(rt.qr_alignment(version), centres, version)
