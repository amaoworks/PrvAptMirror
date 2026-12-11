"""SQLite schema, migrations, helpers."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from prvaptmirror.config import Config
from prvaptmirror.models import PackageRow, User

SCHEMA_VERSION = 3

MIGRATIONS: dict[int, str] = {
    1: """
CREATE TABLE users (
  id            INTEGER PRIMARY KEY,
  username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
  password_hash TEXT NOT NULL,
  must_change_password INTEGER NOT NULL DEFAULT 0,
  created_at    TEXT NOT NULL,
  last_login_at TEXT
);

CREATE TABLE sessions (
  id           TEXT PRIMARY KEY,
  user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at   TEXT NOT NULL,
  expires_at   TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  ip           TEXT,
  user_agent   TEXT
);

CREATE TABLE packages (
  id            INTEGER PRIMARY KEY,
  name          TEXT NOT NULL,
  version       TEXT NOT NULL,
  architecture  TEXT NOT NULL,
  component     TEXT NOT NULL DEFAULT 'main',
  filename      TEXT NOT NULL UNIQUE,
  size          INTEGER NOT NULL,
  md5           TEXT NOT NULL,
  sha1          TEXT NOT NULL,
  sha256        TEXT NOT NULL,
  control_json  TEXT NOT NULL,
  state         TEXT NOT NULL DEFAULT 'active',
  uploaded_at   TEXT NOT NULL,
  uploaded_by   INTEGER REFERENCES users(id),
  UNIQUE(name, version, architecture)
);

CREATE INDEX idx_packages_name ON packages(name);
CREATE INDEX idx_packages_state ON packages(state);

CREATE TABLE publish_runs (
  id            INTEGER PRIMARY KEY,
  started_at    TEXT NOT NULL,
  finished_at   TEXT,
  status        TEXT NOT NULL,
  duration_ms   INTEGER,
  package_count INTEGER,
  error         TEXT
);

CREATE TABLE settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE login_attempts (
  id       INTEGER PRIMARY KEY,
  ip       TEXT NOT NULL,
  username TEXT,
  success  INTEGER NOT NULL,
  at       TEXT NOT NULL
);

CREATE INDEX idx_login_ip_at ON login_attempts(ip, at);
INSERT INTO settings(key, value) VALUES ('publish_dirty', '0');
""",
    2: """
CREATE TABLE package_sources (
  id                   INTEGER PRIMARY KEY,
  name                 TEXT NOT NULL UNIQUE COLLATE NOCASE,
  kind                 TEXT NOT NULL CHECK(kind IN ('github_release', 'direct_url')),
  location             TEXT NOT NULL,
  asset_pattern        TEXT NOT NULL DEFAULT '.*\\.deb$',
  interval_minutes     INTEGER NOT NULL DEFAULT 30,
  release_limit        INTEGER NOT NULL DEFAULT 1,
  include_prereleases  INTEGER NOT NULL DEFAULT 0,
  enabled              INTEGER NOT NULL DEFAULT 1,
  token_encrypted      TEXT,
  created_at           TEXT NOT NULL,
  updated_at           TEXT NOT NULL,
  next_check_at        TEXT NOT NULL,
  last_checked_at      TEXT,
  last_status          TEXT NOT NULL DEFAULT 'never',
  last_error           TEXT,
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  http_etag            TEXT,
  http_last_modified   TEXT
);

CREATE INDEX idx_package_sources_due
  ON package_sources(enabled, next_check_at);

CREATE TABLE source_runs (
  id          INTEGER PRIMARY KEY,
  source_id   INTEGER NOT NULL REFERENCES package_sources(id) ON DELETE CASCADE,
  started_at  TEXT NOT NULL,
  finished_at TEXT,
  status      TEXT NOT NULL,
  discovered  INTEGER NOT NULL DEFAULT 0,
  downloaded  INTEGER NOT NULL DEFAULT 0,
  imported    INTEGER NOT NULL DEFAULT 0,
  skipped     INTEGER NOT NULL DEFAULT 0,
  error       TEXT
);

CREATE INDEX idx_source_runs_source_started
  ON source_runs(source_id, started_at DESC);

CREATE TABLE source_artifacts (
  id            INTEGER PRIMARY KEY,
  source_id     INTEGER NOT NULL REFERENCES package_sources(id) ON DELETE CASCADE,
  external_id   TEXT NOT NULL,
  filename      TEXT NOT NULL,
  remote_url    TEXT NOT NULL,
  size          INTEGER,
  sha256        TEXT,
  package_id    INTEGER REFERENCES packages(id) ON DELETE SET NULL,
  status        TEXT NOT NULL DEFAULT 'pending',
  first_seen_at TEXT NOT NULL,
  finished_at   TEXT,
  error         TEXT,
  UNIQUE(source_id, external_id)
);

CREATE INDEX idx_source_artifacts_source
  ON source_artifacts(source_id, id DESC);
""",
    3: """
ALTER TABLE users ADD COLUMN auth_provider TEXT NOT NULL DEFAULT 'local';
ALTER TABLE users ADD COLUMN oidc_issuer TEXT;
ALTER TABLE users ADD COLUMN oidc_sub TEXT;
ALTER TABLE users ADD COLUMN display_name TEXT;

