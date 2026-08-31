"""SQLite persistence for OAuth clients and tokens.

Persisted so that restarting qiao does not sign every connected client out.
Authorization codes and pending logins are deliberately *not* here: they live
for minutes and losing them on restart costs one retry.

Tokens are stored as SHA-256 digests. The database sits next to the process on
a self-hosted box, and a stolen file should not hand over usable bearer tokens.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

# Anyone on the internet can reach /register, so the table needs a ceiling.
# Reaching it evicts the oldest client rather than refusing new ones: a hard
# failure would let a stranger fill the table and lock the owner out.
MAX_CLIENTS = 100

TABLES = ("oauth_clients", "access_tokens", "refresh_tokens")


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _connect_readonly(path: Path) -> sqlite3.Connection:
    """Open *path* for reading, writing to it only when SQLite leaves no choice.

    A WAL database whose ``-shm`` file is missing cannot be opened read-only:
    SQLite has to rebuild the shared-memory index first, and that is a write.
    That is precisely the state a database is left in when the service was
    killed rather than closed — which is when a backup matters most — so the
    fallback is not an edge case worth failing on.
    """
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return conn
    except sqlite3.DatabaseError:
        conn.close()
        return sqlite3.connect(str(path))


def count_rows(path: str | Path) -> dict[str, int]:
    """Row counts per table, for verifying that a copy is worth keeping."""
    conn = _connect_readonly(Path(path))
    try:
        return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES}
    finally:
        conn.close()


def backup_database(src: str | Path, dst: str | Path) -> dict[str, int]:
    """Copy *src* to *dst* as one self-contained file; return what landed.

    Uses SQLite's online backup rather than a file copy, for two reasons. It is
    safe against a running service, so nothing has to be stopped. And it reads
    through the write-ahead log — where a live deployment keeps everything
    committed since the last checkpoint, which for a long-lived service with a
    small database can be *all* of it. Copying the ``.db`` alone in that state
    yields a valid, empty database and no error at all.

    The destination is created ``0600`` before SQLite sees it: it carries client
    registrations and token digests, and must not be born world-readable.
    """
    src, dst = Path(src), Path(dst)
    os.close(os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    source = _connect_readonly(src)
    try:
        dest = sqlite3.connect(str(dst))
        try:
            source.backup(dest)
            # The copy inherits the source's journal mode, so without this the
            # backup is itself a WAL database — one whose rows can sit in a
            # sidecar. Moving the .db alone would then lose them, which is the
            # exact failure this command exists to prevent. A rollback journal
            # folds the WAL in and leaves a single self-contained file.
            dest.execute("PRAGMA journal_mode=DELETE")
        finally:
            dest.close()
    finally:
        source.close()
    return count_rows(dst)


@dataclass(frozen=True)
class StoredToken:
    client_id: str
    scopes: list[str]
    expires_at: float
    resource: str | None = None


class Store:
    def __init__(self, path: str) -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS oauth_clients (
                client_id  TEXT PRIMARY KEY,
                data       TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS access_tokens (
                token_hash TEXT PRIMARY KEY,
                client_id  TEXT NOT NULL,
                scopes     TEXT NOT NULL,
                resource   TEXT,
                expires_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS refresh_tokens (
                token_hash TEXT PRIMARY KEY,
                client_id  TEXT NOT NULL,
                scopes     TEXT NOT NULL,
                expires_at REAL NOT NULL
            );
            """
        )
        self._conn.commit()
        self.purge_expired()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- clients --

    def put_client(self, client_id: str, data: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO oauth_clients (client_id, data, created_at) "
                "VALUES (?,?,?)",
                (client_id, json.dumps(data), time.time()),
            )
            self._conn.execute(
                "DELETE FROM oauth_clients WHERE client_id IN ("
                "  SELECT client_id FROM oauth_clients"
                "  ORDER BY created_at DESC LIMIT -1 OFFSET ?)",
                (MAX_CLIENTS,),
            )
            self._conn.commit()

    def get_client(self, client_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM oauth_clients WHERE client_id = ?", (client_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    # -- access tokens --

    def put_access_token(
        self,
        token: str,
        client_id: str,
        scopes: list[str],
        expires_at: float,
        resource: str | None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO access_tokens "
                "(token_hash, client_id, scopes, resource, expires_at) VALUES (?,?,?,?,?)",
                (_digest(token), client_id, json.dumps(scopes), resource, expires_at),
            )
            self._conn.commit()

    def get_access_token(self, token: str) -> StoredToken | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT client_id, scopes, resource, expires_at "
                "FROM access_tokens WHERE token_hash = ?",
                (_digest(token),),
            ).fetchone()
        if row is None:
            return None
        return StoredToken(row[0], json.loads(row[1]), row[3], row[2])

    def delete_access_token(self, token: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM access_tokens WHERE token_hash = ?", (_digest(token),)
            )
            self._conn.commit()

    # -- refresh tokens --

    def put_refresh_token(
        self, token: str, client_id: str, scopes: list[str], expires_at: float
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO refresh_tokens "
                "(token_hash, client_id, scopes, expires_at) VALUES (?,?,?,?)",
                (_digest(token), client_id, json.dumps(scopes), expires_at),
            )
            self._conn.commit()

    def get_refresh_token(self, token: str) -> StoredToken | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT client_id, scopes, expires_at FROM refresh_tokens "
                "WHERE token_hash = ?",
                (_digest(token),),
            ).fetchone()
        if row is None:
            return None
        return StoredToken(row[0], json.loads(row[1]), row[2])

    def delete_refresh_token(self, token: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM refresh_tokens WHERE token_hash = ?", (_digest(token),)
            )
            self._conn.commit()

    # -- housekeeping --

    def purge_expired(self) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute("DELETE FROM access_tokens WHERE expires_at <= ?", (now,))
            self._conn.execute(
                "DELETE FROM refresh_tokens WHERE expires_at <= ?", (now,)
            )
            self._conn.commit()
