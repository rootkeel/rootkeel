# Extending Rootkeel

Rootkeel can be extended in Python by subclassing its classes and running the subclass in place of
the built-in one. The classes, methods and arguments on this page are the supported extension
points. They are stable within a minor version: they change only in a new minor or major release,
and the release notes call out every such change.

## The agent

`rootkeel.agent.Agent` runs on each machine, behind the machine credential. A subclass may:

- **Add operations.** Override `routes()` to return the base class's operations plus your own,
  `{name: handler}`. Each is served as `POST /_agent/<name>` and announced to the broker as a
  capability at every relay login. A name is lowercase letters, digits and hyphens, at most 32,
  starting with a letter. The broker records at most 64 names besides the core ones (`token`,
  `revoke` and `sessions`); names beyond that are ignored.
- **Add listeners.** Override `listeners()` to return aiohttp `AppRunner`s that are already set up
  and listening, for example on a Unix socket for local tools. They start once the agent has
  started, and are cleaned up before the tunnel when it stops.
- **Add start and stop steps.** Extend `start(app)` and `stop(app)`, calling the base class's.

Run the subclass with `rootkeel.agent.main(agent_class)`:

```python
# myagent.py
import asyncio
import socket

from aiohttp import web
from rootkeel import agent


class MyAgent(agent.Agent):
    def routes(self):
        return super().routes() | {"hostname": self.hostname}

    async def hostname(self, request):
        return web.json_response({"hostname": socket.gethostname()})


if __name__ == "__main__":
    asyncio.run(agent.main(MyAgent))
```

Install the module next to the `rootkeel` package and run `python3 -m myagent` in place of
`python3 -m rootkeel.agent`. The agent answers 404 for any `/_agent/` path it does not serve; it
never passes one on to Zellij.

## The terminal helper

`rootkeel.terminal.main(extra_routes)` runs the helper with more routes beside its own, given as
aiohttp route definitions such as `web.post("/name", handler)`; `rootkeel.terminal.application`
takes the same argument. The helper's peer check covers them too: with `RT_TERMINAL_PEER_UID` set,
only the agent's uid may call them. The helper runs as the shared account, so its routes can do
only what that account can.

## The broker

`rootkeel.broker.Broker` serves the owner API, the sign-in pages and the terminals, and answers the
relay's login checks. Run a subclass with `rootkeel.broker.main(broker_class)`, as
`python3 -m mybroker` in place of `python3 -m rootkeel.broker`. Each method below keeps the
built-in behaviour by default: one owner, who signs in with the owner credential or from a
computer signed in with `rt login`. A subclass
overrides only what it needs. Handlers are aiohttp handlers; to refuse a request, raise an aiohttp
HTTP error such as `web.HTTPForbidden`.

Who acts, and on which host:

- `async authenticate(request)` returns the owner that an owner API request acts for, or refuses
  it. By default it accepts the owner credential and the device credentials `rt login` receives;
  for a device credential it also sets `request["device"]`, the device's record, so the grants
  that request issues end when the device is revoked. An override that accepts other credentials
  can call the base class's for these.
- `async admit(owner, action, request)` may refuse an action (`/api/<action>`) once its owner is
  known and before anything starts. By default it admits every action.
- `machine_slots(owner)` is how many enabled machines the owner may have, 64 by default. It is
  checked when an enrollment code is issued and again when the code is used.
- `owner_host(owner)` is the hostname that serves the owner's terminals: grant URLs and the browser
  origin check use it. By default it is the configured terminal hostname. `host_owner(host)` maps a
  request's `Host` header back: `None` for the public host, the owner for that owner's host, and a
  refusal for any other. With owners on hosts of their own, override both. `rt attach` and
  `rt grant --qr` accept such a host only when it is one DNS label below the public host or its
  parent (for example `alice.example.com` for `term.example.com`), on the public port and never
  the public host itself. A grant on a host other than the built-in one reports the domain below
  which it lies as `terminal_domain`, which rt checks; without it rt accepts only
  `owner.<public host>`. rt takes the parent only when the public host has three labels or more,
  and trusts the reported domain as configured without consulting the public suffix list: only
  report a parent domain the operator controls, never a shared one such as `duckdns.org`.

Events, each called once the broker has done its part:

- `async grant_issued(grant, request)`: a grant was stored, before it is returned to the owner.
- `grant_ended(grant)` returns why a grant no longer admits anyone, or `None` while it still does.
  A reason ends the grant as a revoke does: its sockets close within a second, and the reason is
  recorded as its `revoked` value. By default only a revoke, a revoked machine, a revoked device
  that issued it or an operator time limit ends a grant.
- `async machine_revoked(machine_id)`: the owner revoked a machine and its grants ended. The
  operator CLI, which runs in another process, does not call it.
- `async relay_login(machine, run_id, meta)`: a machine's agent logged in to the relay with a valid
  credential, announcing `meta`. The relay waits while it runs, so keep it short.

More routes and pages:

- `api_actions()` returns more owner API actions, `{name: (handler, needs_auth)}`, each served as
  `/api/<name>` for any method and called as `handler(request, owner)`. When `needs_auth` is false
  the handler is called with `owner=None` and without `authenticate` or `admit`, and its requests
  count against the authentication rate limit. The built-in actions keep their names.
