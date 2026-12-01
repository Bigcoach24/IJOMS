"""STORE selection, storage/worker settings, and the docs/config files that must list them."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from ijoms_agent.config import Settings, load_settings
from ijoms_agent.repos import InMemorySessionStore, PostgresSessionStore, session_store_from_settings
from ijoms_agent.service import create_app

AGENT = Path(__file__).resolve().parent.parent
DEMO_DIR = Path(__file__).resolve().parent / "fixtures" / "businesses"
NEW_VARS = ("STORE", "DATABASE_URL", "DB_POOL_MIN", "DB_POOL_MAX", "WORKER_POLL_INTERVAL_S",
            "WORKER_CONCURRENCY", "WORKER_JOB_TIMEOUT_S", "WORKER_LEASE_S", "WORKER_MAX_ATTEMPTS",
            "WORKER_BACKOFF_BASE_S", "WORKER_BACKOFF_MAX_S", "WORKER_SCHEDULER_INTERVAL_S")


def test_defaults_keep_the_memory_store(monkeypatch: pytest.MonkeyPatch) -> None:
    for v in NEW_VARS:
        monkeypatch.delenv(v, raising=False)
    s = load_settings()
    assert s.store == "memory" and s.database_url == ""
    store, db = session_store_from_settings(s)
    assert isinstance(store, InMemorySessionStore) and db is None
    app = create_app(Settings(data_dir=DEMO_DIR), configure_logging=False)
    assert isinstance(app.state.store, InMemorySessionStore)


def test_postgres_store_selected_and_url_kept_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STORE", " Postgres ")
    monkeypatch.setenv("DATABASE_URL", "postgresql://app:s3cret-pw@db.example:5432/postgres")
    monkeypatch.setenv("DB_POOL_MAX", "4")
    s = load_settings()
    assert s.store == "postgres" and s.db_pool_max == 4
    assert "s3cret-pw" not in repr(s)
    store, db = session_store_from_settings(s)
    assert isinstance(store, PostgresSessionStore) and db is not None and not db.connected
    assert "s3cret-pw" not in repr(db)
    # building the app does not connect; the pool opens in the startup hook
    app = create_app(Settings(store="postgres", database_url="postgresql://x:y@127.0.0.1:1/z",
                              data_dir=DEMO_DIR), configure_logging=False)
    assert isinstance(app.state.store, PostgresSessionStore)


@pytest.mark.parametrize("store,url", [("postgres", ""), ("postgress", "postgresql://h/db"), ("redis", "")])
def test_bad_store_settings_fail_closed(store: str, url: str) -> None:
    with pytest.raises(ValueError):
        create_app(Settings(store=store, database_url=url, data_dir=DEMO_DIR), configure_logging=False)


def test_settings_documented_in_env_example_and_readme() -> None:
    example = (AGENT / ".env.example").read_text(encoding="utf-8")
    readme = (AGENT / "README.md").read_text(encoding="utf-8")
    for v in NEW_VARS:
        assert f"\n{v}=" in example, v
        assert f"| `{v}` |" in readme, v
    assert "\nSTORE=memory" in example and "\nDATABASE_URL=\n" in example


def test_fly_toml_has_web_and_worker_process_groups() -> None:
    fly = tomllib.loads((AGENT / "fly.toml").read_text(encoding="utf-8"))
    procs = fly["processes"]
    assert set(procs) == {"web", "worker"}
    assert "uvicorn ijoms_agent.service:app" in procs["web"]
    assert procs["worker"].strip() == "python -m ijoms_agent.worker"
    assert fly["http_service"]["processes"] == ["web"]
    assert fly["http_service"]["internal_port"] == 8080


def test_requirements_pin_asyncpg() -> None:
    reqs = (AGENT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert "asyncpg==0.32.0" in reqs
