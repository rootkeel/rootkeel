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
