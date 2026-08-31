# Deploying qiao

This guide walks through an MCP server with no public IP — a homelab server
behind NAT — reached from Claude and ChatGPT on web and mobile. To run it on a
workplace or campus network instead, check with that network's administrator
first.

Written for **Debian 13**. Package names and systemd details differ elsewhere.

`qiao` requires **Python 3.11 or newer, and uses whatever the host already has** —
3.13 on Debian 13, 3.11 on Debian 12. Nothing needs to be installed, built, or
pinned: the floor is set low enough that the system interpreter qualifies on both
current Debian releases, which is the whole point.

## What decides the layout

`qiao` reaches a stdio backend by **launching it as a child process**. There is no
network between them, and there cannot be: stdio is a pipe, not a protocol.

**So `qiao` runs on the same machine as the backend.** Everything else follows
from that one fact.

A connector, meanwhile, is reached from the provider's servers — not from your
phone or your laptop. The endpoint has to be resolvable and reachable from the
public internet. A private overlay network (Tailscale, WireGuard) will not do.

## Two arrangements

**B — the backend stays where it is.** It is heavy, or licensed to that machine,
or it reads local files, or it talks to something on your LAN. `qiao` runs beside
it, and a tunnel carries HTTP out to a host that already has a public address.
This is the common case and the one worked through below.

