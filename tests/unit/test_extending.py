# SPDX-License-Identifier: AGPL-3.0-only
"""The broker's extension points (docs/extending.md): a subclass that overrides each one sees it called where the docs
say, so a later change cannot drop one unnoticed. The agent's are covered in test_agent."""
import asyncio
import contextlib
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from rootkeel import broker
from rootkeel.broker import Broker
from rootkeel.store import Extension
from test_broker import BrokerFixture

NOTES = Extension("example", ["CREATE TABLE example_notes (id TEXT PRIMARY KEY, note TEXT NOT NULL)",
                              "ALTER TABLE example_notes ADD COLUMN at REAL"], [("example_notes", "note", "id")])
# Every extension point a broker subclass may override.
SEAMS = ("authenticate", "admit", "machine_slots", "owner_host", "host_owner", "grant_issued", "grant_ended",
         "machine_revoked", "relay_login", "api_actions", "grant_routes", "page_parts", "static_assets", "listeners",
         "tasks", "store_extensions", "sign_in_methods", "device_verification_uri")


class Hooked(Broker):
    """A broker that overrides every extension point but owner_host and host_owner (see Desks), recording each call."""
    def __init__(self):
        self.calls, self.refused, self.slots, self.ends = [], set(), broker.MAX_MACHINES, {}
        super().__init__()

    async def authenticate(self, request):
        if request.headers.get("Authorization") == "Bearer another-credential":
            owner = self.owner_id
        else:
            owner = await super().authenticate(request)
        self.calls.append(("authenticate", owner))
        return owner

    async def admit(self, owner, action, request):
        self.calls.append(("admit", owner, action))
        if action in self.refused:
            raise web.HTTPForbidden(text="Not admitted now")

    def machine_slots(self, owner):
        return self.slots

    async def grant_issued(self, grant, request):
        self.calls.append(("grant_issued", grant["id"], grant["session"]))

    def grant_ended(self, grant):
        return self.ends.get(grant["id"])

    async def machine_revoked(self, mid):
        self.calls.append(("machine_revoked", mid))

    async def relay_login(self, machine, run_id, meta):
        self.calls.append(("relay_login", machine["id"], run_id, meta.get("protocol")))

    def api_actions(self):
        return {"whoami": (self.whoami, True), "hello": (self.whoami, False), "state": (self.whoami, False)}

    async def whoami(self, request, owner):
        return web.json_response({"owner": owner})

    def grant_routes(self):
        return {"/_extra": self.extra}

    async def extra(self, request, grant):
        return web.json_response({"grant": grant["id"], "ended": self.ended(grant)})

    def page_parts(self):
        return {"name": "Example & Co", "brand": "<span>Example</span>", "links": '<a href="https://example.org/help">Help</a>'}

    def static_assets(self):
        return super().static_assets() | {"/_extra.txt": (Path(__file__), "text/plain")}

    def listeners(self):
        return [(8090, web.Application())]

    def tasks(self):
        return super().tasks() + [self.heartbeat()]

    async def heartbeat(self):
        self.calls.append(("task",))
        await asyncio.Event().wait()

    def store_extensions(self):
        return [NOTES]

    def sign_in_methods(self):
        return super().sign_in_methods() + ["example"]

    def device_verification_uri(self):
        return "https://example.org/approve"


class Desks(Broker):
    """Two owners, each with a credential and a terminal hostname of their own."""
    CREDENTIALS = {"Bearer " + "b" * 40: "bob"}

    async def authenticate(self, request):
        return self.CREDENTIALS.get(request.headers.get("Authorization")) or await super().authenticate(request)

    def owner_host(self, owner):
        return owner + ".desk.test"

    def host_owner(self, value):
        name = value.lower().removesuffix(":443")
        if name in ("owner.desk.test", "bob.desk.test"):
            return name.removesuffix(".desk.test")
        return super().host_owner(value)


