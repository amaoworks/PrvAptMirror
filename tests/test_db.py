from prvaptmirror.db import MIGRATIONS, SCHEMA_VERSION, init_db, migrate


def test_migrate_empty(cfg):
    conn = init_db(cfg)
    ver = conn.execute("PRAGMA user_version").fetchone()[0]
    assert ver == SCHEMA_VERSION
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "packages" in tables
    assert "sessions" in tables
    assert "login_attempts" in tables
    assert "package_sources" in tables
    assert "source_runs" in tables
    assert "source_artifacts" in tables
    dirty = conn.execute("SELECT value FROM settings WHERE key='publish_dirty'").fetchone()[0]
    assert dirty == "0"
    conn.close()


def test_migrate_existing_v1_database(cfg):
    import sqlite3

    conn = sqlite3.connect(cfg.db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(MIGRATIONS[1])
    conn.execute("PRAGMA user_version = 1")
    conn.execute("INSERT INTO settings(key, value) VALUES ('preserved', 'yes')")
    migrate(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT value FROM settings WHERE key='preserved'").fetchone()[0] == "yes"
    assert conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='package_sources'"
    ).fetchone()[0] == 1
    user_cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
    session_cols = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
    assert {"auth_provider", "oidc_issuer", "oidc_sub", "display_name"}.issubset(user_cols)
    assert {
        "auth_method",
        "oidc_username",
        "oidc_groups_json",
        "oidc_access_token_encrypted",
        "oidc_token_expires_at",
        "oidc_verified_at",
    }.issubset(session_cols)
    conn.close()


def test_migrate_existing_v2_database_preserves_users_and_sessions(cfg):
    import sqlite3

    conn = sqlite3.connect(cfg.db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(MIGRATIONS[1])
    conn.executescript(MIGRATIONS[2])
    conn.execute("PRAGMA user_version = 2")
    conn.execute(
        "INSERT INTO users (username, password_hash, must_change_password, created_at) "
        "VALUES ('admin', 'hash', 0, '2026-09-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO sessions (id, user_id, created_at, expires_at, last_seen_at) "
        "VALUES ('sid1', 1, '2026-09-01T00:00:00Z', '2026-09-08T00:00:00Z', '2026-09-01T00:00:00Z')"
    )
    migrate(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    user = conn.execute("SELECT auth_provider, oidc_sub FROM users WHERE username='admin'").fetchone()
    assert user["auth_provider"] == "local"
    assert user["oidc_sub"] is None
    sess = conn.execute("SELECT auth_method FROM sessions WHERE id='sid1'").fetchone()
    assert sess["auth_method"] == "local"
    conn.close()
