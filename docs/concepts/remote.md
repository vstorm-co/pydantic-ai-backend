# sandboxd

`sandboxd` runs your agents' sandboxes in **a separate service, on the same machine
or another host**, so your application never needs Docker access. The service owns
the Docker socket and rents out
sandboxes over HTTP; an agent reaches one as a [workspace](workspaces.md) through
`SandboxdWorkspace`.

```python
from pydantic_ai import Agent

from pydantic_ai_backends import ConsoleCapability, SandboxdWorkspace

sandbox = SandboxdWorkspace(service_url="http://sandboxd:8080", token="...")
agent = Agent("anthropic:claude-opus-5-5", capabilities=[sandbox, ConsoleCapability()])
```

The session — and the container behind it — opens on the **first operation**, so
an agent granted a sandbox it never touches costs nothing.

## Remote hosts and placement

AgenticOS, or another application, can reach a remote daemon through its configured
HTTP endpoint. Configure `SandboxdWorkspace(service_url="https://sandboxd-a.example.com",
token=...)` in the application backend; the client does not need the remote host's
Docker socket, container filesystem or local Docker credentials. Browser control
also uses the daemon's authenticated WebSocket endpoint, and Desktop operations
travel through the existing remote workspace.

Keep the endpoint in deployment configuration and the service credential in the
application's secret store or vault. Supply only the authorized session credential
to trusted backend adapters; neither credential belongs in a browser UI. sandboxd
serves plain HTTP by default. For a remote deployment, terminate TLS at an
operator-managed reverse proxy or use a protected private tunnel; preserve
WebSocket upgrades and authentication headers. TLS for this control connection
does not replace the runtime's separate browser egress policy.

Multiple daemon hosts can serve different assigned sessions. Choose a node when a
session is created and persist that assignment alongside its tenant/session ref.
Start, inspection, CDP, Desktop, file, sleep and purge requests for that identity
must keep reaching its assigned owner. Adding capacity can place new sessions on
new nodes; moving an existing session requires an explicit state transfer and
retirement plan. This library does not implement a placement controller, global
session registry or transparent migration of running processes.

Persistent Browser profiles and Desktop HOME require one authoritative daemon for
each storage root. Their exclusive ownership lock rejects another participating
daemon before it can provision or stop containers. Use separate node-local roots,
or a separately designed storage and ownership scheme, when sharding. A random
load balancer or an active-active shared root cannot replace session placement.
Retained state lives on the daemon's host; changing the endpoint alone does not
move it. Public workspace archives also omit private Browser profiles and Desktop
HOME, so they are not a complete interactive-state migration bundle.

## Why this exists

If your application runs in a container and wants a Docker sandbox, there are
only three options:

| Approach | What it costs you |
|---|---|
| Mount `/var/run/docker.sock` into the app | The socket is an unauthenticated API for **root on the host**. Anything that can reach it can start a privileged container that bind-mounts `/`. |
| Docker-in-Docker | Needs `--privileged`. Same outcome, more moving parts. |
| **`sandboxd` + `SandboxdWorkspace`** | The app holds only an HTTP token. One small service holds the socket. |

The third is what this module is. No docker-in-docker.

## Installation

The client needs Pydantic AI and `httpx`; the service needs FastAPI and the Docker
SDK, so they are separate extras — install the client extra in your app image and
the server extra in the sandbox service image.

```bash
pip install "pydantic-ai-backend[workspaces]"   # SandboxdWorkspace (client)
pip install "pydantic-ai-backend[server]"       # sandboxd (service)
```

## Running the service

The shipped entrypoint configures itself from the environment, so a compose file
is all a deployment needs:

```bash
SANDBOXD_TOKEN=a-long-random-secret python -m pydantic_ai_backends.remote.server
```

Every field of [`SandboxdConfig`](../api/remote.md) is `SANDBOXD_` plus its name
in upper case — `SANDBOXD_MAX_SESSIONS`, `SANDBOXD_WORKSPACE_ROOT`,
`SANDBOXD_PERSIST_CONTAINERS`, and so on. There is no separate vocabulary to
learn and nothing to keep in step: the dataclass *is* the documentation.

Three rules cover the parsing:

| | |
|---|---|
| **Absent** | takes the shipped default |
| **Empty**, on a field that may be `None` | turns it off — `SANDBOXD_CPUS=` means no hard CPU ceiling, which absent cannot say |
| **Booleans** | `1/0`, `true/false`, `yes/no`, `on/off`, any case |

A value that will not parse, or a combination the service refuses — hibernation
without a workspace root, a default runtime no entry defines — fails at startup
with one line naming the variable, rather than at the first request.

`SANDBOXD_HOST` and `SANDBOXD_PORT` decide where it listens; they default to
`127.0.0.1:8080`, so a container needs `SANDBOXD_HOST=0.0.0.0`.

### The allowlist from the environment

`SANDBOXD_RUNTIMES` takes a compact form for what a compose file usually wants:

```bash
SANDBOXD_RUNTIMES=python=python:3.12-slim,node=node:24-slim
```

