# SPDX-License-Identifier: AGPL-3.0-only
"""Device sign-in (rootkeel.devices): rt login's device flow on the broker, device credentials, and the admin CLI's
device commands and extra commands."""
import asyncio
import contextlib
import io
import os
import re
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import patch

from rootkeel import admin, broker, devices
from rootkeel.broker import Broker
from test_broker import BrokerFixture


class DeviceSignInTests(BrokerFixture):
    @contextlib.contextmanager
    def clock(self):
        """Wall-clock time the broker, its store and the device flow see; advance it with now[0] += seconds."""
        now = [time.time()]
        fake = SimpleNamespace(time=lambda: now[0], monotonic=time.monotonic)
        with patch("rootkeel.store.time", fake), patch("rootkeel.broker.time", fake), patch("rootkeel.devices.time", fake):
            yield now

    async def start(self, name="laptop"):
        response = await self.client.post("/api/device-code", headers=self.host, json={"name": name})
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    async def poll(self, started):
        response = await self.client.post("/api/device-token", headers=self.host, json={"device_code": started["device_code"]})
        return response.status, await response.json()

    async def owner_call(self, action, data, credential=None):
        headers = self.host | ({"Authorization": "Bearer " + credential} if credential else self.owner)
        response = await self.client.post("/api/" + action, headers=headers, json=data)
        return response.status, await response.text()

    async def signed_in(self, name="laptop"):
        with self.clock() as now:
            started = await self.start(name)
            self.assertEqual((await self.owner_call("device-approve", {"code": started["user_code"]}))[0], 200)
            now[0] += devices.INTERVAL
            status, result = await self.poll(started)
        self.assertEqual(status, 200, result)
        return result

    async def test_rt_login_learns_how_to_sign_in(self):
        response = await self.client.get("/api/sign-in", headers=self.host)
        self.assertEqual(await response.json(), {"methods": ["device", "owner-credential"]})
        self.assertEqual((await self.client.post("/api/sign-in", headers=self.host)).status, 405)

    async def test_an_approved_computer_receives_its_own_credential_once(self):
        with self.clock() as now:
            started = await self.start()
            self.assertRegex(started["user_code"], r"\A[BCDFGHJKLMNPQRSTVWXZ]{4}-[BCDFGHJKLMNPQRSTVWXZ]{4}\Z")
            self.assertEqual((started["expires_in"], started["interval"]), (600, 5))
            self.assertNotIn("verification_uri", started)
            self.assertEqual(await self.poll(started), (400, {"error": "authorization_pending",
                                                              "error_description": "Waiting for approval."}))
            self.assertEqual((await self.poll(started))[1]["error"], "slow_down")
            # The owner sees what asks before approving it; any spelling of the code works.
            status, text = await self.owner_call("device-lookup", {"code": started["user_code"].lower().replace("-", " ")})
            self.assertEqual(status, 200)
            self.assertIn('"name": "laptop"', text)
            self.assertEqual((await self.owner_call("device-approve", {"code": started["user_code"]}))[0], 200)
            now[0] += devices.INTERVAL
            status, result = await self.poll(started)
            self.assertEqual(status, 200, result)
            self.assertEqual((result["name"], result["credential"][:4]), ("laptop", devices.PREFIX))
            # Only the first poll after approval receives it.
            now[0] += devices.INTERVAL
            self.assertEqual((await self.poll(started))[1]["error"], "invalid_grant")
        credential = result["credential"]
        # It works wherever the owner credential does, and the store keeps only hashes of it and of the codes.
        device = {"Authorization": "Bearer " + credential}
        self.assertEqual((await self.client.get("/api/state", headers=self.host | device)).status, 200)
        listed = await (await self.client.get("/api/devices", headers=self.host | device)).json()
        self.assertEqual([(d["id"], d["name"], d["current"]) for d in listed["devices"]], [(result["device"], "laptop", True)])
        listed = await (await self.client.get("/api/devices", headers=self.host | self.owner)).json()
        self.assertFalse(listed["devices"][0]["current"])
        with contextlib.closing(sqlite3.connect(self.env["RT_DB"])) as raw:
            dump = "\n".join(raw.iterdump())
        for secret in (credential, started["device_code"], started["user_code"], started["user_code"].replace("-", "")):
            self.assertNotIn(secret, dump)
        events = [row["event"] for row in self.broker.store.all("SELECT event FROM audit ORDER BY seq")]
        self.assertIn("device-approved", events)
        self.assertIn("device-login", events)

    async def test_revoking_a_device_refuses_it_and_ends_the_grants_it_issued(self):
        result = await self.signed_in()
        device = {"Authorization": "Bearer " + result["credential"]}
        response = await self.client.post("/api/grants", headers=self.host | device, json={"session": "main"})
        self.assertEqual(response.status, 200)
        grant = await response.json()
        own = await self.grant()  # the owner credential's
        self.assertEqual(self.broker.store.grant(grant["id"])["device"], result["device"])
        sockets = await self.sockets(grant)
        # Another device of the owner, or the owner, signs it out.
        status, _ = await self.owner_call("device-revoke", {"id": result["device"]})
        self.assertEqual(status, 200)
        await self.closed(sockets)
        self.assertEqual(self.broker.store.grant(grant["id"])["revoked"], "device-revoked")
        self.assertIsNone(self.broker.store.grant(own["id"])["revoked"])
        response = await self.client.get("/api/state", headers=self.host | device)
        self.assertEqual((response.status, await response.text()),
                         (401, "This computer was signed out (its device was revoked); run rt login again"))
        self.assertEqual((await self.owner_call("device-revoke", {"id": result["device"]}))[0], 404)
        # A credential that merely looks like one is refused like any wrong credential.
        forged = {"Authorization": "Bearer " + devices.PREFIX + "x" * 43}
        self.assertEqual((await self.client.get("/api/state", headers=self.host | forged)).status, 401)

    async def test_a_device_revoked_while_its_grant_is_issued_ends_that_grant(self):
        result = await self.signed_in()
        device = {"Authorization": "Bearer " + result["credential"]}
        agent = self.broker.agent

        async def revoked_meanwhile(machine, path, *args, **kwargs):
            if path == "/_agent/token":
                # The operator signs the device out (another process) while the broker waits on the agent.
                self.assertEqual(devices.revoke(self.broker.store, result["device"], actor="operator"), [])
            return await agent(machine, path, *args, **kwargs)
        with patch.object(self.broker, "agent", revoked_meanwhile):
            response = await self.client.post("/api/grants", headers=self.host | device, json={"session": "main"})
        self.assertEqual(response.status, 200)
        grant = await response.json()
        self.assertEqual(self.broker.ended(self.broker.store.grant(grant["id"])), "device-revoked")
        for _ in range(30):
            if self.broker.store.grant(grant["id"])["revoked"]:
                break
            await asyncio.sleep(0.1)
        self.assertEqual(self.broker.store.grant(grant["id"])["revoked"], "device-revoked")
        response = await self.client.post(self.terminal("/command/login", grant), headers=self.host,
                                          json={"auth_token": grant["token"]})
        self.assertEqual(response.status, 401)

    async def test_codes_expire(self):
        with self.clock() as now:
            late = await self.start()
            now[0] += devices.REQUEST_SECONDS
            self.assertEqual(await self.owner_call("device-approve", {"code": late["user_code"]}),
                             (410, devices.REFUSALS["expired"][1]))
            self.assertEqual((await self.poll(late))[1]["error"], "expired_token")
            self.assertEqual((await self.owner_call("device-deny", {"code": late["user_code"]}))[0], 404)
            # Approved just before it expired, a poll just after still receives its credential.
            close = await self.start()
            now[0] += devices.REQUEST_SECONDS - 1
            self.assertEqual((await self.owner_call("device-approve", {"code": close["user_code"]}))[0], 200)
            now[0] += devices.GRACE - 1
            self.assertEqual((await self.poll(close))[0], 200)

    async def test_unknown_codes_and_floods_are_refused(self):
        self.assertEqual((await self.owner_call("device-approve", {"code": "nonsense"}))[0], 404)
        for _ in range(broker.DEVICE_LOOKUP_FAILURES - 1):
            self.assertEqual((await self.owner_call("device-lookup", {"code": "BCDF-GHJK"}))[0], 404)
        self.assertEqual((await self.owner_call("device-lookup", {"code": "BCDF-GHJK"}))[0], 429)
        status, result = await self.poll({"device_code": "unknown"})
        self.assertEqual((status, result["error"]), (400, "invalid_grant"))
        for name in ("", " ", "x" * 65, "bad\x07name", 7):
            response = await self.client.post("/api/device-code", headers=self.host, json={"name": name})
            self.assertEqual(response.status, 400, name)
        # One client cannot keep many sign-ins waiting.
        for _ in range(devices.CLIENT_PENDING):
            await self.start()
        response = await self.client.post("/api/device-code", headers=self.host, json={})
        self.assertEqual(response.status, 429)
        # The device flow counts against the authentication rate limit.
        self.broker.attempts.clear()
        with patch.object(broker, "AUTH_ATTEMPTS", 2):
            statuses = [(await self.client.post("/api/device-token", headers=self.host, json={})).status for _ in range(3)]
        self.assertEqual(statuses, [400, 400, 429])

    async def test_only_the_owner_who_looked_a_code_up_can_approve_it(self):
        started = await self.start()
        devices.claim(self.broker.store, "owner", started["user_code"])
        with self.assertRaises(devices.Refused) as refused:
            devices.approve(self.broker.store, "another", started["user_code"])
        self.assertEqual(refused.exception.status, 403)

    def operator(self, *argv, commands=None):
        """The admin CLI: (status, output, errors)."""
        env = {"RT_DB": self.temp.name + "/data/db", "RT_DB_KEY_FILE": str(self.key_path)}
        with patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            status = admin.main(list(argv), commands=commands)
        return status, out.getvalue(), err.getvalue()

    async def test_the_operator_approves_lists_and_revokes_devices(self):
        with self.clock() as now:
            started = await self.start("desk")
            status, out, _ = self.operator("device-approve", started["user_code"])
            self.assertEqual(status, 0)
            self.assertIn("Approved the sign-in of desk", out)
            self.assertEqual(self.operator("device-approve", started["user_code"])[0], 1)
            now[0] += devices.INTERVAL
            status, result = await self.poll(started)
        self.assertEqual(status, 200, result)
        self.assertRegex(self.operator("devices")[1], re.escape(result["device"]) + r"\s+desk\s")
        other = await self.signed_in("phone")
        response = await self.client.post("/api/grants", headers=self.host | {"Authorization": "Bearer " + result["credential"]},
                                          json={"session": "main"})
        grant = await response.json()
        status, out, _ = self.operator("device-revoke", "--device", result["device"])
        self.assertEqual(status, 0)
        self.assertIn("Ended 1 session grant(s)", out)
        self.assertEqual(self.broker.store.grant(grant["id"])["revoked"], "device-revoked")
        self.assertEqual(self.operator("device-revoke", "--device", "d_unknown")[0], 1)
        self.assertIn("Signed out 1 device(s): " + other["device"], self.operator("device-revoke", "--all")[1])
        self.assertNotIn("phone", self.operator("devices")[1])

    async def test_the_admin_cli_takes_more_commands(self):
        seen = []

        def configure(parser):
            parser.add_argument("--loud", action="store_true")

        def hello(store, args):
            seen.append((store.one("SELECT COUNT(*) AS n FROM machines")["n"], args.loud))
            print("hello")
            return 3

        commands = {"hello": admin.Command("say hello", hello, configure),
                    "machines": admin.Command("not this", lambda store, args: 9)}
        self.assertEqual(self.operator("hello", "--loud", commands=commands), (3, "hello\n", ""))
        self.assertEqual(seen, [(1, True)])
        # The built-in commands keep their names.
        status, out, _ = self.operator("machines", commands=commands)
        self.assertEqual(status, 0)
        self.assertIn("m_test", out)


class OwnerCredentialOnlyTests(BrokerFixture):
    class OwnerCredentialOnly(Broker):
        def sign_in_methods(self):
            return ["owner-credential"]

    BROKER = OwnerCredentialOnly

    async def test_a_broker_without_device_sign_in_refuses_the_flow(self):
        response = await self.client.get("/api/sign-in", headers=self.host)
        self.assertEqual(await response.json(), {"methods": ["owner-credential"]})
        for action in ("device-code", "device-token"):
            response = await self.client.post("/api/" + action, headers=self.host, json={})
            self.assertEqual(response.status, 404, action)
