**English** · [简体中文](backend-in-a-container.zh-CN.md)

# Connecting qiao to a containerized backend

## What this solves

A backend MCP server that can read broadly across its host is one you may want
to run inside a container, so that what it can reach is what you chose to put
there and nothing more. Whether to do that, and how, is your decision: this
document does not build the container, does not harden it, and does not care
what the backend is.

It covers one thing — **how qiao connects to a stdio MCP server that is already
inside a container, without becoming the hole the container was meant to close.**

The direct arrangement is the trap. A stdio backend is driven by whatever
process holds its pipe, so the obvious move is to let qiao hold it:
`command = "podman"`, `args = ["run", "-i", …]`. That makes qiao's own user the
one driving the container engine — and a user that can drive the engine can, in
practice, become root. qiao is the component you trust *least* with the host, so
it must not be the one holding engine rights.

## The principle

**qiao never touches the container engine.** systemd owns the container's
lifecycle; qiao only connects to what it produced.

A Unix socket decouples the two. stdio is a parent–child channel, so "systemd
launches the container" and "qiao holds its stdio" name two different parents —
they cannot both be true without something in between, and the socket is that
something.

## The shape

```
client ──HTTPS+OAuth──▶ qiao ──stdio──▶ socat ──▶ /run/qiao-backend.sock
                        (gate user)                     │
                                            systemd socket activation
                                                        ▼
                                            podman run -i  (rootless,
                                                        │   a second user)
                                                        ▼ stdio
                                            your stdio MCP server,
                                            inside its container
```

qiao's backend is still a plain stdio command — `socat`, which relays its own
stdin/stdout to the socket. Everything past the socket is a separate,
systemd-managed service. qiao does not know a container is behind the socket,
and does not need to: it stays a dumb pipe.

## Why podman, not docker

Rootless podman has no daemon. A container starts as a child of the user that
ran it, with that user's privileges and no more. Docker's model is a
system-level daemon, and being able to talk to that daemon is, in practice,
root — the very thing the container is there to keep out of reach.

## The two users

Two unprivileged accounts that meet at exactly one point:

- a **backend user** that runs the container. Rootless podman needs a
  subuid/subgid range and a runtime directory for this user.
- the **gate user** that qiao runs as. It has no subuid range and cannot start a
  container at all. Its only reach toward the backend is permission to *connect*
  to the socket.

`SocketUser=` on the socket unit is the single coupling between them. It grants
connect access and nothing more — not the ability to run, see, or signal the
backend's containers.

## Before you start

This assumes qiao is already installed and runs as the user `qiao` (the
deployment guide covers that). Do these before enabling anything below, or the
socket unit fails to start on a name it cannot resolve:

- **Install the two tools it uses:** `apt install podman socat`.
- **Create the backend user, with a home directory:**
  `useradd --create-home qiao-backend`. It needs a real home — rootless podman
  keeps its per-user image store and state there.
- **Give that user a subuid/subgid range** if your distribution did not do so at
  `useradd` time — check for a `qiao-backend:` line in `/etc/subuid` and
  `/etc/subgid`; adding one is covered by podman's rootless setup documentation.
- **Enable lingering for it:** `loginctl enable-linger qiao-backend`. Without
  this, `/run/user/<uid>` never exists for an account that never logs in, and
  every connection fails.
- **Put your image in that user's store:**
  `sudo -u qiao-backend podman pull YOUR-IMAGE:TAG` (or build it as that user).
  Rootless stores are per-user; an image you can see, or that docker can see, is
  not in `qiao-backend`'s store.

## The three pieces

`YOUR-IMAGE:TAG` and `BACKEND_UID` below are placeholders; substitute your own.

**1. The socket** — `/etc/systemd/system/qiao-backend.socket`:

```ini
[Unit]
Description=stdio socket for the containerized backend

[Socket]
ListenStream=/run/qiao-backend.sock
SocketUser=qiao
SocketMode=0600
Accept=yes

[Install]
WantedBy=sockets.target
```

`SocketUser=qiao` lets the gate user *connect* and nothing more, `SocketMode=0600`
keeps everyone else off it, and `Accept=yes` spawns one backend instance per
connection.

