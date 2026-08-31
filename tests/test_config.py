"""Config loading, and the mistakes it exists to catch."""

from __future__ import annotations

import pytest

from qiao.config import ENV_PASSWORD_HASH, Config, ConfigError

HASH = "scrypt$16384$8$1$abc$def"


def _base(**over):
    raw = {
        "base_url": "https://qiao.example.com",
        "auth": {"password_hash": HASH},
        "backend": {"script": "/tmp/server.py"},
    }
    raw.update(over)
    return raw


def test_minimal_config_loads():
    c = Config.from_dict(_base())
    assert c.base_url == "https://qiao.example.com"
    assert c.password_hash == HASH
    assert c.backend.target() == "/tmp/server.py"
    assert c.host == "127.0.0.1"


def test_trailing_slash_is_normalised():
    assert Config.from_dict(_base(base_url="https://q.example.com/")).base_url == (
        "https://q.example.com"
    )


def test_plaintext_public_base_url_is_refused():
    """A connector will not accept an http:// endpoint; fail now, not in the field."""
    with pytest.raises(ConfigError, match="https"):
        Config.from_dict(_base(base_url="http://qiao.example.com"))


def test_plaintext_loopback_is_allowed():
    c = Config.from_dict(_base(base_url="http://127.0.0.1:9000"))
    assert c.base_url == "http://127.0.0.1:9000"


def test_missing_password_hash_names_the_fix():
    raw = _base()
    raw["auth"] = {}
    with pytest.raises(ConfigError, match="hash-password"):
        Config.from_dict(raw)


def test_environment_overrides_the_file(monkeypatch):
    monkeypatch.setenv(ENV_PASSWORD_HASH, "scrypt$from$env")
    assert Config.from_dict(_base()).password_hash == "scrypt$from$env"


def test_backend_command_becomes_an_mcp_config():
    c = Config.from_dict(
        _base(
            backend={
                "command": "/usr/bin/thing",
                "args": ["--flag"],
                "env": {"K": "V"},
                "mode": "legacy",
            }
        )
    )
    assert c.backend.target() == {
        "mcpServers": {
            "backend": {"command": "/usr/bin/thing", "args": ["--flag"], "env": {"K": "V"}}
        }
    }
    assert c.backend.mode == "legacy"


@pytest.mark.parametrize(
    "backend",
    [
        {},
        {"script": "/a.py", "command": "/b"},
        {"script": "/a.py", "url": "https://x/mcp"},
    ],
)
def test_backend_must_name_exactly_one_target(backend):
    raw = _base()
    raw["backend"] = backend
    with pytest.raises(ConfigError):
        Config.from_dict(raw)


def test_missing_backend_section_is_refused():
    raw = _base()
    del raw["backend"]
    with pytest.raises(ConfigError, match="backend"):
        Config.from_dict(raw)


def test_load_reports_a_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="No config file"):
        Config.load(tmp_path / "nope.toml")


def test_load_reports_an_unreadable_file(tmp_path):
    # The deployed config is 640 root:qiao, so running a CLI command against it
    # as yourself hits this. It should read as a configuration problem, not as
    # an unhandled traceback.
    path = tmp_path / "qiao.toml"
    path.write_text("base_url = 'https://example.com'\n")
    path.chmod(0o000)
    try:
        with pytest.raises(ConfigError, match="permission denied"):
            Config.load(path)
    finally:
        path.chmod(0o600)


def test_load_reports_bad_toml(tmp_path):
    path = tmp_path / "qiao.toml"
    path.write_text("this is not = = toml")
    with pytest.raises(ConfigError, match="valid TOML"):
        Config.load(path)


def test_example_config_is_valid_toml_and_needs_only_a_hash(tmp_path):
    """`qiao init` must produce something that only needs the obvious edits."""
    from qiao.config import EXAMPLE_CONFIG

    path = tmp_path / "qiao.toml"
    path.write_text(EXAMPLE_CONFIG.replace('password_hash = ""', f'password_hash = "{HASH}"'))
    c = Config.load(path)
    assert c.base_url == "https://qiao.example.com"
    assert c.backend.target() == "/path/to/your_mcp_server.py"


def test_backend_mode_rejects_a_specific_handshake_version():
    """The natural guess — naming the version the backend speaks — is invalid."""
    raw = _base()
    raw["backend"] = {"script": "/a.py", "mode": "2024-11-05"}
    with pytest.raises(ConfigError, match="legacy"):
        Config.from_dict(raw)


@pytest.mark.parametrize("mode", ["legacy", "auto", "2026-07-28"])
def test_backend_mode_accepts_the_real_values(mode):
    raw = _base()
    raw["backend"] = {"script": "/a.py", "mode": mode}
    assert Config.from_dict(raw).backend.mode == mode


# --- CLI: placing the hash without letting a shell near it --------------------


def test_hash_password_write_updates_only_that_line(tmp_path, monkeypatch):
    """The hash is $-delimited; --write exists so a shell never touches it."""
    from qiao.cli import main
    from qiao.config import EXAMPLE_CONFIG
    from qiao.passwords import verify_password

    cfg = tmp_path / "qiao.toml"
    cfg.write_text(EXAMPLE_CONFIG)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr("sys.stdin.read", lambda: "hunter2\n")

    assert main(["hash-password", "--write", str(cfg)]) == 0

    text = cfg.read_text()
    stored = text.split('password_hash = "', 1)[1].split('"', 1)[0]
    assert verify_password("hunter2", stored)
    # Everything else survives, including the comments qiao init wrote.
    assert 'base_url = "https://qiao.example.com"' in text
    assert "# Generate with: qiao hash-password" in text


def test_hash_password_write_refuses_a_missing_file(tmp_path, monkeypatch):
    from qiao.cli import main

    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr("sys.stdin.read", lambda: "pw")
    assert main(["hash-password", "--write", str(tmp_path / "nope.toml")]) == 1