CREATE UNIQUE INDEX idx_users_oidc_identity
  ON users(oidc_issuer, oidc_sub)
  WHERE oidc_issuer IS NOT NULL AND oidc_sub IS NOT NULL;

ALTER TABLE sessions ADD COLUMN auth_method TEXT NOT NULL DEFAULT 'local';
ALTER TABLE sessions ADD COLUMN oidc_username TEXT;
ALTER TABLE sessions ADD COLUMN oidc_groups_json TEXT;
ALTER TABLE sessions ADD COLUMN oidc_access_token_encrypted TEXT;
ALTER TABLE sessions ADD COLUMN oidc_token_expires_at TEXT;
ALTER TABLE sessions ADD COLUMN oidc_verified_at TEXT;
""",
}


def connect(cfg: Config) -> sqlite3.Connection:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(cfg.db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    for version in range(current + 1, SCHEMA_VERSION + 1):
        conn.executescript(MIGRATIONS[version])
        conn.execute(f"PRAGMA user_version = {version}")


def init_db(cfg: Config) -> sqlite3.Connection:
    conn = connect(cfg)
    migrate(conn)
    try:
        cfg.db_path.chmod(0o600)
    except OSError:
        pass
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def get_setting(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    return str(row["value"])


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def user_from_row(row: sqlite3.Row) -> User:
    keys = row.keys()
    return User(
        id=row["id"],
        username=row["username"],
        password_hash=row["password_hash"],
        must_change_password=bool(row["must_change_password"]),
        created_at=row["created_at"],
        last_login_at=row["last_login_at"],
        auth_provider=str(row["auth_provider"]) if "auth_provider" in keys and row["auth_provider"] else "local",
        oidc_issuer=row["oidc_issuer"] if "oidc_issuer" in keys else None,
        oidc_sub=row["oidc_sub"] if "oidc_sub" in keys else None,
        display_name=row["display_name"] if "display_name" in keys else None,
    )


def get_user_by_username(conn: sqlite3.Connection, username: str) -> User | None:
    row = conn.execute(
        "SELECT * FROM users WHERE username = ? COLLATE NOCASE AND auth_provider = 'local'",
        (username,),
    ).fetchone()
    return user_from_row(row) if row else None


def get_user_by_oidc(conn: sqlite3.Connection, issuer: str, sub: str) -> User | None:
    row = conn.execute(
        "SELECT * FROM users WHERE auth_provider = 'oidc' AND oidc_issuer = ? AND oidc_sub = ?",
        (issuer, sub),
    ).fetchone()
    return user_from_row(row) if row else None


def get_user_by_id(conn: sqlite3.Connection, user_id: int) -> User | None:
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return user_from_row(row) if row else None


def _package_filter(q: str | None, arch: str | None, state: str | None) -> tuple[str, list[str]]:
    sql = " FROM packages WHERE 1=1"
    params: list[str] = []
    if q:
        sql += " AND (name LIKE ? OR version LIKE ?)"
        like = f"%{q}%"
        params.extend([like, like])
    if arch:
        sql += " AND architecture = ?"
        params.append(arch)
    if state:
        sql += " AND state = ?"
        params.append(state)
    return sql, params


_PACKAGE_ORDER = " ORDER BY name COLLATE NOCASE, name, version, architecture"


def list_packages(
    conn: sqlite3.Connection,
    *,
    q: str | None = None,
    arch: str | None = None,
    state: str | None = None,
) -> list[PackageRow]:
    where, params = _package_filter(q, arch, state)
    sql = "SELECT *" + where + _PACKAGE_ORDER
    return [PackageRow.from_row(r) for r in conn.execute(sql, params)]


def package_page(
    conn: sqlite3.Connection, q: str, arch: str, state: str, page: int, page_size: int
) -> tuple[list[PackageRow], int, int, int]:
    where, params = _package_filter(q, arch, state)
    total = conn.execute("SELECT count(*)" + where, params).fetchone()[0]
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(max(1, page), pages)
    sql = "SELECT *" + where + _PACKAGE_ORDER + " LIMIT ? OFFSET ?"
    rows = conn.execute(sql, [*params, page_size, (page - 1) * page_size])
    return [PackageRow.from_row(row) for row in rows], total, page, pages


def package_inventory(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT architecture, state, count(*) AS count, sum(size) AS bytes "
        "FROM packages GROUP BY architecture, state ORDER BY architecture"
    ).fetchall()


def package_architectures(conn: sqlite3.Connection) -> list[str]:
    return [row[0] for row in conn.execute("SELECT DISTINCT architecture FROM packages")]


def get_package(conn: sqlite3.Connection, package_id: int) -> PackageRow | None:
    row = conn.execute("SELECT * FROM packages WHERE id = ?", (package_id,)).fetchone()
    return PackageRow.from_row(row) if row else None


def get_package_nva(
    conn: sqlite3.Connection, name: str, version: str, architecture: str
) -> PackageRow | None:
    row = conn.execute(
        "SELECT * FROM packages WHERE name = ? AND version = ? AND architecture = ?",
        (name, version, architecture),
    ).fetchone()
    return PackageRow.from_row(row) if row else None


def last_publish_status(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT status FROM publish_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return None if row is None else str(row["status"])


def last_publish_row(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM publish_runs ORDER BY id DESC LIMIT 1").fetchone()


def db_exists(path: Path) -> bool:
    return path.is_file()
