**English** · [简体中文](SECURITY.zh-CN.md)

# Security model & responsibility boundary

`qiao` is a **transport + authentication front door** for a backend MCP server.
It is a 100% passthrough: it forwards whatever the backend exposes, verbatim.

## What qiao is responsible for — the gate

`qiao` is responsible for **access**: ensuring that **only the authorized
owner's clients** can pass the OAuth gate and reach the backend. That is the one
part of security that is inherently ours.

`qiao` runs its **own OAuth 2.1 authorization server**. It does not delegate
identity to GitHub, Google, or any other upstream provider: the resource server
and the authorization server live in the same process, tokens are signed and
verified locally, and the consent step at `/authorize` is a password **you** set.

**Your password is the gate.** No third party can issue a token for your
backend, and no upstream provider's availability or account-recovery policy
affects whether you can reach it. The other half of that bargain: there is no
account recovery, and the security of the gate rests entirely on that password.
Choose it accordingly.

Access tokens are bound to the resource server they were requested for
(RFC 8707), and a token presented to a different one is refused. The binding
cannot be *required* — a client that omits `resource` would simply be unable to
connect — so it protects you for every client that sends one, and cannot for a
client that does not.

## What qiao is not responsible for — everything past the gate

`qiao` does **not** sandbox, vet, filter, or reason about the backend's tools.
It cannot: it does not know what the backend does, and by design does not parse
tool payloads.

- **What the tools do** — their behavior, side effects, blast radius — is the
  responsibility of the **backend MCP server's author**.
- **Whether it is safe to expose a given backend** is the responsibility of the
  **operator** deploying `qiao`.

> **We do not vouch for the behavior of the backend's tools. We only vouch that
> only you can reach them.**

## What this means when you deploy

- **The backend runs as the user `qiao` runs as.** A stdio backend is launched
  as a child process and inherits that user — which can read the config file
  holding your password hash, and can read and write the OAuth database. Writing
  it means issuing itself credentials that outlive it.

  The systemd hardening in `docs/deploying.md` does not close this. It keeps the
  backend out of `/home` and out of `qiao`'s own code, but not out of those two
  files, because they belong to the user it is already running as.

  **If your backend can read or write files, run it in a container**, where
  the gate's files are not on its filesystem at all — see
  `docs/backend-in-a-container.md`. The lighter alternative is privilege
  separation: point the backend command at a wrapper that drops to a different
  user (`setpriv`, `sudo -u`) before exec'ing the real server.

- **The host is outside this boundary too.** If you put a public-facing machine
  in front of `qiao`, hardening it is yours to do — `docs/deploying.md` has the
  checklist.
