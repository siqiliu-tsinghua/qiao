"""Backing up the OAuth database, and the WAL trap the command exists to avoid."""

from __future__ import annotations

import os
import sqlite3
import stat

import pytest

from qiao.cli import main
from qiao.store import Store, backup_database, count_rows


def _populated(path, clients=3, refresh=2):
    """A store holding rows, with its connection left open like the service's."""
    store = Store(str(path))
    for i in range(clients):
        store.put_client(f"client-{i}", {"client_id": f"client-{i}"})
    for i in range(refresh):
        store.put_refresh_token(f"tok-{i}", f"client-{i}", ["a"], 1e12)
    return store


def test_backup_captures_rows_still_in_the_wal(tmp_path):
    """The whole point: a live database keeps its rows in the -wal, not the .db.

    This is what made the naive copy silently useless -- the main file stays at
    its initial size, a valid and empty database, for as long as no checkpoint
    happens.
    """
    db = tmp_path / "oauth.db"
    store = _populated(db)  # connection stays open, so nothing is checkpointed

    assert (tmp_path / "oauth.db-wal").exists(), "expected WAL mode"
    plain = tmp_path / "plain.db"
    plain.write_bytes(db.read_bytes())
    with pytest.raises(sqlite3.DatabaseError):
        count_rows(plain)

    counts = backup_database(db, tmp_path / "backup.db")
    assert counts == {"oauth_clients": 3, "access_tokens": 0, "refresh_tokens": 2}
    store.close()


def test_backup_works_when_the_shm_is_gone(tmp_path):
    """The state a killed service leaves behind, which is when backups matter."""
    db = tmp_path / "oauth.db"
    _populated(db)._conn.close()  # close without checkpointing niceties
    shm = tmp_path / "oauth.db-shm"
    if shm.exists():
        shm.unlink()

    assert backup_database(db, tmp_path / "backup.db")["oauth_clients"] == 3


def test_backup_does_not_write_to_the_source(tmp_path):
    db = tmp_path / "oauth.db"
    store = _populated(db)
    before = db.stat().st_mtime_ns

    backup_database(db, tmp_path / "backup.db")

    assert db.stat().st_mtime_ns == before
    store.close()


def test_backup_is_not_world_readable(tmp_path):
    """It carries client registrations and token digests."""
    db = tmp_path / "oauth.db"
    _populated(db)
    dest = tmp_path / "backup.db"

    backup_database(db, dest)

    assert not stat.S_IMODE(dest.stat().st_mode) & 0o077


def test_backup_refuses_to_clobber(tmp_path):
    db = tmp_path / "oauth.db"
    _populated(db)
    dest = tmp_path / "backup.db"
    dest.write_text("precious")

    assert main(["backup", str(dest), "--db", str(db)]) == 1
    assert dest.read_text() == "precious"

    assert main(["backup", str(dest), "--db", str(db), "--force"]) == 0
    assert count_rows(dest)["oauth_clients"] == 3


def test_backup_reports_a_missing_source(tmp_path, capsys):
    assert main(["backup", str(tmp_path / "out.db"), "--db", str(tmp_path / "nope.db")]) == 1
    assert "no database at" in capsys.readouterr().err


def test_relative_db_path_error_names_the_directory_it_used(tmp_path, monkeypatch, capsys):
    """The gotcha that bit us live: relative db_path resolves against the caller."""
    config = tmp_path / "qiao.toml"
    config.write_text(
        'base_url = "https://q.example.com"\n'
        '[auth]\npassword_hash = "scrypt$1$2$3$a$b"\ndb_path = "qiao_oauth.db"\n'
        '[backend]\nscript = "/tmp/s.py"\n',
        encoding="utf-8",
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    assert main(["backup", str(tmp_path / "out.db"), "-c", str(config)]) == 1
    err = capsys.readouterr().err
    assert "is relative" in err and str(elsewhere) in err


def test_empty_database_is_flagged_rather_than_reported_ok(tmp_path, capsys):
    db = tmp_path / "oauth.db"
    Store(str(db))

    assert main(["backup", str(tmp_path / "out.db"), "--db", str(db)]) == 0
    out = capsys.readouterr()
    assert "warning" in out.err
    assert "ok" not in out.out


def test_backup_command_prints_the_counts(tmp_path, capsys):
    db = tmp_path / "oauth.db"
    _populated(db)

    assert main(["backup", str(tmp_path / "out.db"), "--db", str(db)]) == 0
    out = capsys.readouterr().out
    assert "clients:  3" in out
    assert "refresh:  2" in out
    assert out.rstrip().endswith("ok")


def test_the_copy_survives_being_moved_alone(tmp_path):
    """A backup is only worth having if the single file is the whole thing."""
    db = tmp_path / "oauth.db"
    store = _populated(db)
    dest = tmp_path / "backup.db"
    backup_database(db, dest)
    store.close()

    # No sidecars at all: the copy must not itself be a WAL database, or it
    # inherits the very failure it was taken to survive.
    for sidecar in ("-wal", "-shm"):
        assert not (tmp_path / f"backup.db{sidecar}").exists()

    moved = tmp_path / "moved.db"
    os.rename(dest, moved)
    assert count_rows(moved)["oauth_clients"] == 3