class SeamTests(BrokerFixture):
    BROKER = Hooked

    def test_every_extension_point_is_overridden_here(self):
        for name in SEAMS:
            self.assertIsNot(getattr(Desks if name in ("owner_host", "host_owner") else Hooked, name),
                             getattr(Broker, name), name)

    async def test_authenticate_and_admit_see_every_api_action(self):
        response = await self.client.get("/api/state", headers=self.host | {"Authorization": "Bearer another-credential"})
        self.assertEqual(response.status, 200)
        self.assertIn(("authenticate", "owner"), self.broker.calls)
        self.assertIn(("admit", "owner", "state"), self.broker.calls)
        self.assertEqual((await self.client.get("/api/state", headers=self.host)).status, 401)
        # A refusal comes before anything starts.
        self.broker.refused = {"grants"}
        calls = len(self.agent_requests)
        response = await self.client.post("/api/grants", headers=self.host | self.owner, json={"session": "main"})
        self.assertEqual((response.status, await response.text()), (403, "Not admitted now"))
        self.assertEqual(self.agent_requests[calls:], [])

    async def test_machine_slots_limit_enrollment_also_when_its_code_is_used(self):
        self.broker.slots = 1  # m_test is enrolled
        response = await self.client.post("/api/enrollment", headers=self.host | self.owner, json={})
        self.assertEqual((response.status, await response.text()),
                         (409, "Machine limit reached: 1 enrolled machines. Revoke one first"))
        self.broker.slots = 2
        code = (await (await self.client.post("/api/enrollment", headers=self.host | self.owner, json={})).json())["code"]
        self.broker.slots = 1
        self.assertEqual((await self.client.post("/api/enroll", headers=self.host, json={"code": code})).status, 409)
        # The refused code was not spent.
        self.broker.slots = 2
        self.assertEqual((await self.client.post("/api/enroll", headers=self.host, json={"code": code})).status, 200)

    async def test_grant_issued_and_grant_ended(self):
        grant = await self.grant()
        self.assertIn(("grant_issued", grant["id"], "main"), self.broker.calls)
        sockets = await self.sockets(grant)
        self.broker.ends[grant["id"]] = "ended-elsewhere"
        await self.closed(sockets)
        state = await (await self.client.get("/api/state", headers=self.host | self.owner)).json()
        self.assertEqual(state["grants"][0]["revoked"], "ended-elsewhere")
        response = await self.client.post(self.terminal("/command/login", grant), headers=self.host,
                                          json={"auth_token": grant["token"]})
        self.assertEqual(response.status, 401)

    async def test_relay_login_and_machine_revoked_events(self):
        response = await self.private.post("/_frp", json={"op": "Login", "content": {"metas": {
            "machine": "m_test", "credential": "m" * 40, "protocol": "1"}}})
        run_id = (await response.json())["content"]["run_id"]
        self.assertIn(("relay_login", "m_test", run_id, "1"), self.broker.calls)
        events = len(self.broker.calls)
        response = await self.private.post("/_frp", json={"op": "Login", "content": {"metas": {
            "machine": "m_test", "credential": "wrong"}}})
        self.assertTrue((await response.json())["reject"])
        self.assertEqual(self.broker.calls[events:], [])
        response = await self.client.post("/api/machine-revoke", headers=self.host | self.owner, json={"machine": "m_test"})
        self.assertEqual(response.status, 200)
        self.assertIn(("machine_revoked", "m_test"), self.broker.calls)

    async def test_api_actions(self):
        self.assertEqual((await self.client.get("/api/whoami", headers=self.host)).status, 401)
        response = await self.client.get("/api/whoami", headers=self.host | self.owner)
        self.assertEqual(await response.json(), {"owner": "owner"})
        self.assertIn(("admit", "owner", "whoami"), self.broker.calls)
        response = await self.client.post("/api/hello", headers=self.host)
        self.assertEqual(await response.json(), {"owner": None})
        # A built-in action keeps its name and needs its credential.
        self.assertEqual((await self.client.get("/api/state", headers=self.host)).status, 401)
        # Actions without a credential count against the authentication rate limit.
        self.broker.attempts.clear()
        with patch.object(broker, "AUTH_ATTEMPTS", 2):
            statuses = [(await self.client.post("/api/hello", headers=self.host)).status for _ in range(3)]
        self.assertEqual(statuses, [200, 200, 429])

    async def test_grant_routes(self):
        grant = await self.grant()
        response = await self.client.get(self.terminal("/_extra", grant), headers=self.host)
        self.assertEqual(await response.json(), {"grant": grant["id"], "ended": None})
        await self.client.post("/api/revoke", headers=self.host | self.owner, json={"id": grant["id"]})
        response = await self.client.get(self.terminal("/_extra", grant), headers=self.host)
        self.assertEqual(await response.json(), {"grant": grant["id"], "ended": "revoked"})
        # Only for a grant that exists.
        response = await self.client.get("/g/g_" + "f" * 24 + "/_extra", headers=self.host)
        self.assertEqual(response.status, 401)

    async def test_page_parts_and_static_assets(self):
        page = await (await self.client.get("/", headers=self.host)).text()
        self.assertIn("<title>Example &amp; Co sign-in</title>", page)
        self.assertIn('<span class="brand"><span>Example</span></span><a href="https://example.org/help">Help</a>', page)
        self.assertIn('alt="Example &amp; Co"', page)
        response = await self.client.get("/_extra.txt", headers=self.host)
        self.assertTrue(response.headers["Content-Type"].startswith("text/plain"))
        self.assertIn("class Hooked(Broker)", await response.text())
        self.assertEqual((await self.client.get("/_rt.css", headers=self.host)).status, 200)

    async def test_tasks_run_as_long_as_the_broker(self):
        for _ in range(100):
            if ("task",) in self.broker.calls:
                break
            await asyncio.sleep(0.01)
        self.assertIn(("task",), self.broker.calls)
        running = list(self.broker.running)
        self.assertEqual(len(running), 3)
        await self.client.close()
        self.assertTrue(all(task.done() for task in running))

    async def test_store_extensions_reach_the_store(self):
        store = self.broker.store
        self.assertEqual(store.one("SELECT version FROM extension_versions WHERE name='example'")["version"], 2)
        self.assertEqual(store.columns("example_notes"), {"id", "note", "at"})

    async def test_sign_in_methods_and_device_verification_uri(self):
        response = await self.client.get("/api/sign-in", headers=self.host)
        self.assertEqual(await response.json(), {"methods": ["device", "owner-credential", "example"]})
        response = await self.client.post("/api/device-code", headers=self.host, json={"name": "laptop"})
        self.assertEqual((await response.json())["verification_uri"], "https://example.org/approve")

    async def test_main_runs_a_subclass_with_its_listeners(self):
        site = MagicMock(return_value=SimpleNamespace(start=AsyncMock()))
        with patch.dict(os.environ, self.env), patch.object(broker.web, "TCPSite", site):
            task = asyncio.create_task(broker.main(Hooked))
            for _ in range(200):
                if site.call_count == 3:
                    break
                await asyncio.sleep(0.01)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self.assertEqual([call.args[1:] for call in site.call_args_list],
                         [("0.0.0.0", 8080), ("0.0.0.0", 8081), ("0.0.0.0", 8090)])


