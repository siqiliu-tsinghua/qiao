"""qiao's command line: init a config, hash a password, run the bridge."""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

from qiao.config import EXAMPLE_CONFIG, Config, ConfigError
from qiao.passwords import hash_password

DEFAULT_CONFIG = "qiao.toml"

# Longer than any reverse proxy's idle-connection timeout is likely to be.
KEEP_ALIVE_SECONDS = 300


def _cmd_init(args: argparse.Namespace) -> int:
    path = Path(args.path)
    if path.exists() and not args.force:
        print(f"{path} already exists (use --force to overwrite)", file=sys.stderr)
        return 1
    path.write_text(EXAMPLE_CONFIG, encoding="utf-8")
    print(f"Wrote {path}")
    print("Next: qiao hash-password, then fill in [auth].password_hash and [backend].")
    return 0


def _cmd_hash_password(args: argparse.Namespace) -> int:
    if sys.stdin.isatty():
        password = getpass.getpass("Owner password: ")
        if password != getpass.getpass("Repeat: "):
            print("Passwords do not match.", file=sys.stderr)
            return 1
    else:
        password = sys.stdin.read().strip()
    if not password:
        print("Password must not be empty.", file=sys.stderr)
        return 1

    encoded = hash_password(password)
    if args.write:
        return _write_hash_into_config(args.write, encoded)

    print(encoded)
    # The hash is $-delimited. Unquoted, a shell eats those as variables and
    # silently stores a truncated string, which then reads as a wrong password.
    print(
        "\nNote: this contains '$'. Quote it, or let qiao place it for you:\n"
        "  qiao hash-password --write qiao.toml",
        file=sys.stderr,
    )
    return 0


def _write_hash_into_config(path: str, encoded: str) -> int:
    """Set [auth].password_hash in an existing config, leaving the rest alone."""
    config_path = Path(path)
    try:
        text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        print(f"{config_path} does not exist — run `qiao init` first.", file=sys.stderr)
        return 1

    import re

    pattern = re.compile(r'^(\s*password_hash\s*=\s*).*$', re.MULTILINE)
    if not pattern.search(text):
        print(
            f"{config_path} has no password_hash line to replace.", file=sys.stderr
        )
        return 1
    # A literal replacement: the hash contains backslash-free but $-laden text,
    # and re.sub would treat parts of it as group references.
    updated = pattern.sub(lambda m: f'{m.group(1)}"{encoded}"', text, count=1)
    config_path.write_text(updated, encoding="utf-8")
    print(f"Wrote password_hash into {config_path}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    import logging

    import uvicorn

    from qiao.server import build_bridge

    # qiao's own loggers need a handler of their own: the frameworks configure
    # theirs and leave everything else to the last-resort handler, which drops
    # anything below WARNING.
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s qiao: %(message)s", "%H:%M:%S"))
    qiao_log = logging.getLogger("qiao")
    qiao_log.setLevel(logging.INFO)
    qiao_log.propagate = False
    if not qiao_log.handlers:
        qiao_log.addHandler(handler)

    try:
        config = Config.load(args.config)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    bridge = build_bridge(
        config.backend.target(),
        base_url=config.base_url,
        password_hash=config.password_hash,
        db_path=config.db_path,
        mode=config.backend.mode,
        server_name=config.server_name,
        per_client_process=config.backend.per_client_process,
        per_client_idle_timeout=config.backend.per_client_idle_timeout,
    )
    print(f"qiao: serving {config.base_url} from {config.host}:{config.port}")
    if config.base_url.startswith("https://"):
        print("qiao: expects a TLS-terminating reverse proxy in front of this port")
    uvicorn.run(
        bridge.http_app(),
        host=config.host,
        port=config.port,
        log_level=args.log_level,
        # Must exceed the idle timeout of whatever pools connections in front of
        # us — Caddy's reverse_proxy holds them for 2 minutes by default.
        # uvicorn's own default is 5 seconds, so the proxy keeps reusing sockets
        # the server has already closed and the client sees a 502 with no trace
        # on this side at all. The upstream has to outlive the pool, not the
        # other way round.
        timeout_keep_alive=KEEP_ALIVE_SECONDS,
    )
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    try:
        config = Config.load(args.config)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"config:   {args.config}")
    print(f"base_url: {config.base_url}")
    print(f"listen:   {config.host}:{config.port}")
    print(f"backend:  {config.backend.target()}")
    print(f"mode:     {config.backend.mode or '(mirror the client)'}")
    if config.backend.per_client_process:
        idle = config.backend.per_client_idle_timeout
        recycle = f"idle backends retired after {idle:g}s" if idle else "never retired"
        print(f"sharing:  one backend per client ({recycle})")
    else:
        print("sharing:  one backend for every client (state is shared)")
    print(f"database: {config.db_path}")
    print("ok")
    return 0


