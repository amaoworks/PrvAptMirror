"""Password login, OIDC user/session binding, hashed sessions, bootstrap admin."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

from prvaptmirror.config import Config
from prvaptmirror.db import get_user_by_id, get_user_by_oidc, get_user_by_username, user_from_row
from prvaptmirror.events import emit
from prvaptmirror.models import User
from prvaptmirror.oidc import (
    OIDC_SESSION_MAX_SECONDS,
    USERINFO_REVERIFY_SECONDS,
    OidcError,
    OidcIdentity,
     _clean_claim,
    _extract_groups,
    decrypt_session_token,
    discover_provider,
    encrypt_session_token,
    fetch_userinfo,
    is_oidc_admin,
)
from prvaptmirror.ratelimit import iso, parse_iso

HASHER = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2)
SESSION_COOKIE = "prvapt_session"
DUMMY_PASSWORD = "not-the-real-password-used-only-for-timing"
_dummy_hash: str | None = None


def dummy_hash() -> str:
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = HASHER.hash(DUMMY_PASSWORD + secrets.token_hex(8))
    return _dummy_hash


def hash_password(password: str) -> str:
    return HASHER.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return HASHER.verify(password_hash, password)
    except VerifyMismatchError:
        return False
    except Exception:
        return False


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def bootstrap_admin(cfg: Config, conn) -> None:
    existing = conn.execute(
        "SELECT COUNT(*) AS n FROM users WHERE auth_provider = 'local'"
    ).fetchone()["n"]
    if not existing:
        if cfg.admin_password:
            password = cfg.admin_password
            must_change = 0
        else:
            password = secrets.token_urlsafe(20)
            must_change = 1
            cfg.bootstrap_path.write_text(password + "\n", encoding="utf-8")
            os.chmod(cfg.bootstrap_path, 0o600)
            emit("admin_bootstrap_written", path=str(cfg.bootstrap_path))
        conn.execute(
            """
            INSERT INTO users (username, password_hash, must_change_password, created_at, auth_provider)
            VALUES (?, ?, ?, ?, 'local')
            """,
            (cfg.admin_user, hash_password(password), must_change, iso(_utcnow())),
        )
        return
    # Bootstrap credentials are intentionally ignored after the first account
    # exists. Keeping an environment variable must never undo a UI password
    # change on restart.
    return


def _allocate_oidc_username(conn, issuer: str, sub: str, preferred_username: str | None) -> str:
    raw = (preferred_username or sub[:12]).strip()
    slug = re.sub(r"[^A-Za-z0-9._-]", "_", raw)[:48].strip("._-") or "user"
    primary = f"ypass:{slug}"
    collision = conn.execute(
        "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE",
        (primary,),
    ).fetchone()
    if collision is None:
        return primary
    suffix = hashlib.sha256(f"{issuer}\0{sub}".encode("utf-8")).hexdigest()[:8]
    return f"ypass:{slug}#{suffix}"


def upsert_oidc_user(
    conn,
    *,
    issuer: str,
    sub: str,
    preferred_username: str | None,
    display_name: str,
) -> User:
    existing = get_user_by_oidc(conn, issuer, sub)
    if existing is not None:
        if existing.display_name != display_name:
            conn.execute(
                "UPDATE users SET display_name = ? WHERE id = ?",
                (display_name, existing.id),
            )
            return replace(existing, display_name=display_name)
        return existing
    username = _allocate_oidc_username(conn, issuer, sub, preferred_username)
    now = iso(_utcnow())
    cursor = conn.execute(
        """
        INSERT INTO users (
            username, password_hash, must_change_password, created_at,
            auth_provider, oidc_issuer, oidc_sub, display_name
        )
        VALUES (?, '!oidc', 0, ?, 'oidc', ?, ?, ?)
        """,
        (username, now, issuer, sub, display_name),
    )
    user = get_user_by_id(conn, int(cursor.lastrowid))
    assert user is not None
    return user


def create_session(conn, user: User, *, days: int, ip: str | None, user_agent: str | None) -> str:
    token = secrets.token_urlsafe(32)
    now = _utcnow()
    expires = now + timedelta(days=days)
    conn.execute(
        """
        INSERT INTO sessions (id, user_id, created_at, expires_at, last_seen_at, ip, user_agent, auth_method)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'local')
        """,
        (
            hash_session_token(token),
            user.id,
            iso(now),
            iso(expires),
            iso(now),
            ip,
            (user_agent or "")[:256],
        ),
    )
    conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (iso(now), user.id))
    return token


def create_oidc_session(
    cfg: Config,
    conn,
    user: User,
    *,
    identity: OidcIdentity,
    ip: str | None,
    user_agent: str | None,
) -> str:
    token = secrets.token_urlsafe(32)
    now = _utcnow()
    ttl_seconds = min(max(1, cfg.session_days) * 86400, OIDC_SESSION_MAX_SECONDS)
    expires = now + timedelta(seconds=ttl_seconds)
    token_expires_at = (
        iso(now + timedelta(seconds=identity.access_token_expires_in))
        if identity.access_token and identity.access_token_expires_in
        else None
    )
    conn.execute(
        """
        INSERT INTO sessions (
            id, user_id, created_at, expires_at, last_seen_at, ip, user_agent,
            auth_method, oidc_username, oidc_groups_json,
            oidc_access_token_encrypted, oidc_token_expires_at, oidc_verified_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 'oidc', ?, ?, ?, ?, ?)
        """,
        (
            hash_session_token(token),
            user.id,
            iso(now),
            iso(expires),
            iso(now),
            ip,
            (user_agent or "")[:256],
            identity.preferred_username,
            json.dumps(list(identity.groups), ensure_ascii=False),
            encrypt_session_token(cfg.secret_key, identity.access_token),
            token_expires_at,
            iso(now),
        ),
    )
    conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (iso(now), user.id))
    return token


def _parse_groups_json(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    try:
        parsed = json.loads(raw)
    except ValueError:
        return ()
    if not isinstance(parsed, list):
        return ()
    return tuple(str(item).strip() for item in parsed if isinstance(item, str) and item.strip())


def _maybe_reverify_oidc_session(
    cfg: Config,
    conn,
    sid: str,
    user: User,
    *,
    oidc_username: str | None,
    groups: tuple[str, ...],
    encrypted_access_token: str | None,
    token_expires_at: str | None,
    verified_at: str | None,
    now: datetime,
) -> tuple[bool, str | None, tuple[str, ...]]:
    if not encrypted_access_token or not user.oidc_sub:
        return True, oidc_username, groups
    if verified_at:
        try:
            if (now - parse_iso(verified_at)).total_seconds() < USERINFO_REVERIFY_SECONDS:
                return True, oidc_username, groups
        except ValueError:
            pass
    if token_expires_at:
        try:
            if now + timedelta(seconds=60) >= parse_iso(token_expires_at):
                return True, oidc_username, groups
        except ValueError:
            return True, oidc_username, groups

    access_token = decrypt_session_token(cfg.secret_key, encrypted_access_token)
    if not access_token:
        return True, oidc_username, groups

    try:
        meta = discover_provider(cfg.oidc_issuer)
        if not meta.userinfo_endpoint:
            conn.execute("UPDATE sessions SET oidc_verified_at = ? WHERE id = ?", (iso(now), sid))
            return True, oidc_username, groups
        info = fetch_userinfo(meta.userinfo_endpoint, access_token, expected_sub=user.oidc_sub)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {401, 403}:
            emit("oidc_session_revoked", user=user.username, reason=f"userinfo_http_{exc.response.status_code}")
            return False, oidc_username, groups
        conn.execute("UPDATE sessions SET oidc_verified_at = ? WHERE id = ?", (iso(now), sid))
        return True, oidc_username, groups
    except httpx.RequestError:
        conn.execute("UPDATE sessions SET oidc_verified_at = ? WHERE id = ?", (iso(now), sid))
        return True, oidc_username, groups
    except OidcError:
        emit("oidc_session_revoked", user=user.username, reason="userinfo_invalid")
        return False, oidc_username, groups

    fresh_username = _clean_claim(info.get("preferred_username"), 64) or oidc_username
    fresh_groups = _extract_groups(info) if "groups" in info else groups
    conn.execute(
        "UPDATE sessions SET oidc_username = ?, oidc_groups_json = ?, oidc_verified_at = ? WHERE id = ?",
        (fresh_username, json.dumps(list(fresh_groups), ensure_ascii=False), iso(now), sid),
    )
    fresh_display = fresh_username or _clean_claim(info.get("name"), 160)
    if fresh_display and fresh_display != user.display_name:
        conn.execute("UPDATE users SET display_name = ? WHERE id = ?", (fresh_display, user.id))
    return True, fresh_username, fresh_groups


def load_session_user(
    conn,
    token: str | None,
    *,
    cfg: Config | None = None,
    reverify_oidc: bool = True,
) -> User | None:
    if not token:
        return None
    sid = hash_session_token(token)
    row = conn.execute(
        """
        SELECT
            s.expires_at AS expires_at,
            s.auth_method AS session_auth_method,
            s.oidc_username AS session_oidc_username,
            s.oidc_groups_json AS session_oidc_groups_json,
            s.oidc_access_token_encrypted AS session_oidc_access_token,
            s.oidc_token_expires_at AS session_oidc_token_expires_at,
            s.oidc_verified_at AS session_oidc_verified_at,
            u.*
        FROM sessions s JOIN users u ON u.id = s.user_id
        WHERE s.id = ?
        """,
        (sid,),
    ).fetchone()
    if row is None:
        return None
    now = _utcnow()
    expires = datetime.strptime(row["expires_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    if expires < now:
        conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
        return None

    user = user_from_row(row)
    auth_method = str(row["session_auth_method"] or "local")
    groups = _parse_groups_json(row["session_oidc_groups_json"])
    oidc_username = row["session_oidc_username"]

    if cfg is not None:
        if auth_method == "local":
            if user.auth_provider != "local" or not cfg.local_auth_enabled:
                return None
        elif auth_method == "oidc":
            if (
                not cfg.oidc_enabled
                or user.auth_provider != "oidc"
                or not user.oidc_sub
                or (user.oidc_issuer or "").rstrip("/") != cfg.oidc_issuer.rstrip("/")
            ):
                conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
                return None
            if reverify_oidc:
                valid, oidc_username, groups = _maybe_reverify_oidc_session(
                    cfg,
                    conn,
                    sid,
                    user,
                    oidc_username=oidc_username,
                    groups=groups,
                    encrypted_access_token=row["session_oidc_access_token"],
                    token_expires_at=row["session_oidc_token_expires_at"],
                    verified_at=row["session_oidc_verified_at"],
                    now=now,
                )
                if not valid:
                    conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
                    return None
            if not is_oidc_admin(
                cfg,
                sub=user.oidc_sub,
                preferred_username=oidc_username,
                groups=groups,
            ):
                emit("oidc_session_revoked", user=user.username, reason="allowlist_mismatch")
                conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
                return None
        else:
            conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
            return None

    conn.execute("UPDATE sessions SET last_seen_at = ? WHERE id = ?", (iso(now), sid))
    return replace(
        user,
        session_auth_method=auth_method,
        session_oidc_username=oidc_username,
        oidc_groups=groups,
    )


def delete_session(conn, token: str | None) -> None:
    if not token:
        return
    conn.execute("DELETE FROM sessions WHERE id = ?", (hash_session_token(token),))


def delete_user_sessions(conn, user_id: int) -> None:
    conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def delete_sessions_by_method(conn, auth_method: str) -> None:
    conn.execute("DELETE FROM sessions WHERE auth_method = ?", (auth_method,))


def change_password(conn, user: User, new_password: str) -> None:
    if user.auth_provider != "local":
        raise ValueError("OIDC accounts do not have local passwords")
    conn.execute(
        "UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ? AND auth_provider = 'local'",
        (hash_password(new_password), user.id),
    )
    delete_user_sessions(conn, user.id)


def authenticate(conn, username: str, password: str) -> User | None:
    user = get_user_by_username(conn, username)
    if user is None or user.auth_provider != "local":
        verify_password(dummy_hash(), password)
        return None
    if not verify_password(user.password_hash, password):
        return None
    return user