- `grant_routes()` returns more routes under a grant's path, `{path: handler}`, served as
  `/g/<grant><path>` and called as `handler(request, grant)`. They run for a grant that exists and
  belongs to the host's owner, whether or not it has ended and before any sign-in check, so a
  handler decides who may use it. Start each path with `/_` so it cannot shadow a Zellij path.
- `page_parts()` returns the pieces of the broker's own pages: `name` (plain text, used in the
  title and the logo's alternative text) and `brand` and `links` (HTML, the header's brand and
  any links after it).
- `static_assets()` returns the files served on both hosts, `{path: (file, content type)}`. The
  pages use `/_rt.css`, `/_rt_logo.png` and the icon paths, so mapping one of them to another
  file restyles every page.

Sign-in:

- `sign_in_methods()` returns how `rt login` may sign in, as `GET /api/sign-in` reports it:
  `"device"` (a code approved from a signed-in computer) and `"owner-credential"`. Without
  `"device"`, the broker refuses the device flow.
- `device_verification_uri()` returns the address of a page where a signed-in person approves
  `rt login`'s code, which rt shows next to the code; `None` (the default) when there is none. Such
  a page approves with `rootkeel.devices.approve(self.store, owner, code)`, and
  `await self.revoke_device(device_id)` signs a device out.

More running parts:

- `listeners()` returns more listeners beside the public (8080) and relay policy (8081) ones,
  `[(port, aiohttp application)]`. They listen on every address, like the built-in ones.
- `tasks()` returns the coroutines that run as long as the broker does. Extend the base class's
  list, which holds the broker's own upkeep.
- `store_extensions()` returns the extensions whose tables the broker's database also keeps; see
  the next section.

```python
# mybroker.py
import asyncio

from aiohttp import web
from rootkeel import broker


class MyBroker(broker.Broker):
    def api_actions(self):
        return super().api_actions() | {"ping": (self.ping, True)}

    async def ping(self, request, owner):
        return web.json_response({"owner": owner})


if __name__ == "__main__":
    asyncio.run(broker.main(MyBroker))
```

## The store

A broker subclass can keep tables of its own in the broker's database. `store_extensions()`
returns `rootkeel.store.Extension(name, migrations, fields=())` values:

- `name` is lowercase letters, digits and underscores, starting with a letter, and different for
  each extension. Prefix your tables with it.
- `migrations` is a list, in order. Each migration is one SQL statement, or a list of statements
  applied together. When the broker opens its database it applies the ones not yet applied, in order
  and all in one transaction, and records how many were (the extension's version). If one of them
  fails, none of them is kept and the version stays as it was. Only ever append to the list. A
  database whose version is higher than the list is long is refused, so an older broker never opens
  tables it does not know.
- `fields` lists the values the extension seals, as `(table, column, key column)`. Seal a value
  with `self.store.seal(value, "table.column", key)` and open it with `self.store.unseal(...)`.
  Opening the database checks that each sealed value opens with the key, as it does for the
  broker's own. A sealed column may hold NULL, which is not checked.

The broker's own tables, and the `extension_versions` table that records each extension's version,
are not part of this interface.

## The admin CLI

`rootkeel.admin.main(argv, commands)` runs the operator CLI with more commands beside its own.
`commands` is `{name: rootkeel.admin.Command(help, run, configure=None)}`: `configure(parser)`, when
given, adds the command's arguments to its argparse subparser, and `run(store, args)` gets the
opened `rootkeel.store.Store` and the parsed arguments and returns the exit status. The built-in
commands keep their names.

```python
# myadmin.py
import sys

from rootkeel import admin


def grants_per_machine(store, args):
    for row in store.all("SELECT machine, COUNT(*) AS n FROM grants WHERE revoked IS NULL GROUP BY machine"):
        print(row["machine"], row["n"])
    return 0


if __name__ == "__main__":
    sys.exit(admin.main(commands={"grant-counts": admin.Command("open grants per machine", grants_per_machine)}))
```

## rt

`rt NAME ...`, for a name `rt` does not know, runs `rt-NAME` from `PATH` with the remaining
arguments and the environment `rt` was started with, the way `git` runs `git-NAME`. The
standalone `rt` does not pass on the library path to its own bundled libraries, so `rt-NAME` can
use the computer's own Python. A name is lowercase letters, digits and hyphens. `rt-NAME` can be
in any language; the server URL `rt login` saved is in `~/.config/rt/url`.

## Capabilities

At every relay login an agent announces its protocol (`rootkeel.agent.PROTOCOL`) and its
capabilities, the names of its operations. The broker records both, lists them per machine in
`GET /api/state`, and calls an operation only on an agent that announced it. A request that needs
more is refused with 409 and a hint to update the agent.

In a broker subclass, `await self.agent(machine, "/_agent/<name>", data)` posts JSON to an
operation and returns its JSON answer, and `self.agent_capabilities(machine_id)` says what an
agent offers. An agent that announces no capabilities offers what
`Broker.legacy_capabilities(protocol)` returns: by default the core operations, `token`, `revoke`
and `sessions`.