`@name` builds one of the [shipped catalogues](#shipped-catalogues) instead of
pulling an image, and `;field=value` sets that runtime's own ceilings — the
field names are `SandboxRuntime`'s:

```bash
SANDBOXD_RUNTIMES=data=@python-datascience;mem_limit=4g;cpus=3,shell=python:3.12-slim
```

A JSON object is accepted too, and is the only form that can express a runtime
whose package list is written out rather than named:

```bash
SANDBOXD_RUNTIMES='{"ml": {"runtime": {"name": "ml", "base_image": "python:3.12-slim",
                    "packages": ["torch"]}, "mem_limit": "8g"}}'
```

Unset it and the service takes its own default allowlist.

### Configuring it in Python instead

`create_app` takes a `SandboxdConfig` directly, for a service embedded in
something larger. `config_from_env` is importable on its own if you want the
environment parsed and then adjusted:

```python
# sandboxd_app.py
from pydantic_ai_backends.remote.server import SandboxdConfig, create_app

app = create_app(
    SandboxdConfig(
        token="a-long-random-secret",
        runtimes={
            "python": "python:3.12-slim",
            "node": "node:24-slim",
        },
        default_runtime="python",
        max_sessions=20,
        mem_limit="1g",
        cpus=2.0,
        network_mode="none",
        idle_timeout=1800,
        # Files and installed packages survive a reaping.
        workspace_root="/workspaces",
        persist_containers=True,
        workspace_ttl=14 * 24 * 3600,
        # One tenant cannot occupy the whole pool.
        max_sessions_per_tenant=5,
    )
)
```

```bash
uvicorn sandboxd_app:app --host 0.0.0.0 --port 8080
```

In Compose, the socket is mounted **only** into this service, and the service is
never published to the edge:

```yaml
services:
  app:
    # no docker socket here
    environment:
      SANDBOXD_URL: http://sandboxd:8080
      SANDBOXD_TOKEN: ${SANDBOXD_TOKEN}
    networks: [backend]

  sandboxd:
    image: ghcr.io/vstorm-co/sandboxd:latest
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      - sandbox_workspaces:/workspaces
    environment:
      SANDBOXD_TOKEN: ${SANDBOXD_TOKEN:?generate a long random value}
      SANDBOXD_HOST: 0.0.0.0
      SANDBOXD_WORKSPACE_ROOT: /workspaces
      SANDBOXD_PERSIST_CONTAINERS: "true"
      SANDBOXD_MAX_SESSIONS_PER_TENANT: "5"
    networks: [backend]        # deliberately no `ports:`

volumes:
  sandbox_workspaces:
```

Pin the tag in production — `ghcr.io/vstorm-co/sandboxd:0.2` tracks patches of
one minor version, and a bare digest pins it exactly. The image is published
from this repository on every release and contains only the package and its
`server` extra.

## The runtime allowlist

A request names an **alias** and nothing else. What that alias runs — the image,
the ceilings, whether the sandbox gets a network — is the operator's decision,
per runtime:

```python
from pydantic_ai_backends.remote.server import SandboxRuntime, SandboxdConfig

SandboxdConfig(
    token=token,
    runtimes={
        # A ready-made image: starts as fast as a pull.
        "python": SandboxRuntime(image="python:3.12-slim", mem_limit="1g", cpus=1.0),
        # A built runtime: the first session installs the packages into an image,
        # later ones hit the cache. Worth it when per-session installs would
        # dominate.
        "datascience": SandboxRuntime(runtime="python-datascience", mem_limit="4g", cpus=2.0),
        # The one runtime allowed to reach the network, deliberately.
        "scraping": SandboxRuntime(runtime="python-scraping", network_mode="bridge"),
    },
    default_runtime="python",
    # Defaults for any runtime that names none of its own.
    mem_limit="1g",
    cpus=1.0,
)
```

Ceilings are per runtime because they are not one number for a whole service: a
notebook-style data runtime needs several gigabytes where a plain shell needs a
few hundred megabytes, and forcing one value on both either starves the first or
over-commits the host for the second.

A ceiling a runtime leaves unset takes the service-wide value, which is a
**default rather than a maximum** — a runtime may name more. What bounds the host
is `max_sessions` times the largest runtime ceiling, and that is the number to
size for.

`runtime=` accepts the name of any
[built-in runtime](docker.md#built-in-runtimes) or a `RuntimeConfig` of your own.
Its `work_dir` is overridden with the service's, so the workspace volume, the
archive endpoints and a client's paths cannot end up disagreeing about where
files live.

### Shipped catalogues

| Catalogue | What it is |
|---|---|
| `DEFAULT_RUNTIMES` | What you get when you name nothing: `python` and `node`, both ready-made, no ceilings of their own. A default that built package sets would make a fresh deployment's first session take minutes. |
| `SUGGESTED_RUNTIMES` | A fuller catalogue to adopt or copy from — data, analytics, documents, scraping, TypeScript, Go, Rust, each with a memory ceiling that suits it. |

```python
from pydantic_ai_backends.remote.server import SUGGESTED_RUNTIMES, SandboxdConfig

SandboxdConfig(token=token, runtimes=SUGGESTED_RUNTIMES, default_runtime="python")
```

Not the default, because every entry is a commitment on the operator's own host:
`python-datascience` builds an image on first use and is given four gigabytes, and
`python-scraping` is the one entry allowed the network. Those are decisions worth
reading before enabling.

A bare string still works wherever a runtime entry is expected —
`runtimes={"python": "python:3.12-slim"}` is `SandboxRuntime(image=...)`.

## Security model

A process that can talk to the Docker daemon is root-equivalent on the host, so
`sandboxd` is the most sensitive process in a deployment. It is built around
that:

- **Clients choose nothing about the container.** Image, mounts, network mode and
  every resource ceiling come from `SandboxdConfig`. A request carries at most a
  runtime **alias**, validated against the allowlist — so a client cannot run an
  image of its choosing.
- **Session ids are pattern-checked** before they reach a path or a container, so
  one cannot traverse a directory.
- **Each session gets its own token.** The service token is the only one that may
  open or enumerate sessions; a session token reaches only its own sandbox.
- **The token is verified before existence is revealed**, so an unauthenticated
  caller cannot enumerate session ids by watching `401` turn into `404`.
- **`network_mode` defaults to `"none"`.** A service handing sandboxes to
  untrusted code should not give them the network unless that is deliberate.
- Bind it to a private network. It has no TLS and no rate limiting of its own.

### Running sandboxes unprivileged

A container runs as root unless told otherwise, and that is two problems: an
escape starts from uid 0, and every file an agent writes into its bind-mounted
workspace is owned by root **on the host**, so a `sandboxd` running
unprivileged cannot clean up after its own sessions.

`sandbox_uid` turns that off:

```python
SandboxdConfig(
    token=token,
    workspace_root="/var/lib/sandboxd",
    sandbox_uid=1000,
)
```

Built runtimes are then built around that user — a real account for it, a home
directory, and a virtualenv it owns first on `PATH` — and their containers run
as it, with each session's workspace given to it.

The virtualenv is what makes this workable rather than merely safer. A non-root
user cannot write to the interpreter's own `site-packages`, so without one an
agent's first `pip install` fails; `uv`, which has no `--user` mode, fails with
no way forward at all. Owning a virtualenv means both simply work, and console
scripts land somewhere already on `PATH`. Measured in that shape: `whoami`,
`git commit`, `pip install`, `uv pip install` and running the installed tool all
succeed, while `/etc` and the system `site-packages` are refused.

Two things it asks of the deployment:

- **The service must be able to give each workspace to that uid.** Either run it
  with the privilege to `chown`, or run it *as* that uid so the directories are
  created owned by it. A service that can do neither is told so when the session
  opens, rather than starting a sandbox whose first file write would fail with
  an error nothing explains.
- **Ready-made runtimes stay as root.** An image nobody built for this has no
  such user and no virtualenv, so an agent inside one could install nothing. The
  uid reaches runtimes built from a `base_image` and no others.

## Sessions that outlive a run

`SandboxdWorkspace` opens a new session on a run's first operation and records
its id as the run's ref; a later run carrying that ref attaches to the same session,
in a new process even, and finds its files.

On the wire, opening a session id that is already in use is a `409` — silently
sharing another caller's sandbox is the worse failure. `reuse` attaches instead,
for a client that names its own session ids:

```bash
curl -X POST http://sandboxd:8080/sessions -H "X-Sandbox-Token: $TOKEN" \
     -d '{"session_id": "conv-42", "reuse": true}'
```

A `runtime` that disagrees with the open session is **refused**, not honoured.
Honouring it would mean replacing a live sandbox and discarding the files the
caller came back for.

`reuse` opens a fresh, empty session when the one named is gone. A client that
must not carry on in an empty directory sends `attach` instead, which never
creates: it attaches to an open session or to a workspace the service still
holds, and answers `404` otherwise. [`SandboxdWorkspace`](workspaces.md) opens
every ref this way.

### Choosing what shares a session

A ref is what decides who shares files with whom, so it matters what you store it
on:

| Ref stored on | Who shares the sandbox | Good for |
|---|---|---|
| a run id | nobody — ephemeral | one-shot analysis |
| a conversation id | **everyone in that chat**, group chats included | a Slack channel, a web thread |
| a user id | that person across all their chats | a personal workspace |
| an agent id | **everyone who talks to that agent** | one shared machine for a team |

The last two are data-sharing decisions rather than technical ones: with an
agent-keyed sandbox, any user reads what any other user wrote. Make that visible
wherever the choice is made.

The service generates session ids, so they are unguessable; an application naming
its own with `reuse` should derive them from a UUID it generated, never from a
sequential id or user input, and keep them inside 64 characters.

### A session named by you

`SandboxdWorkspace(session_name=...)` is that from the client: a run with no
ref opens the session under the name, or attaches when it is open or its files
are kept, so the application can key the session on its own record - a
conversation, a user - without storing a ref first:

```python
sandbox = SandboxdWorkspace(
    service_url="http://sandboxd:8080",
    token=token,
    session_name=f"conv-{conversation_id}",
)
```

Two runs opening the same name at once both end up in one session: the service
answers the second with `409` while the first is still opening it, and the
client asks again. A ref is still attach-only, so a run continuing a
conversation whose session was purged gets `WorkspaceUnavailableError` rather
than an empty directory - hand it the ref when you know the session existed.

## Making it fast on a small host

Four settings, and on a 4 GB box each one is worth more than it sounds.

```python
SandboxdConfig(
    token=token,
    runtimes=SUGGESTED_RUNTIMES,
    prewarm=True,  # build and pull the allowlist at startup, not on a request
    persist_containers=True,  # a woken session restarts instead of rebuilding
    tmpfs_size="64m",  # scratch writes stay in RAM, off the overlay
    cpu_shares=1024,  # weight rather than a hard cap, so idle cores get used
    cpus=None,
)
```

None of them moves the ceiling as far as separating resident sessions from open
ones does — see [A working set, not a hard cap](#a-working-set-not-a-hard-cap),
which is where the order-of-magnitude is. These four are what make each resident
session cheap once that split is in place.

**`prewarm`** pulls and builds the whole allowlist in the background as the
service starts, sequentially so several builds do not fight over one small host.
Without it the first session on a built runtime pays for the image — measured at
about eleven seconds for a pandas runtime — in the middle of somebody's request.
A runtime that will not build is tried once more, then logged and skipped; one
bad entry does not stop the others being ready.

A deploy can do the same work before the new service starts, so not even the
first session after a release that changed a runtime waits on a build. Run it in
a one-off container of the new image, with the service's own environment and
Docker socket, while the old service keeps serving:

```bash
docker compose run --rm --no-deps sandboxd python -m pydantic_ai_backends.remote.prepare
```

It tries each runtime three times and exits `0` when every image is local, `1`
naming the runtimes that are not (the service still builds those on demand), and
`2` on a configuration it cannot read. The same work is a function,
`prepare_runtimes(config, attempts=...)`, which returns the aliases left unprepared.

**`tmpfs_size`** gives every sandbox an in-memory `/tmp`. Otherwise scratch files
land in the container's write layer, which is slower and grows the disk. The
mount is given `exec` explicitly, because Docker's default is `noexec` and that
breaks installing any package that builds from source.

Its pages are charged to the container's own memory cgroup, so it comes *out of*
`mem_limit` rather than being extra: a sandbox limited to 512m with a 64m `/tmp`
has 448m left for its processes, and one that tries to exceed the limit through
`/tmp` is killed by its own cgroup rather than troubling the host. Keep it small
when many sessions are open at once.

**`cpu_shares` versus `cpus`.** A hard `cpus=1.0` means a sandbox never exceeds
one core — including when the other three are idle, which on a small VPS is
usually the wrong trade. A weight only applies under contention: one active
sandbox may use the whole machine, and several are still divided fairly. Set
both if you want a ceiling *and* fair sharing.

**Builds use BuildKit when the `docker` CLI is present**, which is what lets a
package cache survive between builds — editing one package in a runtime then
re-downloads nothing. The Python SDK has no BuildKit support at all and its
builder rejects cache mounts outright, so without the CLI the generated
Dockerfile falls back to discarding the cache instead. `GET /policy` reports
which builder is in force, so it is never a mystery. The published
`ghcr.io/vstorm-co/sandboxd` image carries the Docker CLI and the buildx plugin
(the client binaries only; the daemon is still the host's), so it builds with
BuildKit as it comes.

Images superseded by a build are removed as it finishes. The tag embeds a digest
of the runtime, so every edit mints a new one and would otherwise leave a few
hundred megabytes behind for good — an image still backing a running container is
left alone.

### What the host is worth, before any of the above

Three changes outside this library, in descending order of megabytes recovered.
None of them needs a code change here.

**`crun` as the daemon's default runtime.** `runc` is Go, with a garbage
collector and a supervising process per container; `crun` is the same interface
in C. Reported at roughly twice the container-lifecycle speed and 30–40% less
per-container overhead, which at a hundred sessions is a gigabyte the sandboxes
get instead:

```json
{ "default-runtime": "crun", "runtimes": { "crun": { "path": "/usr/bin/crun" } } }
```

This is a different question from `oci_runtime`, which selects an *isolation
model* per runtime alias. `crun` is a faster `runc`, not a different boundary, so
it belongs in the daemon's own config where it applies to everything.

**`zram`, and then `memswap_limit`.** A sandbox is denied swap by default —
`memswap_limit` is pinned to `mem_limit` — because a container swapping to a disk
starves every other one on the host. That reasoning does not hold when swap is
`zram`: the pages stay in RAM compressed, idle Python heaps at roughly 3:1, and
the alternative to a little swapping is an OOM kill mid-command. On a host with
`zram` configured, and only there:

```python
SandboxdConfig(token=token, mem_limit="384m", memswap_limit="512m")
```

**One base image across the allowlist.** Read-only pages are shared between
containers only when the layer is literally the same file. Runtimes built from
one `python:3.12-slim` share the interpreter and the standard library; runtimes
built from different bases share nothing. `SUGGESTED_RUNTIMES` is arranged this
way — every Python entry on `python:3.12-slim`, every Node one on `node:24-slim`
— and a custom allowlist is worth checking against the same rule. It is also the
reason containers beat microVMs badly on a small host: a microVM caches those
pages once per guest, so a hundred of them hold a hundred copies.

### The library matters more than the tuning

Measured on one 188 MB CSV, the same `GROUP BY` in each:

| Library | Import | Time | Peak RSS | Under a 384 MB ceiling |
|---|---|---|---|---|
| pandas | 97 MB | 1.7 s | 570 MB | **killed, exit 137** |
| Polars | 43 MB | 0.2 s | 502 MB | survives, 0.7 s |
| DuckDB | 51 MB | 0.2 s | **312 MB** | survives, 0.6 s |

pandas materialises the whole frame and copies freely, so it needs roughly three
times the file in memory. DuckDB and Polars stream, so the same answer fits in a
sandbox that pandas cannot run in at all — and they are about eight times faster
into the bargain.

That single swap does more for how many sessions fit than every container setting
on this page combined: sizing an analysis sandbox for DuckDB rather than pandas
roughly doubles how many run at once on a fixed amount of RAM. It is also the
difference between a readable error and a silent one — DuckDB raises an
`OutOfMemoryException` the agent can read and retry around, where pandas gets
`SIGKILL` and the tool call just reports exit 137.

Hence `python-analytics` in [the catalogue](docker.md#built-in-runtimes) carries a
1 GB ceiling while `python-datascience` carries 4 GB: the second number is pandas'
appetite, not the task's. Keep pandas available — most model-written code reaches
for it first — but point agents that work on real files at the columnar runtime.

## What survives, and for how long

Three settings, and they cover different things. Getting one wrong looks like the
agent forgetting its work:

| Setting | Preserves | Without it |
|---|---|---|
| `workspace_root` | the **work directory**, on a host volume per session | files vanish when the container is reaped |
| `persist_containers` | the container's **write layer** — packages installed with `pip` or `apt` | the agent reinstalls its dependencies after every idle timeout |
| `workspace_ttl` | nothing — it **reclaims** unused workspaces | workspaces accumulate on disk for ever |

Retention pulls the three apart, and the defaults say what an agent's user
expects: **files are kept for ever, builds are reclaimable.**

```python
SandboxdConfig(
    workspace_root="/var/lib/sandboxd",
    persist_containers=True,
    workspace_ttl=None,  # the default: the agent's files are the work
    container_ttl=30 * 86400,  # its installs are rebuildable, so reclaim them
)
```

`container_ttl` removes a *stopped* sandbox container that has been stopped for
that long, keeping its workspace untouched — the disk equivalent of deleting a
build directory and keeping the source. What a session installed inside itself can
be installed again; what it wrote to `/workspace` cannot. `workspace_ttl` is the
opposite knob and deletes the files, so it stays `None` unless a retention policy
says otherwise.

`workspace_root` alone is the trap: `/workspace` comes back but
`pip install pandas` does not, because it landed outside the volume. If a session
is meant to feel like "the same machine", set both.

`persist_containers` names each container after its session, so a reaped session
is *stopped* rather than discarded and the next attach restarts it. The cost is
that stopped containers stay on the host until the session is purged — which is
why it is off by default.

### Ending a session for good

```python
sandbox.stop()  # ends the turn, keeps the files for the next one
sandbox.stop(purge=True)  # discards the container and the workspace
```

Purge when the thing the session belonged to is gone — a deleted conversation, a
user who left. `workspace_ttl` is the safety net for everything nobody
remembered to purge: a workspace with no open session, untouched for longer than
the TTL, is swept. The clock runs from when the session was last *opened*, so an
active session is never swept however old its directory is.

## A working set, not a hard cap

`max_sessions` counts **live sandboxes**, and by default a full pool refuses the
next request with `429`. That is the wrong answer when the pool is full of
sessions nobody is using: an agent is turned away while a hundred containers sit
idle holding slots.

`evict_idle_after` changes that. At the ceiling, the least recently used session
idle for at least that long is **hibernated** to make room:

```python
SandboxdConfig(
    token=token,
    max_sessions=10,  # resident sandboxes — what the RAM has to hold
    max_open_sessions=200,  # sessions that exist — what the disk has to hold
    evict_idle_after=120,  # idle two minutes? your slot can be reused
    workspace_root="/var/lib/sandboxd",
    persist_containers=True,
)
```

Hibernating is not closing. The container, the process supervising it and the
memory both hold are given up; the session's token, its runtime, its event log
and its files stay. Its next request wakes it, finds its work, and pays a
container start — measured at 0.09 s for a persisted one. Nothing the client
holds stops being valid, so it never has to learn that any of this happened.

That splits one number into two, which is the point:

- **`max_sessions`** bounds *resident* sandboxes. This is the RAM number: it
  times the largest runtime ceiling is the worst case the host must survive.
- **`max_open_sessions`** bounds sessions that *exist*, resident and hibernated
  together. This is the disk number, and it is properly much larger. At the
  ceiling the session that has been asleep longest is closed for good; with every
  open session resident, the caller gets `429`.

On a small host that gap is the whole design. Ten resident sessions at 384 MB is
a machine that fits in 4 GB; two hundred open ones is what it can advertise.

A hibernated session shows in `GET /sessions` with `state: "hibernated"` and
`alive: false`, and as **asleep** in the dashboard. `idle_timeout` still ends it:
a session asleep longer than that is closed on the next sweep, since one nobody
came back to is one nobody is coming back to.

Two deliberate limits on it:

- **A busy session is never evicted.** Only sessions idle for at least
  `evict_idle_after` are candidates, because killing an agent's work to serve
  somebody else's first request is worse than making them wait. With every
  session genuinely busy the caller still gets `429` — backpressure is the honest
  answer there, not an unbounded queue. Waking is subject to the same rule: a
  hibernated session whose slot cannot be freed is answered `429` rather than
  taking one from somebody working.
- **It requires `workspace_root`.** Hibernating a session whose files live only
  in its container would discard them silently, so the configuration refuses
  rather than making that trade quietly.
- **What does not survive is process state.** A hibernated session's background
  processes — a dev server left running through the console toolset — are stopped
  with the container. Files survive; a long-lived process does not.

`max_sessions=None` removes the ceiling entirely, for hosts where something else
does the bounding.

## Capacity per tenant

`max_sessions` caps the service. That is not enough when one application serves
many tenants: the busiest one fills the pool and everybody else gets `429`.

```python
sandbox = SandboxdWorkspace(service_url=url, token=token, tenant=str(org_id))
```

With `max_sessions_per_tenant` set, a tenant at its own ceiling is refused while
others are still served. The label is **capacity only** — it grants nothing and
authorizes nothing, and only a holder of the service token can open a session at
all. It is reported back in `GET /sessions` and `GET /policy` so an operator can
see who is holding what.

## Nothing starts until it is used

Building a `SandboxdWorkspace` backend performs no I/O. The session is opened by
the run's first operation, which means a container starts only when the model
actually reaches for a file or a command:

```python
agent = Agent("anthropic:claude-opus-5-5", capabilities=[sandbox, ConsoleCapability()])

result = agent.run_sync("What is 2 + 2?")  # answered without any container
result = agent.run_sync("Write hello.py")  # this is what opens one
```

That matters most for an agent that *may* need a sandbox: granting the capability
costs no container per run. Opening is guarded, so two first operations arriving at
once open one session rather than racing each other into a `409`.

## Browsing files without a sandbox

A workspace outlives the sandbox that wrote it, so listing and reading it should
not cost a container start. Opening a conversation from last week just to see what
the agent produced would otherwise boot a container, wait for it, and reap it
minutes later.

`/workspaces/{session_id}/ls`, `/tree` and `/read` serve the host volume
directly. They work for a session reaped long ago, and there is a typed client
for them:

```python
from pydantic_ai_backends.remote import WorkspaceArchive

archive = WorkspaceArchive("http://sandboxd:8080", token=service_token)
for entry in archive.ls(session_id):
    print(entry["path"], entry["size"])
print(archive.read(session_id, "report.md"))

tree = archive.tree(session_id, max_depth=6, max_entries=2000)
print(len(tree.entries), "entries", "(truncated)" if tree.truncated else "")
```

**`tree` is the call for a file browser.** `ls` lists one directory, so showing
a workspace whose files sit under `uploads/` took one request per directory.
`tree` walks breadth first on the host in one request, bounded by depth and by
entry count, and says when either bound or a directory it could not read left
something out. It needs a service from 0.2.35; an older one answers `404`.

**`trees` is the call for a page of many workspaces.** A browser across all of
one person's workspaces asked `tree` once each, a request and a round trip per
workspace. `POST /workspaces/trees` lists up to 100 in one request, walked side
by side on the host, and answers each on its own: a missing workspace is that
workspace's `404`, not the request's. It needs a service from 0.2.37.

```python
for session_id, tree in archive.trees(session_ids, max_depth=3).items():
    if isinstance(tree, WorkspaceArchiveError):
        print(session_id, "unreadable:", tree.status_code)
    else:
        print(session_id, len(tree.entries), "entries")
```

Four things to know:

- **Requires `workspace_root`.** Without it there is nothing stored to read, and
  the endpoints answer `409` naming the setting rather than pretending the
  workspace is empty.
- **Service token only.** A reaped session has no token of its own left, and the
  intended caller is an application proxying file views to its users *after*
  applying its own authorization.
- **It raises.** No model is waiting on it, and an application answering "show me
  my files" needs to tell "there are none" apart from "the service is
  misconfigured".
  `WorkspaceArchiveError.status_code` carries what the service said.
- **Only the work directory is stored.** A file the agent wrote to `/tmp` is not
  in the volume and so not in the archive.

Paths are interpreted relative to the sandbox's work directory, and an absolute
in-container path works too — so a UI can hand back exactly the path a live
listing showed it.

### Why this is the most careful code in the module

These endpoints read the host filesystem, so path containment is the only thing
between a caller and the rest of the machine. Two ways in are closed:

- `..` in a requested path, refused before anything is opened.
- **A symlink the sandbox itself planted.** Untrusted code in a container can run
  `ln -s /etc/shadow notes.txt`. Inside the container that points at the
  container's own file; read from the host side it would resolve to the host's.
  Checking where a path resolves and then opening it is not enough, because a live
  sandbox can swap a directory for a link in between. So nothing is opened by
  name: every component is opened from its parent's descriptor with `O_NOFOLLOW`.
  A link is never followed, wherever it points, and a listing leaves links out.

## A live session's files, off the host

With a `workspace_root`, the service also answers a live session's file operations
itself: `/sessions/{id}/files/read`, `write`, `stat`, `list`, `realpath`, `mkdir`
and `remove`, under the session's token. They work the way the archive routes above do, from the
session's directory on the host, through descriptors that follow no link.
`SandboxdWorkspace` uses them whenever `/policy` says `native_files`.

Without them, Pydantic AI derives every file operation from shell commands in the
container, one or more `docker exec` each. Measured on Docker Desktop:

| Operation | Through the shell | Native |
|---|---|---|
| read a 1 KB file | 107 ms | 4 ms |
| write a 2 KB file | 155 ms | 4 ms |
| read a 300 KB file | 321 ms | 4 ms |
| write a 300 KB file | 502 ms | 4 ms |
| list a directory | 52 ms | 4 ms |

Some paths are handed back for the shell to handle, answered with `409` for that
one call:

- a path through or to a link;
- a special file;
- a path outside the work directory;
- a file larger than `max_read_bytes`;
- a file the service may not open.

Those are the sandbox's to resolve in its own view.

**`realpath` matters as much as the reads.** The console's path guard and a
confined workspace resolve every path before they read or write it. Through the
shell that is a `docker exec` of its own, so a 1 KiB read with both checks cost
two execs and ~100 ms even with native reads. A path with no link in it is its
own real path, and the service answers that from a few `stat`s. A link still
resolves in the sandbox (`ServicePolicy.native_realpath`).

**A write is atomic.** The bytes go to a temporary file beside the target, which
then replaces it with one `rename`. A write that fails part-way, on a full disk
say, leaves the old file whole, and a reader sees the old content or the new. An
existing file keeps its permission bits. There is no `fsync` after the rename, so
a power cut can lose the new content but not the old file's integrity.

**The read ceiling counts bytes, not headers.** A read stops past
`max_read_bytes` even when the file grew after its size was checked. A write
body is counted as it arrives, so a chunked body with no `Content-Length` is
bounded too.

Writes are native only when the session's sandbox runs as the service's own user,
or as root. The service checks the session's own identity: `sandbox_uid`, the
runtime's `run_as_uid` and the user Docker reports for its container. Otherwise a
file the service created would be one the sandbox could read and not change. A
named user, whose uid only the container knows, writes through the sandbox.
`SANDBOXD_NATIVE_FILES=0` turns all of it off.

**Pass a client, or enter the capability.** `SandboxdWorkspace` without a
`client` opens a new connection per request. That is about 5 ms on every native
operation against 1 ms on a reused connection, before any network latency. Share
an `httpx.AsyncClient` with `client=`, or use the capability as a context manager
and it owns one for as long as it is entered:

```python
async with SandboxdWorkspace(service_url=url, token=token) as sandbox:
    agent = Agent(model, capabilities=[sandbox, ConsoleCapability()])
    await agent.run("...")
```

### Never hand a session token to a browser

Worth stating separately, because the fix is not obvious: the **session** token
authorizes `/run`. Putting one in a web page gives whoever opens DevTools a shell
inside the sandbox. The service token is worse.

Proxy instead — your backend holds the token, checks that this user may see this
conversation, and forwards only listing and reading.

## Dev-server previews

A trusted gateway can stream a development server from a running Docker
session. Keep sandboxd private. Authenticate the browser at the gateway,
serve untrusted app content on an isolated origin and keep both sandboxd
tokens out of the browser. The gateway must discard browser credentials
and incoming `X-Sandbox-*` headers before adding its own token.

Previews are off by default. To enable them for a configured `workbench`
runtime, set these variables. The last two show the default allowlists.

```bash
SANDBOXD_PREVIEWS_ENABLED=true
SANDBOXD_PREVIEW_RUNTIMES=workbench
SANDBOXD_PREVIEW_PORTS=3000,5173,8000
```

The Python settings are `previews_enabled`, `preview_runtimes` and
`preview_ports`. Use tuples for the two allowlists. Choose only images with
Python 3.12 and a private network namespace. Registration also checks the
running container: a persisted container created earlier with
`network_mode: host` or `container:…` is refused with 409. Start the server
inside the session, for example with
`npm run dev -- --host 127.0.0.1 --port 5173`.
One Docker exec per registration runs a Python standard-library helper.
It multiplexes connections to that port on container loopback. It publishes
no ports and makes no network changes.

Send the service token or the session's own token in `X-Sandbox-Token`.
All paths below are relative to `/sessions/{session_id}/previews`.

| Method and suffix | Result |
| --- | --- |
| `GET /capabilities` | Support, reason, allowed ports and limits for this runtime |
| `POST` | Send `{"port":5173}` to register the session's only preview. Returns `id`, `port`, `state` and `reason`. A new registration replaces the current one in any state; see below |
| `GET` | List registrations without probing |
| `GET /{id}` | Probe with `HEAD /` for up to three seconds. Any final HTTP response, including 404, is ready |
| Any HTTP method on `/{id}/http/{path}` | Stream the request and response with the original query and `Host: localhost:<port>`. Redirects pass through |
| WebSocket on `/{id}/ws/{path}` | Relay text, binary, negotiated subprotocols such as `vite-hmr`, and close codes. The upgrade carries the client's `Cookie`, with `Host: localhost:<port>` and `Origin: http://localhost:<port>`. No other client header reaches the server |
| `DELETE /{id}` | Revoke and close open streams. Returns 204, or 404 if gone |

A registration replaces the session's current one, so a client that lost a
registration response can register again. sandboxd attaches the new helper
first, then closes the old helper and its open streams, and returns a new
`id`. The old `id` then answers 404. `POST` answers 409 while another
registration for the same session is in progress, when the session is not
running, or when the session changes during registration.

A pending probe, or a refused connection before the server first answers,
leaves the preview `starting`. A valid response makes it `ready`. A
`ready` preview stays `ready` when a probe times out, because the server is
only busy, for example compiling. A malformed response, or a refused
connection after the server has answered, produces `error`. Each inspection
probes again, for example after the server restarts on the same port. The next
valid response makes the preview `ready`. A probe that times out moves it from
`error` to `starting`, because the server listens again but is slow to answer.
Hibernation or container replacement stops it. Session expiry, deletion and
sandboxd restart discard it.
Inspection and traffic never start, heal or renew a session.

Relay refusals carry `X-Sandbox-Preview-Error`: `unauthorized` (401),
`expired` (404 for a missing registration, or 410 for a connection that
reached its lifetime), `stopped` (410), `limit` (413, 429 or 431),
`unreachable` (502) and `error` for anything else. The relay strips
`X-Sandbox-*` in both directions.

A failure after HTTP response headers aborts the connection without a final
chunk, so the client never takes a truncated body for a complete one. A
failure after WebSocket acceptance closes it with 1011. If the client
disconnects during the request body, the relay resets the connection to the
server instead of ending the body. If the server answers, for example with
413, before it has read the whole body, the relay forwards that answer.

A server has 10 seconds to answer a WebSocket upgrade. After that the relay
refuses the WebSocket with 502 `unreachable`. If the client disconnects first,
the relay stops waiting. Both free the connection.

Each registration permits 16 concurrent connections including probes. A
request past that waits up to 10 seconds for a connection to free up, then
gets 429 `limit`. A client that disconnects while it waits leaves the queue.
Probes do not wait. The limits are 16 KiB for headers, 8 MiB per request body
or WebSocket message, and 30 minutes per connection. HTTP response bodies
stream with back-pressure.

An already connected `SandboxdWorkspaceBackend` implements
`SupportsPreviews`. Call `await backend.preview_capabilities()` first.
Older services without the descriptor report `supported=False`. Use
`register_preview(port)`, `list_previews()`, `inspect_preview(id)` and
`close_preview(id)` for control. These async methods use the existing
session credential.

## Failure behaviour

`POST /sessions/{id}/run` is how a command runs. It takes an argv, an `env` and a
client-chosen `run_id`, keeps stdout and stderr apart,
answers `410` when the sandbox has gone, and reports a command stopped at its
deadline or over its output limit as `timed_out` or `output_limited` instead of
an exit code. `POST /sessions/{id}/runs/{run_id}/stop` stops such a command and
every process it started, for a client that gave up waiting. A sandbox from a
custom `sandbox_builder` needs `run_command` and `stop_command`
(`CommandRunner`) for these; without them `/run` answers `501`.

A sandbox that died between two commands is replaced only when its files outlive
it, on a `workspace_root` or in a persisted container. Without either, the
replacement would be an empty container, so `/run` answers `410` and the client
sees `WorkspaceUnavailableError` instead of carrying on in an empty directory.

## Capacity and reaping

- `max_sessions` caps *resident* sandboxes; beyond it, opening a session either
  hibernates an idle one or answers `429` rather than starting unbounded
  containers. `max_open_sessions` caps how many sessions exist at all, resident
  and hibernated together. `max_sessions_per_tenant` applies a ceiling per
  `tenant` label.
- `idle_timeout` reaps sessions that have gone quiet, and the reaping is visible
  to the service's own bookkeeping — a reaped session's token and event log are
  released with it. It applies to hibernated sessions too, which the sweep ends
  once they have been asleep that long.
- `execute_timeout` clamps every command, so one client cannot occupy a worker
  indefinitely.
- `workspace_ttl` sweeps workspaces no session has opened for that long, on the
  same interval as idle reaping.
- Resource sampling is cached for a few seconds and taken concurrently off the
  event loop. One Docker stats call costs over a second — it waits for a second
  sample to compute a CPU rate — so a listing that sampled each sandbox in turn
  would take a second per session and hold up everything else meanwhile.
- Blocking sandbox calls run on the service's own thread pool (`max_workers`),
  kept separate from asyncio's shared default one because sandbox commands are
  long.
- A running command holds a thread for as long as it runs, reading its output.
  `max_running_commands` (`SANDBOXD_MAX_RUNNING_COMMANDS`, 256 by default) is how
  many may run at once across every session. It was anyio's default of 40, so the
  forty-first command on the service - an `ls` in somebody else's session - waited
  for one of them to finish.
- Commands have that pool to themselves. Stopping a command, inspecting its exit
  and asking whether a container is alive run on a separate pool of 32 threads,
  so a service full of running commands can still stop one. anyio's own default
  limiter is left as it is.
- A command's `timeout` counts from the moment it is asked for. Waiting for a
  thread and creating the exec are inside it, so a slow daemon cannot stretch it.
- `max_sessions` counts the sessions being started as well as the open ones.
  Cancelling an open does not abandon its sandbox: the start finishes and the
  sandbox is held for `release` or idle cleanup, and `shutdown` waits for it.
- Idle cleanup never stops a session with a command or file operation under way,
  and checks again under the session's lock just before it stops one.

## Observability

| Endpoint | Auth | What it gives you |
|---|---|---|
| `GET /` | none | What the service is, and its mounted endpoints |
| `GET /healthz` | none | Liveness, session count, capacity |
| `GET /policy` | service token | The ceilings and image allowlist actually in force |
| `PUT /policy` | service token | Change the ceilings and lifetimes, without a restart |
| `GET /sessions` | service token | Every open session; `?usage=true` also samples memory and CPU |
| `GET /sessions/{id}` | session or service token | One session, without reviving a dead sandbox |
| `GET /sessions/{id}/events?after=<seq>` | session or service token | The session's operation log, for incremental polling |

The activity log records what each operation addressed, whether it succeeded and
how long it took — never file contents or command output, which would turn an
audit trail into a data leak that also grows without bound. It is a bounded ring
buffer per session.

### Changing the ceilings without a restart

`PUT /policy` writes the ceilings and lifetimes onto the running service, and
answers with the whole policy so a caller sees what is now in force — including
the fields it did not touch. Before it, every one of the thirty-odd knobs was
reachable only through the environment, and a restart drops every resident
sandbox: raising one memory ceiling ended every conversation on the host.

```bash
curl -X PUT http://sandboxd:8080/policy \
  -H "X-Sandbox-Token: $SANDBOXD_TOKEN" \
  -d '{"mem_limit": "2g", "workspace_ttl": 86400,
       "runtimes": {"coding": {"cpus": 4.0}}}'
```

**Ceilings and lifetimes only, and the omissions are the point.** A client cannot
name an image, a mount or a device when it creates a session, because a process
holding the Docker socket can start a privileged container that mounts the host.
That reasoning does not stop applying because the caller holds the service token:
in a multi-tenant deployment the token is held by an application, per tenant, and
an organization's administrator is not the person who runs the host.

So what may change is how much a sandbox may consume and how long it may live:

`max_sessions`, `max_open_sessions`, `max_sessions_per_tenant`,
`evict_idle_after`, `idle_timeout`, `execute_timeout`, `max_read_bytes`,
`workspace_ttl`, `container_ttl`, `mem_limit`, `memswap_limit`, `cpus`,
`cpu_shares`, `pids_limit`, `tmpfs_size`, `default_runtime`, and the same
ceilings per already-allowed runtime under `runtimes`.

What may **not**, and stays in the environment where changing it is a deployment
action:

| Refused | Because |
|---|---|
| `runtimes` membership | Adding an alias means naming an image |
| `network_mode` | `host` is not a ceiling, it is an escape |
| `oci_runtime` | The same, one level lower |
| `sandbox_uid` | 0 is root |
| `work_dir` | It is where the workspace volume mounts and the archive reads |
| `persist_containers`, `prewarm` | Startup shape, not ceilings |

Sending one of those is a `422` naming the field, not a key quietly dropped — an
operator who tries to widen the network is told no rather than left believing they
have. An unknown runtime, in `default_runtime` or under `runtimes`, is a `400`:
refused rather than created.

A change applies to the **next** sandbox. Docker sets a ceiling on the container,
so one already running keeps what it was created with — lowering a memory limit
does not reach into the sandbox currently using too much.

### The overrides file

`SANDBOXD_POLICY_OVERRIDES=/etc/sandboxd/policy.json` is the same thing without a
write endpoint, for a deployment that would rather not have one. The file holds
exactly what `PUT /policy` accepts, it is read once before anything is served, and
re-read whenever its modification time moves — the service already sweeps on a
timer, so this rides along with that and adds nothing to shut down.

Both go through one function, so neither can put the service in a state the other
cannot describe: the same writable set, the same validation, the same refusal for
an alias that does not exist.

A malformed file is logged and ignored, and the previous values stand. That is
deliberate: an operator who mistypes a ceiling should get a log line, not a daemon
that will not boot and takes every resident sandbox with it. A file *deleted*
after being read is left alone rather than reverted — reverting would mean keeping
a second copy of the environment's values to put back, and the honest reading of a
deleted overrides file is "stop overriding from here", which is a restart.

### Dashboard

`SandboxdConfig(ui_enabled=True)` serves a dashboard at `/ui`: one
self-contained HTML file, no build step and no CDN, so it works offline and
behind a strict CSP. Three views:

**Sessions** — capacity at a glance, and every open session with its tenant, idle
time and memory against its own ceiling. Clicking a row opens its workspace; a
session can be created here with a runtime, an id and a tenant.

![sandboxd dashboard, sessions view](../assets/dashboard-sessions.png)

**Workspace** — one session at full width: a **Terminal** with command history, a
**Files** browser, the **Activity** log and **Info**.

![sandboxd dashboard, workspace view with the terminal](../assets/dashboard-workspace.png)

**Runtimes & policy** — the allowlist as cards (image, description, memory, CPU,
processes, network, and whether the first session builds an image), the
`SandboxdConfig` that produces it, and every service default and retention
setting in force.

![sandboxd dashboard, runtimes and policy view](../assets/dashboard-runtimes.png)

The Files browser reads the **stored workspace** off the host volume, so it needs
`workspace_root`, starts no container, and shows only the work directory. The
terminal runs commands through `/run`.

Off by default: the page asks a human for the **service** token, and that token
can start containers on the host. Keep it on localhost or a private network.

## Using it with an agent

```python
from pydantic_ai import Agent

from pydantic_ai_backends import ConsoleCapability, SandboxdWorkspace

sandbox = SandboxdWorkspace(service_url="http://sandboxd:8080", token=token)
agent = Agent("anthropic:claude-opus-5-5", capabilities=[sandbox, ConsoleCapability()])
```

The harness's `Coder`, `Shell` and `FileSystem` work in the same workspace. See
[Workspaces](workspaces.md#sandboxd) for refs, removal and the command ceiling.


## Trusted live filesystem mounts

A deployment may opt in to an additional live filesystem at `/project`. The
agent keeps its own image, tools and `/workspace`; files under `/project` are
served by a separate trusted NFS exporter rather than copied or synchronized.
This feature is specific to sandboxd's default Docker builder. It does not add
mount support to the other workspace providers.

The operator configures both `filesystem_gateway_url` and
`filesystem_export_image`, plus `workspace_root` and `persist_containers=True`.
The environment equivalents are `SANDBOXD_FILESYSTEM_GATEWAY_URL` and
`SANDBOXD_FILESYSTEM_EXPORT_IMAGE`. Pin the trusted exporter image by digest.
The published sandboxd image includes `/usr/local/bin/projectfs-export`.
The broker selects that entrypoint and a dedicated NFS readiness healthcheck on
port 2049; the service's normal entrypoint remains sandboxd. The exporter
implements the deployment's filesystem RPC and must be compatible with its gateway.

For an HTTPS gateway signed by an organizational CA, set
`SANDBOXD_FILESYSTEM_CA_BUNDLE` (`filesystem_ca_bundle`) to an operator-mounted
PEM CA bundle **inside sandboxd**. Public Mozilla roots remain trusted. The same
additional certificates are passed directly to the private exporter as
`PROJECTFS_CA_CERTS`; the agent receives neither this setting nor the binding
token. The file may contain CA certificates only, no private keys, and is limited
to 64 KiB. Unreadable or malformed bundles refuse startup. Hostname and expiry
verification remain enabled; redirects are never followed. Ambient
`SSL_CERT_FILE` does not override this gateway-specific trust configuration.
The API client reaching sandboxd has its own HTTPS trust configuration; this
setting covers sandboxd-to-gateway and exporter-to-gateway transport only.

A changed CA bundle changes the retained binding identity. Explicitly recreate
its filesystem before reattaching, preserving the agent workspace; never replace
an active helper or automatically replay interrupted commands.

Service-token callers may inspect `/filesystem-readiness` without creating a
session, exporter, binding or lease. It reports whether filesystem mounts are
configured and whether the gateway origin answers over its configured verified
transport. No binding credential is sent: a non-redirect 401/403/404/405 response
can prove transport, but does **not** prove file authorization, Docker health or
mount admission. `/policy` advertises `filesystem_readiness` for feature
negotiation. Older services omit it; clients must not claim an actual gateway
transport check from their mount configuration alone.

The application passes `FilesystemBinding(id=..., token=SecretStr(...))` to a
named `SandboxdWorkspace`. The SDK checks `/policy` before opening a session;
an old or unconfigured service refuses the binding instead of silently omitting
the mount. Clients cannot choose an image, gateway URL, host path or privileges.
Before admission and execution, sandboxd verifies the binding through
`GET <gateway>/bindings/<id>` using its bearer token. The response must contain
matching `binding_id`, `session_name`, `tenant` and `mount_path: /project`.
The exporter sends operations to `POST <gateway>/bindings/<id>/fs` using the
same immutable credential. Authorization of individual files belongs to that
gateway; immutable lease directories avoid retargeting existing NFS handles.

Each binding has a private exporter bridge without published ports. The agent
never joins it and receives only a Docker local NFS volume, without FUSE,
`SYS_ADMIN`, devices or Docker access. The exporter needs HTTP access to the
operator's gateway. Host and control-plane network sharing are refused.
Binding metadata contains the credential in a private mode-0600 file under
`workspace_root/.filesystem-bindings`, outside agent workspaces; protect this
operator directory and backups like credentials. Responses and validation
errors do not expose it. Binding IDs, tokens and runtime ownership cannot change on reattach. Built
runtimes use their effective operator-selected `run_as_uid` (or root); a
ready-made image requires the operator to set `sandbox_uid` to its numeric user
identity. The exporter presents that identity without changing the agent's image.
Gateway verification is serialized with broker lifecycle changes; slow gateways
can therefore delay admission and command checks across sessions.

Retained agent containers keep the same exporter alive, preserving installed
tools and their workspace across idle stops. A missing, unhealthy or restarted
exporter stops the agent and refuses execution: NFS file handles cannot safely
survive an exporter epoch change. Explicitly recreate the sandbox filesystem
before resuming; interrupted commands are never replayed automatically. Do not
replace the helper beneath an active mount. Existing sessions without the mount
also require explicit recreation; keep their workspace rather than deleting it.
Purging a session removes its owned exporter, volume, bridge and binding record;
the normal workspace TTL sweep removes orphaned records after their workspace is
gone. The application gateway must fail closed when a binding or lease is
revoked, including for already running commands.

## Interactive state retention

The Browser/Desktop APIs in version 0.3.0 add two opt-in startup settings alongside
`workspace_root`: `persist_browser_profiles` / `SANDBOXD_PERSIST_BROWSER_PROFILES`
and `persist_desktop_home` / `SANDBOXD_PERSIST_DESKTOP_HOME`. They reuse session
storage and tenant/runtime bindings, independently of `persist_containers`.
Browser profiles additionally require a per-session encryption key supplied by
the trusted application. See [Browser retention](../browser.md#remembering-sign-ins-after-sleep)
and [Desktop retention](../desktop.md#retaining-files-and-settings) for scope,
secret storage, cleanup, crash limitations and the single-owner volume requirement.
