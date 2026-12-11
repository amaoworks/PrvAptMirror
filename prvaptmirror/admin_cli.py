"""Recovery-only administrator commands."""

from __future__ import annotations

import argparse
import getpass

from prvaptmirror.auth import change_password, delete_sessions_by_method
from prvaptmirror.config import AUTH_MODES, load_config
from prvaptmirror.db import get_user_by_username, init_db, set_setting, transaction
from prvaptmirror.settings import SettingsValidationError, ensure_app_settings, load_app_config


def reset_password(cfg, username: str, password: str) -> None:
    if len(password) < 8:
        raise ValueError("password must contain at least 8 characters")
    conn = init_db(cfg)
    try:
        user = get_user_by_username(conn, username)
        if user is None:
            raise ValueError(f"administrator not found: {username}")
        change_password(conn, user, password)
        conn.execute("DELETE FROM login_attempts")
        cfg.bootstrap_path.unlink(missing_ok=True)
    finally:
        conn.close()


def set_auth_mode(cfg, mode: str) -> None:
    target = mode.strip().lower()
    if target not in AUTH_MODES:
        raise ValueError(f"auth mode must be one of: {', '.join(AUTH_MODES)}")
    conn = init_db(cfg)
    try:
        ensure_app_settings(conn, cfg)
        with transaction(conn):
            set_setting(conn, "app.auth_mode", target)
            if target != "local":
                try:
                    load_app_config(cfg, conn)
                except SettingsValidationError as exc:
                    raise ValueError(str(exc)) from exc
            if target == "local":
                delete_sessions_by_method(conn, "oidc")
            elif target == "ypass_only":
                delete_sessions_by_method(conn, "local")
    finally:
        conn.close()


def cli() -> None:
    parser = argparse.ArgumentParser(description="PrvAptMirror administrator recovery")
    subparsers = parser.add_subparsers(dest="command", required=True)
    reset = subparsers.add_parser("reset-password", help="reset an administrator password")
    reset.add_argument("--username", default="admin")

    mode_cmd = subparsers.add_parser(
        "auth-mode",
        help="switch authentication mode (e.g. recover local login when YPASS is unavailable)",
    )
    mode_cmd.add_argument("--mode", required=True, choices=AUTH_MODES)
    args = parser.parse_args()

    if args.command == "auth-mode":
        try:
            set_auth_mode(load_config(), args.mode)
        except ValueError as exc:
            parser.error(str(exc))
        print(f"Authentication mode set to {args.mode}.")
        return

    password = getpass.getpass("New password: ")
    confirmation = getpass.getpass("Confirm password: ")
    if password != confirmation:
        parser.error("passwords do not match")
    try:
        reset_password(load_config(), args.username, password)
    except ValueError as exc:
        parser.error(str(exc))
    print(f"Password reset for {args.username}; existing sessions were revoked.")