class OwnerHostTests(BrokerFixture):
    BROKER = Desks

    async def test_each_owner_has_a_terminal_host(self):
        self.add_machine("m_bob", "b" * 40, owner="bob")
        bob = {"Authorization": "Bearer " + "b" * 40}
        response = await self.client.post("/api/grants", headers=self.host | bob, json={"session": "main"})
        grant = await response.json()
        self.assertEqual((grant["machine"], grant["url"]), ("m_bob", "https://bob.desk.test/g/" + grant["id"] + "/main"))
        # It reports the domain of the owners' hosts, so rt accepts the URL.
        self.assertEqual(grant["terminal_domain"], "desk.test")
        page = "/g/" + grant["id"] + "/main"
        self.assertIn("Sign in to the terminal", await (await self.client.get(page, headers={"Host": "bob.desk.test"})).text())
        # The configured terminal host is no longer served.
        self.assertEqual((await self.client.get(page, headers={"Host": "owner.term.test"})).status, 403)
        # A grant signs in only on its owner's host, and a browser only from that origin.
        login = "/g/" + grant["id"] + "/command/login"
        for headers, status in (({"Host": "owner.desk.test"}, 401),
                                ({"Host": "bob.desk.test", "Origin": "https://owner.desk.test"}, 403),
                                ({"Host": "bob.desk.test", "Origin": "https://bob.desk.test"}, 200)):
            response = await self.client.post(login, headers=headers, json={"auth_token": grant["token"]})
            self.assertEqual(response.status, status, headers)
        # The owner's own grants keep to the owner's host.
        response = await self.client.post("/api/grants", headers=self.host | self.owner, json={"session": "main"})
        self.assertTrue((await response.json())["url"].startswith("https://owner.desk.test/g/"))