> Keep unit-file comments on their own lines if you annotate these — systemd
> treats a `#` after a value as part of the value, so a trailing note turns
> `SocketUser` into an unresolvable name.

**2. The instance** — `/etc/systemd/system/qiao-backend@.service` (the `@` makes
it a template that `Accept=yes` spawns per connection):

```ini
[Unit]
Description=containerized stdio MCP backend (per connection)

[Service]
User=qiao-backend
Environment=XDG_RUNTIME_DIR=/run/user/BACKEND_UID
StandardInput=socket
StandardOutput=socket
StandardError=journal
ExecStart=/usr/bin/podman run --rm -i YOUR-IMAGE:TAG
TimeoutStopSec=5
```

`User=qiao-backend` runs the container as the backend user, never the gate.
Replace `BACKEND_UID` with that user's **numeric** id — `id -u qiao-backend`,
e.g. `/run/user/989`; the runtime directory it points at is what lingering keeps
alive.

`podman run --rm -i` is all the plumbing needs from you: `-i` so the container
speaks over stdio, `--rm` so each connection's container is disposable.
Everything else that command can carry — isolation, network, mounts — is yours
to decide and belongs in your container runtime's documentation. qiao neither
prescribes nor inspects it.

**3. qiao's config** — the backend is just `socat`:

```toml
[backend]
command = "/usr/bin/socat"
args = ["-", "UNIX-CONNECT:/run/qiao-backend.sock"]
mode = "legacy"          # or whatever your backend negotiates
```

Enable the socket (`systemctl enable --now qiao-backend.socket`) and start qiao.
One long-lived qiao connection holds one container; when qiao restarts, the old
container exits under `--rm` and the next connection spawns a fresh one.

## One container per client

With the config above, **every client shares that one container** — the phone,
the browser, each connector you added. They share whatever the backend remembers
between calls, which is often the point (see [Every client shares one
backend](deploying.md#every-client-shares-one-backend)). When it is not, add one
line:

```toml
[backend]
command = "/usr/bin/socat"
args = ["-", "UNIX-CONNECT:/run/qiao-backend.sock"]
per_client_process = true
```

**The units above need no changes.** qiao opens a separate `socat` per client,
`Accept=yes` already spawns one instance per connection, and each instance is
its own container.

What counts as a client is the **connector**, identified by the OAuth client id
it registered with — not the protocol session, which claude.ai opens fresh for
every tool call and the `2026-07-28` era does not have at all.

Before you turn it on:

- **Containers multiply.** One per connector that actually calls, each with the
  limits you set in `ExecStart`. Size the host for the number of connectors you
  use, not the number you registered.
- **They are recycled when idle**, after 15 minutes by default —
  `per_client_idle_timeout` in seconds, `0` to keep them until qiao stops. A
  container is never torn down while a call is running on it. Recycling loses
  that client's state, exactly as restarting the backend would.
- **Removing and re-adding a connector gives it a new identity**, so it gets a
  new container and starts from nothing.

## Check it works

A running qiao proves only that qiao started, not that the backend behind the
socket does anything. Confirm the chain end to end:

- `systemctl status qiao-backend.socket` — the socket is listening.
- Make a real client call (or run `qiao check`) while watching the per-connection
  units: `journalctl -f -u 'qiao-backend@*'`. A connection should start an
  instance, and `sudo -u qiao-backend podman ps` should show its container.
- A backend that fails to start surfaces **here**, not in qiao's own log — qiao
  sees only a pipe that closed. The first place to look when a tool call fails
  is the instance journal above.

`qiao check` prints the arrangement under `sharing:`.

## Operational notes

- **First start is slower.** A connection now spawns a container before the
  backend has even begun its own start-up. Judge a fresh install's first
  handshake in seconds, not milliseconds; a long-lived connection pays this once.
- **Rootless podman's prerequisites land on the backend unit, never qiao's.**
  The subuid/subgid ranges, `loginctl enable-linger`, and the setuid `newuidmap`
  it relies on — that last one means the *backend* unit must not set
  `NoNewPrivileges=yes`. None of it touches qiao's own unit, whose hardening
  stays intact.