**A — the backend can move.** It is self-contained and happy on a rented VPS.
Then `qiao` and the backend both live on that VPS and there is no tunnel at all.
Skip to [Arrangement A](#arrangement-a--no-tunnel).

---

# Arrangement B — backend behind NAT

```
Claude / ChatGPT              (requests originate from the provider's backend)
      │ HTTPS :443
      ▼
public host ── reverse proxy: terminates TLS, gets certificates
      │ 127.0.0.1:8080        (plaintext, never exposed)
      ▼
   reverse tunnel
      ▼
homelab ── qiao ──stdio──▶ your MCP server
```

TLS terminates on the public host. One certificate, in one place; nothing
downstream of the tunnel handles TLS.

## Who runs what

Three identities appear below, and confusing them is the most common way this
goes wrong:

| Identity | Does |
|---|---|
| **your login user** | clones the source, installs `uv`, builds the virtualenv, writes the config |
| **root**, via `sudo` | installs packages, moves the tree into `/usr/local/lib`, creates the service user, writes unit files, and owns the program tree once it is built |
| **`qiao`**, created in step 3 | runs the service; owns only its state directory, and cannot write its own code |

**The build runs as your login user, never under `sudo`.** `uv` installs into
your home directory, which is not on root's `PATH` — `sudo`'s `secure_path`
excludes it — so `sudo uv …` is simply not found.

Every command below is prefixed with `sudo` when, and only when, it needs root.

## What you need

- A **domain name** you can point at the public host.
- A **public host**: any small VPS. It runs a reverse proxy and the tunnel
  server; it never runs your backend.
- Your **homelab machine**, able to make outbound connections. No inbound port,
  no port forwarding on your router, no static IP at home.

> Nothing here asks your home connection to accept inbound traffic — the tunnel
> dials out. That is also why a residential line's "no servers" clause is not
> what you are up against here.

### Placeholders in this guide

Several names below stand in for yours. **Substitute every occurrence** — copied
literally, none of them will work:

| In this guide | Replace with |
|---|---|
| `mcp.example.com` | the domain name you are pointing at the public host |
| `203.0.113.10` | your public host's real address |
| `8.8.8.8`, `1.1.1.1` | any two resolvers you trust, outside your own network |

`example.com` and `203.0.113.0/24` are reserved for documentation (RFC 2606 and
RFC 5737) so that no real host is ever named in a guide like this — which also
means they resolve to nothing of yours, and a command that still contains one
has not been filled in.

### Packages

A default Debian install has none of these: every one is `priority: optional`,
and a default install carries only `required`, `important`, and `standard`.
Update the index first, or a fresh machine fails to find them at all.

```bash
# homelab machine
sudo apt update
sudo apt install git curl python3

# public host
sudo apt update
sudo apt install curl openssl
```

## 1. DNS

Point a record at the public host — your own domain and address, not the
placeholders:

```
mcp.example.com.   A   203.0.113.10
```

Then check it resolves **from outside your own network**, because the connector
will not be resolving it from where you are. Any two resolvers you trust will
do; these two are Google's and Cloudflare's, and your own provider's resolvers
work just as well:

```bash
dig +short mcp.example.com @8.8.8.8
dig +short mcp.example.com @1.1.1.1
```

Both must print the public host's address before you go on: the certificate in
step 4 is issued over HTTP-01, which fails until this is true.

## 2. Install qiao on the homelab machine

Everything in this step runs as **your login user** except the one `sudo mv`.

> **There is no PyPI package and no container image**, by design. A single-user
> self-hosted bridge is installed once and upgraded in place, so a clone of the
> repository is the entire distribution — and *Upgrading*, below, replaces this
> tree wholesale rather than updating a package.

```bash
git clone https://github.com/siqiliu-tsinghua/qiao.git ~/qiao
sudo mv ~/qiao /usr/local/lib/qiao   # mv preserves ownership: still yours
cd /usr/local/lib/qiao
```

`/usr/local` is where the FHS puts software the administrator installed by hand,
and Debian keeps its packages out of it, so nothing the distribution ships will
ever collide with this tree.

`mv` keeps the directory owned by you, which is what lets the rest of this step
run without `sudo`. It changes hands in step 3.

> **Move it before you build it, not after.** A virtualenv records absolute paths
> in its own scripts and `pyvenv.cfg`, so the tree cannot be relocated once
> `uv sync` has run — moving it later gives you a `qiao` that fails on paths that
> no longer exist. Decide the install location first; that is why the `mv` comes
> before everything else.

### uv and the dependencies

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
source "$HOME/.local/bin/env"          # the installer prints this; it is required

uv sync --frozen
```

### Configure

```bash
uv run qiao init qiao.toml
uv run qiao hash-password --write qiao.toml     # prompts twice for the password
```

> Use `--write`. A scrypt hash looks like `scrypt$16384$8$1$salt$digest`, and
> pasting it through an unquoted shell variable or a bare heredoc lets the shell
> expand `$16384`, `$8` and `$1` into nothing. You get a silently truncated hash
> and a login that rejects the correct password.

`qiao init` writes a complete file with every section present and commented.
**Edit those values in place — do not replace the file with the excerpt below**,
which shows only the lines that change:

```toml
base_url = "https://mcp.example.com"   # public URL, not the bind address

[server]
host = "127.0.0.1"
port = 9000

[backend]
script = "/usr/local/lib/qiao/tests/fixtures/echo_server.py"
# command = "/usr/local/bin/your-mcp-server"
# args = ["--flag", "value"]
# mode = "legacy"
```

`base_url` is what the OAuth discovery documents advertise and what the
authorization response echoes back as `iss`. A loopback address here yields a
bridge that answers `curl` on the box and is unreachable from every connector —
a miserable thing to debug.

Set `mode = "legacy"` if your backend speaks any pre-2026 protocol version
(`2024-11-05`, `2025-06-18`, …). You cannot name a specific one; every
handshake-era version is `legacy`. Leave it unset to mirror whatever the
incoming client negotiated.

If you have no MCP server to bridge yet, the source ships one:
`tests/fixtures/echo_server.py`, with three tools — `echo`, `add`, and `drip`.
`drip` reports progress once a second, which is how you catch a proxy that
buffers responses.

#### Every client shares one backend

qiao starts **one** backend process and every client you connect goes through
it: the phone app, the web client, each connector you add. Whatever your server
keeps between calls — variables, a working directory, an open file, a cached
login — is therefore shared by all of them.

For plenty of servers that is exactly what you want: start something on your
phone and pick it up in the browser, or keep one expensive session warm instead
of one per connector.

It is the wrong default for a server whose state is per-conversation, where one
client can then read or overwrite what another client is doing. Only you know
which kind yours is.

To give each client its own backend process instead:

```toml
[backend]
per_client_process = true
```

Two things to know before you turn it on. It needs a backend qiao starts itself
(`script` or `command`) — with `url` the server is already running and qiao
cannot hand out copies of it. And it means **one running copy per connector that
calls**, so a heavyweight server multiplies its memory by the number of
connectors you use; they are recycled after 15 minutes idle, tunable with
`per_client_idle_timeout` (`0` keeps them until qiao stops).

Separate processes stop clients from seeing each other's state. They do not put
a boundary around what the backend can reach on the host — same user, same
files, same network. If you want both, run the backend in a container and turn
this on there: **[Running the backend in a
container](backend-in-a-container.md)**, whose per-client section covers the
socket side.

`qiao check` prints which arrangement is in effect, under `sharing:`.

#### State does not persist across a call by itself

One client's calls do **not** share a protocol session: claude.ai opens a fresh
MCP session for every tool call, and the `2026-07-28` protocol drops
protocol-level sessions altogether. Anything a backend files under the MCP
session is gone by the next call.

The backend *process* does persist, so an ordinary variable inside it survives.
What does not is state scoped to the protocol session. A backend that needs
continuity across calls has to mint its own **handle** — return an id in its
result and let the model pass it back as an argument next time — rather than
lean on the session to remember.

`[auth].db_path` stays as generated. It is a relative path, resolved against the
service's working directory — which step 3 points at the state directory, not at
this one, so the OAuth database never lands in the source tree.

### Check

```bash
uv run qiao check -c qiao.toml
```

It prints the resolved `base_url`, listen address, backend, and database path,
then `ok`. Anything else stops here — the service will not fix it.

Now that every `uv` command in this step has run, confirm the virtualenv points
at a Python the service user will be able to execute:

```bash
readlink -f .venv/bin/python3
# /usr/bin/python3.13   ← under /usr, not under any home directory
```

Check it here rather than earlier: `uv run` re-resolves the interpreter and will
rebuild `.venv` if it disagrees with the one already there, so the only reading
that means anything is the one taken after the last `uv` invocation.

## 3. Run it as a service

### Four directories, on purpose

Everything so far has been in one place. Before starting a service, split it,
because these have different lifetimes:

| Path | Owner | Holds | On upgrade |
|---|---|---|---|
| `/usr/local/lib/qiao` | `root:root` | the source and its virtualenv | **replaced wholesale** |
| `/var/lib/qiao` | `qiao:qiao` | the OAuth database | **kept** |
| `/var/lib/qiao-backend` | `qiao:qiao` | the service user's `$HOME` | **kept, but disposable** |
| `/etc/qiao` | `root:qiao` | `qiao.toml` | **kept** |

This is the shape Debian services already have — Gitea, Grafana and Prometheus
all split the same way — and it is what systemd's `StateDirectory=` and
`/etc/<name>` conventions are built around.

The service reads the program tree and `/etc/qiao`, and writes only under
`/var/lib`. That is what makes upgrading `rm -rf /usr/local/lib/qiao` and
reinstall, with nothing of value in the blast radius — and what stops the
service modifying its own code, which it does not own.

The backend runs as the service user, so whatever it writes to that user's home
lands wherever you put it. Keep that home out of `/var/lib/qiao` and it can
never share a directory with the OAuth database.

```bash
sudo useradd --system --home-dir /var/lib/qiao-backend --shell /usr/sbin/nologin qiao

sudo install -d -o root -g root -m 755 /etc/qiao
sudo install -o root -g qiao -m 640 /usr/local/lib/qiao/qiao.toml /etc/qiao/qiao.toml
sudo rm /usr/local/lib/qiao/qiao.toml

sudo chown -R root:root /usr/local/lib/qiao
sudo ln -sfn /usr/local/lib/qiao/.venv/bin/qiao /usr/local/bin/qiao
```

The symlink puts `qiao` on everyone's `PATH`, which is what the maintenance
commands later in this document assume.

Both `/var/lib` directories are created by systemd, not here — `StateDirectory=`
in the unit below makes them, owns them to the service user, and keeps them
writable under the sandbox. Creating them by hand only risks getting the mode
wrong.

The config is `640 root:qiao`: readable by the service, writable by nobody but
root, and holding the password hash, which is why it does not stay world-readable
in the source tree where `qiao init` wrote it.

### The unit

`/etc/systemd/system/qiao.service`:

```ini
[Unit]
Description=qiao — bridge a local MCP server to a public HTTPS endpoint
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=qiao
Group=qiao

# systemd creates both, owns them to qiao, and keeps them writable under
# ProtectSystem=strict. Working from the first puts the OAuth database — and
# anything the backend writes relative to the current directory — in the state
# directory rather than in the source tree. The second is the service user's
# home, which is where the backend will put whatever it keeps there; it is
# listed so systemd creates it, not because qiao writes to it.
StateDirectory=qiao qiao-backend
StateDirectoryMode=0700
WorkingDirectory=/var/lib/qiao

ExecStart=/usr/local/lib/qiao/.venv/bin/qiao run -c /etc/qiao/qiao.toml
Restart=on-failure
RestartSec=5

NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes

[Install]
WantedBy=multi-user.target
```

`Restart=on-failure`, not `always`. A unit that can never start — a bad
`ExecStart`, an unreadable interpreter — must end up `failed` so you can see it.
Under `Restart=always` it flaps forever and `systemctl status` reports
`activating`, which reads at a glance like success.

Calling the virtualenv's `qiao` directly keeps `uv` out of the runtime, so the
service needs no writable cache under the hardening above.

> **Your backend inherits this user — and this sandbox.** `qiao` launches the
> backend as a child process, so it runs as `qiao` with the same access,
> including to `qiao`'s OAuth database. It is equally confined by the hardening:
> `$HOME` is `/var/lib/qiao-backend`, the working directory is `/var/lib/qiao`,
> those two are the **only** writable paths, `ProtectHome=yes` hides `/home` and
> `/root`, and `ProtectSystem=strict` leaves the rest read-only.
>
> **That collides with the reason you are in arrangement B at all.** A backend
> kept on this machine because it reads local files, or writes state anywhere
> else, will start cleanly, pass `qiao check`, answer discovery — and then fail
> at the first real tool call with file errors that read like a bug in the
> backend. `echo_server.py` touches nothing outside itself, so verifying with it
> proves nothing here; the failure waits for the real backend. Grant the paths it
> needs with `ReadWritePaths=` and `ReadOnlyPaths=`, or relax `ProtectHome` /
> `ProtectSystem`.
>
> Anything the backend needs from a *person's* home directory — a config file,
> a key, a credential — has to be installed system-wide instead: `ProtectHome=yes`
> hides `/home` outright. Note that it hides rather than forbids, so the backend
> sees an **empty** `/home`, not a permission error, and reports the file as
> missing. Budget for that when something is "not found" that plainly exists.
>
> To run the backend as a *different* user, make `command` a wrapper that drops
> privileges (`setpriv`, `sudo -u`) before exec'ing the real server.

### Start, and verify it actually started

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now qiao
```

**Do not judge this by `systemctl status` alone**, and do not judge it in the
first second. Wait, then ask three questions:

```bash
systemctl is-active qiao          # active
systemctl show qiao -p NRestarts --value   # 0
ss -tlnp | grep 9000              # LISTEN 127.0.0.1:9000
```

`active` with a rising `NRestarts` is a crash loop, not a running service. If any
of the three disagrees, go to [Troubleshooting](#troubleshooting) before
continuing — nothing later in this document can work until all three hold.

Then confirm qiao itself answers, before any proxy or tunnel is involved:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' \
  http://127.0.0.1:9000/.well-known/oauth-protected-resource/mcp     # 200

curl -sS -i -X POST http://127.0.0.1:9000/mcp \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -3      # 401
```

The 401 must carry a `www-authenticate: Bearer resource_metadata="…"` header. A
200 there means the gate is not in the path.

## 4. Reverse proxy and tunnel server on the public host

### Firewall

Most providers put their own firewall in front of the instance, configured in
their console and entirely separate from anything running on the machine —
`nftables`, `ufw`, or nothing at all may also be active on the host itself.
Whichever layers you have, **these four ports must be open to the internet**:

| Port | Why |
|---|---|
| 22 | ssh — see [Hardening the public host](#hardening-the-public-host) |
| 80 | ACME HTTP-01 — **leave it open, renewal needs it** |
| 443 | HTTPS |
| 7000 | tunnel control port — the shared token is all that guards it |

A default instance often allows only 22. Open the other three **before going
on**: with 80 closed the certificate in step 4 never issues, and with 7000
closed the tunnel in step 5 never connects — and neither failure says anything
about a firewall.

**Do not open the tunnelled port (8080 below).** It carries plaintext and the
reverse proxy reaches it over loopback.

### Caddy

Caddy, because ACME is built in — no certbot layer to maintain — and
`reverse_proxy` does not buffer responses, so streaming works without
configuration. There is an nginx version [at the
end](#nginx-instead-of-caddy) if you would rather.

Debian ships a `caddy` package. Caddy's own repository carries newer releases:

```bash
sudo apt install -y debian-keyring debian-archive-keyring apt-transport-https
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
  | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
  | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo apt update && sudo apt install -y caddy
```

`/etc/caddy/Caddyfile`:

```caddy
{
	email you@example.com
}

mcp.example.com {
	# The only place the caller's public address is ever written down: qiao
	# itself sits behind the tunnel and sees loopback. Keep it — "Banning the
	# scanners" below reads this file, and you cannot reconstruct it later.
	log {
		output file /var/log/caddy/qiao-access.log {
			roll_size 10MiB
			roll_keep 5
		}
		format json
	}

	reverse_proxy 127.0.0.1:8080 {
		transport http {
			# Must stay below the upstream's keep-alive. See "The keep-alive
			# invariant" below — the defaults are the wrong way round.
			keepalive 30s
		}
	}
}
```

```bash
sudo systemctl reload caddy
```

The certificate is issued on the first request to the name. Once it has, check
the chain is complete:

```bash
openssl s_client -connect mcp.example.com:443 -servername mcp.example.com \
  </dev/null 2>/dev/null | grep -E 'Verify return code'
```

You want `Verify return code: 0`. Connector backends are stricter about chains
than browsers are; a missing intermediate produces a site that opens fine in
Chrome and cannot be added as a connector.

### frp

[frp](https://github.com/fatedier/frp) ships as a release tarball, not a package.
The public host needs `frps`, the homelab machine needs `frpc`; install on both
now.

```bash
FRP_VERSION=      # set this to the current release from the releases page
ARCH=linux_amd64  # or linux_arm64

curl -LO "https://github.com/fatedier/frp/releases/download/v${FRP_VERSION}/frp_${FRP_VERSION}_${ARCH}.tar.gz"
tar xzf "frp_${FRP_VERSION}_${ARCH}.tar.gz"

sudo install -m755 "frp_${FRP_VERSION}_${ARCH}/frps" /usr/local/bin/   # public host
sudo install -m755 "frp_${FRP_VERSION}_${ARCH}/frpc" /usr/local/bin/   # homelab
```

Generate the shared token **once**, on the public host, and keep it — both sides
present the identical string:

```bash
openssl rand -base64 32
```

`/opt/frp/frps.toml` on the public host:

```toml
bindPort = 7000

# Tunnelled ports bind to loopback only, so the reverse proxy can reach them and
# the internet cannot — regardless of what the firewall happens to allow.
proxyBindAddr = "127.0.0.1"

auth.method = "token"
auth.token = "<the token you just generated>"

# frp's default is no limit at all: any client presenting the token may claim
# any remote port. Narrow it to the one this deployment uses, so a leaked token
# buys nothing beyond what it was already doing.
allowPorts = [{ single = 8080 }]
maxPortsPerClient = 1
```

Without the token, anyone who can reach port 7000 can register a tunnel. With it
but without `allowPorts`, they can register whatever they like.

`/etc/systemd/system/frps.service`:

```ini
[Unit]
Description=frp server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/local/bin/frps -c /opt/frp/frps.toml
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now frps
ss -tlnp | grep 7000
```

**Expect port 7000 only.** The tunnelled port 8080 does not exist yet: frps opens
it when the client registers, in the next step.

## 5. frp client on the homelab machine

`/opt/frp/frpc.toml`:

```toml
serverAddr = "203.0.113.10"
serverPort = 7000

auth.method = "token"
auth.token = "<the SAME token as frps.toml>"

[[proxies]]
name = "qiao"
type = "tcp"
localIP = "127.0.0.1"
localPort = 9000      # where qiao listens
remotePort = 8080     # what the reverse proxy targets
```

**Do not generate a second token here.** A mismatch fails quietly: the client
retries forever, 8080 never opens on the public host, and the first symptom is a
502 in the next step — which looks like a tunnel problem in general rather than
the token specifically.

`/etc/systemd/system/frpc.service`, same shape as `frps.service` but
`ExecStart=/usr/local/bin/frpc -c /opt/frp/frpc.toml`. Then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now frpc
sudo journalctl -u frpc -n 20 --no-pager      # expect "start proxy success"
```

On the public host, 8080 should now be listening on loopback:

```bash
ss -tlnp | grep 8080
```

The tunnel is now the only thing holding the endpoint up: **if it drops, the
public URL returns 502.**

## 6. Verify the public endpoint

```bash
curl -sS https://mcp.example.com/.well-known/oauth-protected-resource/mcp
curl -sS https://mcp.example.com/.well-known/oauth-authorization-server

curl -sS -i -X POST https://mcp.example.com/mcp \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -5
```

The last one must be **401** with a `WWW-Authenticate` header naming the resource
metadata URL — the same answer you got locally in step 3, now through TLS and the
tunnel. A 200 means the gate is not in the path. A 502 means the tunnel is down.
A 404 at `/` is correct and expected: `qiao` mounts only `/mcp`, the OAuth
endpoints, and the login page.

Adding it to a connector has its own prerequisites, none of which either provider
documents — see the README.

---

# Hardening the public host

`SECURITY.md` describes what `qiao` is responsible for: the OAuth gate, and
nothing past it. **The host itself is not in that boundary — it is yours.** And
this one is worth attention beyond the usual, because it is doing two jobs at
once: it is the only machine of yours on the public internet, and it is also the
way back in to the machine behind NAT. Losing it loses both.

This guide does not spell out the commands — they are well documented elsewhere
and they change. What follows is the checklist, with the terms to search for.

> **Every change in this section alters how you reach this machine.** Read
> [Don't lock yourself out](#dont-lock-yourself-out) first — especially the
> dead-man switch, which is the only thing that helps when a firewall rule is
> the mistake.

**SSH.** Keys only, no passwords, no root — **in this order**, or the change
locks you out of the machine you are changing:

1. **Install your public key first.** Put it in `~/.ssh/authorized_keys` on the
   public host, then open a **second** terminal and actually log in with it.
   Not "it should work" — log in. Keep your current session open until that
   succeeds; it is the only thing standing between you and a rebuild.
2. **Only then disable passwords.** `PasswordAuthentication no` and
   `PubkeyAuthentication yes` in `/etc/ssh/sshd_config` (or a drop-in under
   `/etc/ssh/sshd_config.d/`). Run `sshd -t` before reloading, and verify again
   from a new connection afterwards.
3. `PermitRootLogin no`.
4. `AllowUsers` — name the one account that may log in, rather than leaving it
   open to every account on the box.

Know which private key each authorized key corresponds to, so you can remove one
without locking yourself out.

Search terms: *ssh key-only authentication debian*, *sshd_config hardening*.

**Rate-limit the attempts.** `fail2ban` with the `sshd` jail is the standard
answer; the port will be scanned continuously from the moment it is reachable.
Search: *fail2ban sshd jail debian*.

> This is not a precaution against something hypothetical. Certificates are
> published to Certificate Transparency logs the moment they are issued, and
> scanners watch those logs — expect unfamiliar addresses to be requesting your
> new hostname **within seconds** of the first certificate, before you have
> announced it anywhere. Your endpoint is public knowledge from the moment it
> has a certificate.

**Patch it without being asked.** An internet-facing box you log into twice a
month is exactly the one whose updates you forget. Search:
*unattended-upgrades debian security only*.

## Banning the scanners

The `sshd` jail above watches port 22. Nothing yet watches 443, and 443 is where
the noise actually is. On a public endpoint, **most** of the requests reaching
the reverse proxy will be scanners walking paths that do not exist — a single
address can send hundreds in a minute. None of it is aimed at qiao; it is the
background radiation of having a certificate.

**This has to run on the public host, and only there.** qiao is behind the
tunnel and sees every request as coming from loopback, and its activity log
records operations without callers by design. The caller's real address exists
in exactly one place — the access log you configured in step 4.

### First: check that a ban can actually happen

`fail2ban` will happily record a ban whose firewall command does not exist, and
some hosts hand you exactly that. The package ships
`/etc/fail2ban/jail.d/defaults-debian.conf`, which turns the `sshd` jail on and
hardcodes `banaction = nftables`. But its firewall dependency is
`Recommends: nftables | iptables` — an *either/or*. Which one you already have
decides whether that hardcoded action can run:

- **Stock Debian 13 ships `nftables`** (it is the default firewall stack), so a
  plain install enforces bans out of the box. If this is your host, the check
  below passes and costs you nothing.
- **A provider's cloud image may not.** Images are rebuilt to each provider's
  own taste, and the firewall stack is one of the things they change: some ship
  only `iptables`, some preinstall `ufw` instead, some ship neither and leave the
  choice to you. Any of those already satisfies the `Recommends`, so
  `apt install fail2ban` never pulls `nft`, and the hardcoded `banaction =
  nftables` has nothing to run. **Do not assume your image matches the
  distribution's defaults — check, and install what is missing yourself.**

What makes the broken case dangerous is that it passes every check you would
think to run. `fail2ban-client status sshd` reports the jail active and counts
bans under `Total banned`; the log says `NOTICE [sshd] Ban 203.0.113.5`. Only the
next line, which nothing draws your attention to, says `nft: not found` — and
**no packet was ever dropped**. So check the firewall directly, not `fail2ban`'s
own idea of itself:

```bash
command -v nft || sudo apt install -y nftables
sudo grep -iE 'stderr|Failed to execute ban' /var/log/fail2ban.log | tail
```

The second command should print nothing. If it prints `nft: not found`, every
ban your jails have ever recorded was cosmetic.

Installing `nftables` is not enough on its own — `fail2ban` builds its firewall
rules when a jail's action starts, and `fail2ban-client reload` does not restart
actions that are already running. Restart the service, then prove it works with
a ban you choose yourself:

```bash
sudo systemctl restart fail2ban
sudo fail2ban-client set sshd banip 203.0.113.5   # RFC 5737, never a real host
sudo nft list ruleset
sudo fail2ban-client set sshd unbanip 203.0.113.5
```

**An empty `nft list ruleset` before that ban is not a failure.** Recent
`fail2ban` creates its table on demand, so nothing exists until the first
address is actually banned — which is exactly why the broken state above is so
easy to mistake for a working one. What you want to see is a `f2b-table`
containing your test address, a chain whose `policy` is `accept`, and a reject
rule that matches only members of the set:

```
chain f2b-chain {
        type filter hook input priority filter - 1; policy accept;
        tcp dport 22 ip saddr @addr-set-sshd reject with icmp port-unreachable
}
```

`policy accept` is the part to check. The chain drops nothing by default; only
listed addresses on the listed ports are refused.

> Leave `nftables.service` disabled, which is how Debian ships it. Its
> `/etc/nftables.conf` begins with `flush ruleset` — enabling it later would
> erase `fail2ban`'s table, and any bans in force at the time, without saying so.

### The two filters

Scanners are matched by **what qiao does not serve**, not by a list of known
attack paths — qiao's endpoint list is short and fixed, so it stays correct as
scanner fashions change.

```bash
sudo tee /etc/fail2ban/filter.d/qiao-probe.conf > /dev/null << 'EOF'
[Definition]

datepattern = "ts":{EPOCH}

failregex = ^\{"level":"[^"]*",.*?"client_ip":"<HOST>",.*?"uri":"(?!/(?:mcp|authorize|token|register|revoke|qiao/login|favicon\.ico|\.well-known/))[^"]*",.*?,"status":(?:0|[13-5][0-9][0-9]),

ignoreregex =
EOF
```

Two entries in that list are there to stop you banning yourself or your
certificate, and must not be trimmed:

- **`/.well-known/`** — ACME renewal lives under it. Ban Let's Encrypt and you
  lose the certificate 60 days later, for reasons that will not be obvious at
  the time. It is kept broad rather than naming the three metadata documents
  qiao serves, because connectors probe discovery paths that no specification
  fully pins down.
- **`/favicon.ico`** — the login page asks for one and qiao has none, so your
  own browser produces 404s here every time you authorize a client.

Requests that got a 2xx are never counted: if qiao answered successfully, the
path was real and the list above is what is out of date.

The second filter is the password gate. qiao logs nothing of its own when a
password is wrong — the attempt is visible only as a status code in the proxy's
log:

```bash
sudo tee /etc/fail2ban/filter.d/qiao-auth.conf > /dev/null << 'EOF'
[Definition]

datepattern = "ts":{EPOCH}

failregex = ^\{"level":"[^"]*",.*?"client_ip":"<HOST>",.*?"method":"POST",.*?"uri":"/qiao/login(?:\?[^"]*)?",.*?,"status":(?:401|429),

ignoreregex =
EOF
```

`401` is a wrong password and `429` is another try while the gate was already
locked out. `400` — an expired login link — is deliberately absent: that is what
an owner who left the tab open overnight gets.

### The jail

```bash
sudo tee /etc/fail2ban/jail.d/qiao.local > /dev/null << 'EOF'
[qiao-probe]
enabled  = true
backend  = auto
logpath  = /var/log/caddy/qiao-access.log
filter   = qiao-probe
port     = http,https
findtime = 10m
maxretry = 3
bantime  = 12h

[qiao-auth]
enabled  = true
backend  = auto
logpath  = /var/log/caddy/qiao-access.log
filter   = qiao-auth
port     = http,https
findtime = 10m
maxretry = 4
bantime  = 1h
EOF

sudo systemctl enable --now fail2ban && sudo fail2ban-client reload
```

Three of those lines are choices worth understanding.

**`port = http,https`, not `allports`.** The usual advice is to ban the address
everywhere, and here that is the wrong default: this host is also your way in to
the machine behind NAT. An address banned on all ports is an address that cannot
SSH in — so the one mistake that most plausibly triggers these jails, *your own*
mistake, would cost you both machines at once. Scoped to the web ports, a false
positive is an inconvenience you can log in and undo.

**`backend = auto` and an explicit `logpath`.** If your `jail.local` sets
`backend = systemd` in `[DEFAULT]` — the usual arrangement for the `sshd` jail
on Debian — these two jails must override it. They read a file, not the journal.

**`maxretry = 4` on the gate, below qiao's own limit of 5.** qiao locks the gate
after five wrong passwords, and that lockout is global, not per-address — so a
stranger guessing badly could keep *you* from authorizing a client. Banning at
the fourth attempt means a single-address guesser never reaches the fifth.

### Verify against your own log

Do not take the regexes on faith — run them over traffic you already have:

```bash
sudo fail2ban-regex /var/log/caddy/qiao-access.log /etc/fail2ban/filter.d/qiao-probe.conf
sudo fail2ban-client status qiao-probe
```

What you want to see is a large `matched` count, a `Date template hits` line
covering *every* line in the file, and — most importantly — no address you
recognise. Connector traffic arrives from the provider's own ranges under
user-agents naming the product, and should not match either filter.

To release an address:

```bash
sudo fail2ban-client set qiao-probe unbanip 203.0.113.5
```

Two caveats. **`/` is not on the whitelist** — nothing legitimate ever requests
it, but it is also the first thing you would open to check the service is up,
and three such checks inside ten minutes will ban you from the web ports. Use
the `curl` commands from step 6 instead. And **these filters read Caddy's JSON
log**; on nginx the fields differ and the regexes need rewriting against
whatever `log_format` you chose.

**The tunnel control port.** Port 7000 is open to the world and the shared token
is the only thing standing in front of it. If your homelab has a stable enough
address, restrict 7000 to it in the provider's firewall and stop relying on the
token alone. If it does not, treat that token exactly like a password: long,
random, and rotated if it ever leaks.

**Keep the provider firewall as the outer fence.** Everything above is defence in
depth behind it — the tunnelled port (8080) must stay closed to the internet
regardless, which is what `proxyBindAddr` and the firewall table together
guarantee.

---

# Don't lock yourself out

This applies to any change whose subject is the path you are standing on: the
tunnel, `sshd`, the firewall, routing. The trap is that the feedback and the
remedy travel the same wire. Once the command lands you can neither see what
happened nor repair it, because both require the connection you just changed.

**The rule: before you change one path, have a second one and prove it works —
then make the change from the second path.**

All three parts carry weight:

1. **Have it first.** A second path built after the fact is not a second path.
2. **Prove it.** Connect over it successfully. "It should work" is not proof.
3. **Work from it.** Not standing by — actually run the commands from the other
   side, so that when the first path drops, your session is not on it.

## Firewall rules are the exception — a second path does not help

Everything above assumes the failure takes one route away and leaves another. A
firewall rule does not: a wrong one drops inbound traffic on **every** route at
once, immediately, including the side door below. Two paths buy you nothing
here.

What is left is a rollback you scheduled in advance, or your provider's console.
**So schedule the rollback before you apply the rule:**

```bash
sudo nft list ruleset > /root/rules.bak
sudo sh -c 'sleep 300 && nft flush ruleset && nft -f /root/rules.bak' &
```

**The `flush` is not optional.** `nft -f` on a saved ruleset *adds* to what is
already loaded, so without flushing first the restore fails on the tables that
still exist — and a dead-man switch that fails is worse than none, because you
were counting on it. Flushing also drops `fail2ban`'s table; restart the service
afterwards to rebuild it.

Apply the change, then prove from a **brand-new** connection that you can still
get in, and only then `kill` the sleeping job. If you cannot get in, touch
nothing: in five minutes the rule reverts itself.

Find your provider's serial or VNC console **before** you need it. It is the one
way back into a machine whose firewall is refusing you, and being locked out is
a bad time to start looking for it. (Your homelab machine has no such console —
which is why the rule above matters more there, not less.)

## When there is no second path: a temporary side door

A side door does not have to be a complete environment. It only has to let the
target machine **dial out** to it: as long as the target still has outbound
network, it is still reachable. Spend the ten minutes rather than pushing ahead
without one.

Bring up any cheap VPS, install `frps` on it exactly as in step 4, and on the
target machine **add a second `frpc`** that points at it and maps port 22 —
leaving the existing one untouched. Connect through it once, successfully. Only
then start the dangerous work, and destroy the side door when you are done. A
temporary side door needs no static IP, which also avoids paying for one you
forgot to release.

## The rest of the harness

- **Syntax-check before applying:** `sshd -t`, `caddy validate --config
  /etc/caddy/Caddyfile`, `systemd-analyze verify`, `qiao check`.
- **After a reload, verify with a brand-new connection.** The session you are
  sitting in was established before the change; that it is still alive proves
  nothing. **Do not close it until a fresh connection has succeeded.**
- **Delete last.** Leave the old service `enabled` and the old host running for
  a few days. Deletion is the one irreversible step.
- **DNS is the watershed.** Everything before the cutover is reversible; after
  it, you wait out the TTL. The order is always: both paths verified, then DNS.

## What this does not save you from

Two paths protect against **service-level** lockout, and only while the machine
still boots, still runs `sshd`, and still has outbound network. A change that
takes out the kernel's networking, corrupts the interface configuration, or
leaves the machine not coming up at all is beyond any tunnel — that needs
physical access or out-of-band management, and a homelab machine behind NAT
usually has neither. So before running a command against it, ask: *could this
stop the machine from reaching the network?* If it could, wait until someone can
be in front of it.

---

# Backing up the OAuth database

Everything your connected clients depend on is in one file —
`/var/lib/qiao/qiao_oauth.db`: the registrations they made and the refresh tokens
they hold. Lose it and every connector must be added and authorized again, on
every device.

**Copying that file is not enough, and the failure is silent.**

`qiao` keeps the database in WAL mode, so most of a running deployment's rows
live in `qiao_oauth.db-wal` rather than in `qiao_oauth.db`. Copying the `.db` —
before or after `systemctl stop`, it makes no difference — gets you a valid,
empty database and no error. Use the command instead. It is safe against a
running service:

```bash
sudo sh -c 'cd /var/lib/qiao && qiao backup -c /etc/qiao/qiao.toml /root/qiao-backup.db'
```

```
source:   /var/lib/qiao/qiao_oauth.db
backup:   /root/qiao-backup.db
clients:  23
refresh:  21
access:   1
ok
```

**The counts are the verification** — read them rather than trusting the exit
code. Non-zero `clients` and `refresh` mean you hold the real thing; `access` is
short-lived and may legitimately be zero. The result is a single `0600` file
with no sidecars, so it can be moved on its own.

`cd` into the state directory because `db_path` is relative and resolves from
the working directory, as it does for the service. Use `--db` when the database
is somewhere else:

```bash
sudo qiao backup --db /home/you/qiao/oauth.db /root/qiao-backup.db
```

Copy the result off the machine. A backup on the same disk survives your
mistakes but not the disk's.

---

# Upgrading

The split exists for this. The program tree is disposable; nothing you would mind
losing is in it.

```bash
sudo systemctl stop qiao
sudo rm -rf /usr/local/lib/qiao

# put the new source at /usr/local/lib/qiao owned by you, exactly as in step 2,
# then, as your login user and never under sudo:
cd /usr/local/lib/qiao && uv sync --frozen

sudo chown -R root:root /usr/local/lib/qiao
sudo ln -sfn /usr/local/lib/qiao/.venv/bin/qiao /usr/local/bin/qiao

sudo systemctl start qiao
```

Then ask the same three questions as in step 3. The OAuth database and
`/etc/qiao/qiao.toml` are untouched throughout, so **connected clients keep
working** — their tokens live in the database, not in the tree you replaced.

If a release changes the config format, catch it before starting:

```bash
sudo qiao check -c /etc/qiao/qiao.toml
```

## Moving an existing install into this layout

If `qiao` is already running some other way — from a clone in your home
directory, under your own login — the move is the upgrade above plus one step:
carrying the database across without emptying it.

Read where the running one actually keeps things before touching anything;
`db_path` may be relative, in which case it resolves against `WorkingDirectory`:

```bash
systemctl cat qiao | grep -E 'User|WorkingDirectory|ExecStart'
```

1. **Install the new layout** by steps 2 and 3, but do not enable the unit. This
   touches nothing that is running.

2. **Back up the old database** and copy it off the machine, using `--db` to
   point at it. Note the counts.

3. **Stop and disable the old service.** If it has the same name as the new unit,
   there is nothing to keep apart — disable it, write the new unit over it, and
   accept the downtime between.

4. **Write the backup to the new path** and fix its owner:

   ```bash
   sudo qiao backup --db /home/you/qiao/oauth.db /var/lib/qiao/qiao_oauth.db
   sudo chown qiao:qiao /var/lib/qiao/qiao_oauth.db
   ```

   The counts must match step 2. If they do not, stop: the old file is still
   intact, and that is the only reason this is recoverable.

5. **Start the new service**, verify by step 3, and re-verify the endpoint by
   step 6.

Keep the old tree for a week. It is the only rollback that does not depend on
your backup being good.

**Two things must not change**, or the clients will not survive: `base_url`,
which is the `issuer` the tokens were minted against, and the password hash —
a fresh hash is a fresh password.

Expect one `404` per connected client on the first request afterwards: they are
resuming a session that died with the old process, and they re-initialize by
themselves. Expect the access token count to drop too; `qiao` purges expired
ones at startup. Judge the move by `clients` and `refresh`.

---

# The keep-alive invariant

**The upstream must keep connections alive longer than the downstream pools them
idle.** This survives every proxy you might swap in, and getting it wrong is the
hardest failure in this stack to diagnose.

The defaults are the wrong way round:

| | Default |
|---|---|
| uvicorn `timeout_keep_alive` | 5 seconds |
| Caddy `reverse_proxy` idle | 2 minutes |

The upstream closes first, the proxy still believes the socket is good, and the
next request reuses a dead one. The result is an intermittent **502 with no entry
in the server's log at all**, because the request never arrived. It presents as
"that tool fails sometimes, retrying fixes it".

`qiao` sets `timeout_keep_alive` to 300 seconds; the Caddyfile above pools for 30.
Keep that ordering whatever you put in front.

**The streaming check waits until a connector is attached** (see the README),
because every call to `/mcp` is behind the gate. Once one is, call `drip`: the
progress notifications should arrive once a second. A buffering proxy delivers
them all at once when the call finishes, which looks identical to a working
server until something takes a long time.

---

# Arrangement A — no tunnel

If the backend can live on the public host, put both there and delete two boxes
from the diagram. Everything above applies except frp: install `qiao` and the
backend on the VPS by steps 2 and 3, keep `host = "127.0.0.1"` and `port = 9000`,
and point the reverse proxy straight at it.

The same arrangement covers a backend that already speaks HTTP somewhere
reachable — use `url` in `[backend]` instead of `script` or `command`:

```toml
[backend]
url = "http://127.0.0.1:8931/mcp"
```

---

# nginx instead of Caddy

Certificates are then yours to arrange (certbot or otherwise). The configuration
that matters:

```nginx
location / {
    proxy_pass http://127.0.0.1:8080;
    proxy_http_version 1.1;

    # Without this, streamed responses are held until the call completes and
    # every progress notification arrives at once.
    proxy_buffering off;

    # nginx abandons a silent upstream after 60 seconds by default. A tool that
    # thinks for longer than that is not stuck; raise this past the slowest call
    # you expect. Caddy imposes no such deadline.
    proxy_read_timeout 300s;

    proxy_set_header Host              $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
}
```

`proxy_buffering off` is not optional. Streamable HTTP works without it right up
until a tool takes a few seconds, and then it does not.

The keep-alive invariant does not arise in this configuration: nginx pools
upstream connections only when you declare an `upstream` block with `keepalive`,
and a bare `proxy_pass` opens a fresh connection per request. If you do add one,
keep its `keepalive_timeout` below qiao's 300 seconds — the same reason the Caddy
configuration pools for 30.

---

# Troubleshooting

**`sudo: uv: command not found`** — `uv` lives in your home directory and `sudo`
does not put it on `PATH`. Nothing in step 2 should be run under `sudo`; see
[Who runs what](#who-runs-what).

**Service is `activating`, or `NRestarts` keeps climbing** — it is crash-looping.
The reason is in the journal:

```bash
sudo journalctl -u qiao -n 30 --no-pager
```

**The backend behaves differently under the service than by hand** — run it as
the service user, which is the only way to see what `qiao` sees:

```bash
sudo -u qiao -H /usr/local/bin/your-mcp-server </dev/null | head -5
```

Anything that is not JSON is your answer.

**`status=203/EXEC` and `Permission denied` on `.venv/bin/qiao`** — the
virtualenv points at an interpreter the service user cannot read, almost always
because `uv sync` was run under `sudo` and provisioned one under `/root`:

```bash
readlink -f /usr/local/lib/qiao/.venv/bin/python3
```

If that path is under `/root` or `/home` rather than `/usr`, rebuild it as your
own user:

```bash
sudo rm -rf /usr/local/lib/qiao/.venv
sudo chown -R "$USER" /usr/local/lib/qiao
cd /usr/local/lib/qiao && uv sync --frozen        # never under sudo
sudo chown -R root:root /usr/local/lib/qiao
sudo systemctl restart qiao
```

**Service runs, but `qiao check` complained about `base_url`** — it must be the
public `https://` URL, not the listen address.

**502 from the public URL** — the tunnel is down, or was never up. On the
homelab machine `sudo journalctl -u frpc -n 30 --no-pager`; a token mismatch says
so explicitly. On the public host, `ss -tlnp | grep 8080` shows whether frps ever
opened the port.

**Certificate never issues** — port 80 must be open (HTTP-01), and the name must
already resolve to the public host from outside your network. `sudo journalctl -u
caddy -n 50 --no-pager`.

**Certificate still never issues, after DNS was fixed** — if Caddy tried and
failed before the name resolved here, it may stay on that failed path rather than
retrying cleanly: the challenge reached whatever the name used to point at, got a
404, and Caddy fell back to a second issuer and backed off. Fixing DNS does not
necessarily bring it back on its own.

```bash
sudo systemctl restart caddy
```

This is the practical consequence of step 1: **confirm DNS resolves before putting
the name in the Caddyfile.** Doing it in the other order costs a restart, and on
a name that is already live, a couple of minutes of downtime.

**Everything returns 401** — that is correct for `/mcp` without a token. Use the
discovery endpoints in step 6 to confirm the service is healthy.

**Run it in the foreground to see more:**

```bash
sudo -u qiao -H sh -c 'cd /var/lib/qiao && qiao run -c /etc/qiao/qiao.toml'
```

`-H` gives the command the service user's home, as systemd does.

---

# Two things worth knowing

**`X-Forwarded-*` is trusted from loopback.** `qiao` believes those headers when
the peer is `127.0.0.1`, which is exactly what frp's client looks like. The
premise is that the reverse proxy is the only way in — so the tunnelled port must
stay off the public internet. That is what `proxyBindAddr` and the firewall table
are for.

**Activity logging records the operation name, outcome, and duration** — never
arguments or results. Turn it off with `build_bridge(..., log_activity=False)`.
Do not reach for `FASTMCP_LOG_LEVEL=DEBUG` to see more: it writes tool arguments
into the journal.