def _cmd_backup(args: argparse.Namespace) -> int:
    from qiao.store import backup_database

    config = None
    if args.db:
        source = Path(args.db)
    else:
        try:
            config = Config.load(args.config)
        except ConfigError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        source = Path(config.db_path)

    if not source.exists():
        print(f"error: no database at {source.absolute()}", file=sys.stderr)
        if config is not None and not source.is_absolute():
            # The service resolves a relative db_path against its
            # WorkingDirectory, which is the state directory — not wherever the
            # operator happened to be standing when they ran this.
            print(
                f"  {config.db_path!r} is relative, so it resolved against {Path.cwd()}.\n"
                "  Run this from the service's working directory, or pass --db "
                "with the full path.",
                file=sys.stderr,
            )
        return 1

    dest = Path(args.dest)
    if dest.exists():
        if not args.force:
            print(f"error: {dest} already exists (use --force to replace)", file=sys.stderr)
            return 1
        dest.unlink()

    try:
        counts = backup_database(source, dest)
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"source:   {source.absolute()}")
    print(f"backup:   {dest.absolute()}")
    print(f"clients:  {counts['oauth_clients']}")
    print(f"refresh:  {counts['refresh_tokens']}")
    print(f"access:   {counts['access_tokens']}")
    if counts["oauth_clients"] == 0 and counts["refresh_tokens"] == 0:
        # Not an error — a fresh deployment looks like this — but if it is not
        # fresh, this is what copying the wrong file looks like, and it is the
        # only chance to notice before the original is gone.
        print(
            "\nwarning: no clients and no refresh tokens. That is correct for a\n"
            "deployment nothing has connected to yet, and wrong for any other.",
            file=sys.stderr,
        )
        return 0
    print("ok")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="qiao",
        description="Bridge a local stdio MCP server to a public HTTPS + OAuth endpoint.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="write a starter config file")
    p_init.add_argument("path", nargs="?", default=DEFAULT_CONFIG)
    p_init.add_argument("--force", action="store_true", help="overwrite an existing file")
    p_init.set_defaults(func=_cmd_init)

    p_hash = sub.add_parser("hash-password", help="hash the owner password for the config")
    p_hash.add_argument(
        "--write",
        metavar="CONFIG",
        nargs="?",
        const=DEFAULT_CONFIG,
        help="write the hash straight into CONFIG instead of printing it "
        "(avoids shell mangling of the $-delimited hash)",
    )
    p_hash.set_defaults(func=_cmd_hash_password)

    p_check = sub.add_parser("check", help="validate the config without starting")
    p_check.add_argument("-c", "--config", default=DEFAULT_CONFIG)
    p_check.set_defaults(func=_cmd_check)

    p_run = sub.add_parser("run", help="run the bridge")
    p_run.add_argument("-c", "--config", default=DEFAULT_CONFIG)
    p_run.add_argument("--log-level", default="info")
    p_run.set_defaults(func=_cmd_run)

    p_backup = sub.add_parser(
        "backup",
        help="copy the OAuth database somewhere safe (works while qiao is running)",
        description="Copy the OAuth database to DEST as one self-contained file. "
        "Safe to run against a live service. Copying the database file yourself "
        "is not: most of a running deployment's rows are in the write-ahead log, "
        "and a plain copy takes none of them without saying so.",
    )
    p_backup.add_argument("dest", help="path to write the copy to")
    p_backup.add_argument("-c", "--config", default=DEFAULT_CONFIG)
    p_backup.add_argument(
        "--db",
        metavar="PATH",
        help="back up this database instead of the one the config names "
        "(for reaching an older install whose config has moved on)",
    )
    p_backup.add_argument("--force", action="store_true", help="replace DEST if it exists")
    p_backup.set_defaults(func=_cmd_backup)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
