"""Password-protected admin UI. Mutating routes require a session."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlencode

import httpx
from fastapi import APIRouter, Depends, Form, Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from prvaptmirror.auth import (
    SESSION_COOKIE,
    authenticate,
    change_password,
    create_oidc_session,
    create_session,
    delete_session,
    delete_sessions_by_method,
    load_session_user,
    upsert_oidc_user,
)
from prvaptmirror.config import Config
from prvaptmirror.oidc import (
    FLOW_COOKIE,
    FLOW_TTL_SECONDS,
    OidcConfigError,
    OidcError,
    build_authorization_request,
    build_end_session_url,
    decode_flow_cookie,
    discover_provider,
    encode_flow_cookie,
    encrypt_oidc_secret,
    exchange_code_for_identity,
    is_oidc_admin,
    normalize_oidc_issuer,
    probe_oidc_provider,
    safe_admin_next,
)
from prvaptmirror.csrf import (
    COOKIE as CSRF_COOKIE,
    FORM_FIELD,
    issue_anon_token,
    origin_allowed,
    session_token,
    set_csrf_cookie,
    verify_csrf,
)
from prvaptmirror.db import (
    connect,
    get_package,
    get_setting,
    last_publish_row,
    package_architectures,
    package_inventory,
    package_page,
    set_setting,
    transaction,
)
from prvaptmirror.debparse import DebParseError, parse_deb
from prvaptmirror.events import emit
from prvaptmirror.indexer import package_index_architectures
from prvaptmirror.models import SourceRow, User
from prvaptmirror.publish import (
    delete_commit,
    delete_many_commit,
    finish_retention,
    publish,
    publish_lock,
    publish_unlocked,
    upload_commit,
)
from prvaptmirror.ratelimit import client_ip, cookie_secure_flag, is_locked, record_attempt
from prvaptmirror.snippets import deb822_snippet, oneline_snippet
from prvaptmirror.storage import DiskFullError, disk_preflight, write_incoming_stream
from prvaptmirror.uploads import bounded_upload_form
from prvaptmirror.sources import (
    DEFAULT_ASSET_PATTERN,
    SourceValidationError,
    create_source,
    decrypt_token,
    delete_source,
    get_source,
    list_sources,
    queue_source,
    source_artifacts,
    source_runs,
    update_source,
)
from prvaptmirror.settings import (
    SettingsValidationError,
    SETTINGS_PENDING_KEY,
    app_setting_values,
    config_from_app_values,
    load_app_config,
    repository_settings_changed,
    save_app_config,
    ui_setting_values,
)
from prvaptmirror.source_sync import preview_github_source, preview_http_directory, preview_package_patterns

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


@lru_cache(maxsize=16)
def _static_version(filename: str) -> str:
    path = STATIC_DIR / filename
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:8]
    except OSError:
        return "0"


templates.env.globals["static_v"] = _static_version


def _parse_page(raw: str | int | None) -> int:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return 1
    return max(1, value)


def humansize(num: object) -> str:
    """Format byte counts without rounding small nonempty files to zero."""
    try:
        n = int(num or 0)
    except (TypeError, ValueError):
        n = 0
    if n < 0:
        n = 0
    mb = 1024 * 1024
    gb = mb * 1024
    tb = gb * 1024
    if n >= tb:
        return f"{n / tb:.2f} TB"
    if n >= gb:
        return f"{n / gb:.2f} GB"
    if n >= mb:
        return f"{n / mb:.2f} MB"
    if n >= 1024:
        return f"{n / 1024:.2f} KB"
    return f"{n} B"


templates.env.filters["humansize"] = humansize

STATUS_LABELS = {
    "active": "有效",
    "pending_delete": "删除中",
    "missing": "缺失",
    "success": "成功",
    "failed": "失败",
    "error": "失败",
    "running": "进行中",
    "queued": "等待同步",
    "never": "尚未检查",
    "pending": "等待处理",
    "imported": "已导入",
    "skipped": "已跳过",
    "rejected": "已拒绝",
    "conflict": "冲突",
}


def status_label(value: object) -> str:
    text = str(value or "")
    return STATUS_LABELS.get(text, text)


templates.env.filters["status_label"] = status_label

router = APIRouter()


def _cfg(request: Request) -> Config:
    return request.state.cfg


def _csrf_expected(request: Request, user: User | None) -> str:
    cfg = _cfg(request)
    if user is not None:
        token = request.cookies.get(SESSION_COOKIE, "")
        from prvaptmirror.auth import hash_session_token

        return session_token(cfg.secret_key, hash_session_token(token))
    existing = request.cookies.get(CSRF_COOKIE)
    return existing or ""


def _attach_csrf(request: Request, response: Response, user: User | None) -> str:
    cfg = _cfg(request)
    secure = cookie_secure_flag(request, cfg)
    if user is not None:
        token = _csrf_expected(request, user)
        set_csrf_cookie(response, token, secure=secure, max_age=cfg.session_days * 86400)
        return token
    token = request.cookies.get(CSRF_COOKIE) or issue_anon_token()
    set_csrf_cookie(response, token, secure=secure, max_age=86400)
    return token


def _set_session_cookie(request: Request, response: Response, token: str) -> None:
    cfg = _cfg(request)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=cfg.session_days * 86400,
        httponly=True,
        samesite="lax",
        path="/admin",
        secure=cookie_secure_flag(request, cfg),
    )


def _set_flow_cookie(request: Request, response: Response, value: str) -> None:
    cfg = _cfg(request)
    response.set_cookie(
        FLOW_COOKIE,
        value,
        max_age=FLOW_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        path="/admin",
        secure=cookie_secure_flag(request, cfg),
    )


def _clear_flow_cookie(response: Response) -> None:
    response.delete_cookie(FLOW_COOKIE, path="/admin")


def current_user(request: Request) -> User | None:
    cfg = _cfg(request)
    conn = connect(cfg)
    try:
        if cfg.insecure_no_auth:
            row = conn.execute(
                "SELECT * FROM users WHERE auth_provider = 'local' ORDER BY id LIMIT 1"
            ).fetchone()
            if row is None:
                row = conn.execute("SELECT * FROM users ORDER BY id LIMIT 1").fetchone()
            if row:
                from prvaptmirror.db import user_from_row

                return user_from_row(row)
        return load_session_user(conn, request.cookies.get(SESSION_COOKIE), cfg=cfg)
    finally:
        conn.close()


def require_user(request: Request) -> User:
    user = current_user(request)
    if user is None:
        raise _login_redirect(request)
    return user


class LoginRedirect(Exception):
    def __init__(self, location: str) -> None:
        self.location = location


def _login_redirect(request: Request) -> LoginRedirect:
    return LoginRedirect("/admin/login")


def _flash_ctx(
    request: Request,
    user: User | None,
    csrf: str,
    extra: dict | None = None,
) -> dict:
    ctx = {"request": request, "user": user, "csrf_token": csrf, "form_field": FORM_FIELD}
    if extra:
        ctx.update(extra)
    return ctx


def _login_page_response(
    request: Request,
    *,
    csrf_token_value: str | None = None,
    error: str | None = None,
    notice: str | None = None,
    status_code: int = 200,
    expand_local: bool = False,
) -> Response:
    cfg = _cfg(request)
    next_path = safe_admin_next(request.query_params.get("next"))
    oidc_login_url = "/admin/oidc/login"
    if next_path != "/admin/":
        oidc_login_url += "?" + urlencode({"next": next_path})
    token = csrf_token_value or request.cookies.get(CSRF_COOKIE) or issue_anon_token()
    response = templates.TemplateResponse(
        request,
        "login.html",
        _flash_ctx(
            request,
            None,
            token,
            {
                "auth_mode": cfg.auth_mode,
                "oidc_enabled": cfg.oidc_enabled,
                "local_auth_enabled": cfg.local_auth_enabled,
                "oidc_login_url": oidc_login_url,
                "oidc_logout_url": build_end_session_url(cfg) if notice else None,
                "next_path": next_path,
                "error": error,
                "notice": notice,
                "expand_local": expand_local,
            },
        ),
        status_code=status_code,
    )
    _attach_csrf(request, response, None)
    set_csrf_cookie(
        response,
        token,
        secure=cookie_secure_flag(request, cfg),
        max_age=86400,
    )
    return response


@router.api_route("/login", methods=["GET", "HEAD"], response_class=HTMLResponse)
def login_get(request: Request):
    if current_user(request):
        return RedirectResponse("/admin/", status_code=303)
    cfg = _cfg(request)
    logged_out = request.query_params.get("logged_out") == "1"
    manual = request.query_params.get("manual") == "1"
    err_param = request.query_params.get("err", "").strip()
    user_agent = (request.headers.get("user-agent") or "").strip()
    is_ypage_probe = user_agent.startswith("YPAGE/")
    if (
        cfg.auth_mode == "ypass_only"
        and request.method == "GET"
        and not logged_out
        and not manual
        and not err_param
        and not is_ypage_probe
    ):
        next_path = safe_admin_next(request.query_params.get("next"))
        dest = "/admin/oidc/login"
        if next_path != "/admin/":
            dest += "?" + urlencode({"next": next_path})
        return RedirectResponse(dest, status_code=303)
    error = "当前账号没有后台访问权限或已被撤销。" if err_param == "forbidden" else None
    notice = "已退出当前后台会话。" if logged_out else None
    return _login_page_response(request, error=error, notice=notice)


@router.post("/login")
async def login_post(
    request: Request,
    username: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
    next_path: Annotated[str, Form()] = "",
):
    cfg = _cfg(request)
    expected = request.cookies.get(CSRF_COOKIE, "")
    if not verify_csrf(request, cfg, csrf_token, expected):
        return _login_page_response(
            request,
            csrf_token_value=expected,
            error="CSRF 校验失败，请刷新后重试",
            status_code=400,
            expand_local=True,
        )
    if not cfg.local_auth_enabled:
        emit("login_fail", reason="local_auth_disabled", ip=client_ip(request, cfg))
        return _login_page_response(
            request,
            csrf_token_value=expected,
            error="当前已启用仅 YPASS 登录，网页本地密码登录已关闭",
            status_code=403,
        )
    conn = connect(cfg)
    try:
        ip = client_ip(request, cfg)
        if is_locked(conn, ip):
            emit("login_fail", reason="rate_limit", ip=ip)
            return _login_page_response(
                request,
                csrf_token_value=expected,
                error="登录失败次数过多，请 15 分钟后再试",
                status_code=429,
                expand_local=True,
            )
        user = authenticate(conn, username.strip(), password)
        if user is None:
            record_attempt(conn, ip, username.strip(), False)
            emit("login_fail", reason="bad_credentials", ip=ip)
            return _login_page_response(
                request,
                csrf_token_value=expected,
                error="用户名或密码错误",
                status_code=401,
                expand_local=True,
            )
        record_attempt(conn, ip, username.strip(), True)
        token = create_session(
            conn,
            user,
            days=cfg.session_days,
            ip=ip,
            user_agent=request.headers.get("user-agent"),
        )
        emit("login_ok", user=user.username, ip=ip)
        dest = "/admin/password" if user.must_change_password else safe_admin_next(next_path)
        response = RedirectResponse(dest, status_code=303)
        _set_session_cookie(request, response, token)
        _attach_csrf(request, response, user)
        # session csrf uses the new cookie; set expected from new token
        from prvaptmirror.auth import hash_session_token
        from prvaptmirror.csrf import session_token as st

        set_csrf_cookie(
            response,
            st(cfg.secret_key, hash_session_token(token)),
            secure=cookie_secure_flag(request, cfg),
            max_age=cfg.session_days * 86400,
        )
        return response
    finally:
        conn.close()


@router.get("/oidc/login")
async def oidc_login(request: Request):
    cfg = _cfg(request)
    if not cfg.oidc_enabled:
        return RedirectResponse("/admin/login", status_code=303)
    next_path = safe_admin_next(request.query_params.get("next"))
    prompt = "login" if request.query_params.get("prompt") == "login" else None
    if prompt is None and current_user(request) is not None:
        return RedirectResponse(next_path, status_code=303)
    try:
        metadata = await asyncio.to_thread(discover_provider, cfg.oidc_issuer)
        auth_url, flow = build_authorization_request(
            cfg,
            metadata,
            next_path=next_path,
            prompt=prompt,
        )
    except (OidcError, OidcConfigError) as exc:
        emit("oidc_login_fail", reason="discovery_error", error=str(exc), ip=client_ip(request, cfg))
        return _login_page_response(
            request,
            error=f"无法发起 YPASS 单点登录：{exc}",
            status_code=502,
        )
    response = RedirectResponse(auth_url, status_code=303)
    _set_flow_cookie(request, response, encode_flow_cookie(cfg.secret_key, flow))
    return response


@router.get("/oidc/callback", response_class=HTMLResponse)
async def oidc_callback(request: Request):
    cfg = _cfg(request)
    if not cfg.oidc_enabled:
        response = RedirectResponse("/admin/login", status_code=303)
        _clear_flow_cookie(response)
        return response

    ip = client_ip(request, cfg)
    idp_error = (request.query_params.get("error") or "").strip()
    if idp_error:
        emit("oidc_login_fail", reason=f"idp_{idp_error[:64]}", ip=ip)
        message = "YPASS 授权已被取消或拒绝" if idp_error == "access_denied" else f"YPASS 登录未完成（{idp_error[:64]}）"
        response = _login_page_response(request, error=message, status_code=400)
        _clear_flow_cookie(response)
        return response

    flow = decode_flow_cookie(cfg.secret_key, request.cookies.get(FLOW_COOKIE))
    code = (request.query_params.get("code") or "").strip()
    state = (request.query_params.get("state") or "").strip()
    if (
        flow is None
        or not code
        or not state
        or flow.issuer.rstrip("/") != cfg.oidc_issuer.rstrip("/")
        or flow.client_id != cfg.oidc_client_id
        or not hmac.compare_digest(flow.state, state)
    ):
        emit("oidc_login_fail", reason="invalid_flow_state", ip=ip)
        response = _login_page_response(
            request,
            error="单点登录状态已过期或校验失败，请重新发起登录",
            status_code=400,
        )
        _clear_flow_cookie(response)
        return response

    try:
        identity = await asyncio.to_thread(
            exchange_code_for_identity,
            cfg,
            code=code,
            flow=flow,
        )
    except (OidcError, OidcConfigError) as exc:
        emit("oidc_login_fail", reason="exchange_failed", error=str(exc), ip=ip)
        response = _login_page_response(request, error=str(exc), status_code=401)
        _clear_flow_cookie(response)
        return response

    if not is_oidc_admin(
        cfg,
        sub=identity.sub,
        preferred_username=identity.preferred_username,
        groups=identity.groups,
    ):
        emit(
            "oidc_access_denied",
            sub=identity.sub,
            username=identity.preferred_username or "",
            groups=list(identity.groups),
            ip=ip,
        )
        anon_csrf = request.cookies.get(CSRF_COOKIE) or issue_anon_token()
        response = templates.TemplateResponse(
            request,
            "forbidden.html",
            _flash_ctx(
                request,
                None,
                anon_csrf,
                {
                    "identity_name": identity.display_name,
                    "identity_username": identity.preferred_username,
                    "identity_sub": identity.sub,
                    "identity_groups": identity.groups,
                    "oidc_logout_url": build_end_session_url(cfg),
                    "switch_account_url": "/admin/oidc/login?prompt=login",
                    "local_auth_enabled": cfg.local_auth_enabled,
                },
            ),
            status_code=403,
        )
        _clear_flow_cookie(response)
        response.delete_cookie(SESSION_COOKIE, path="/admin")
        _attach_csrf(request, response, None)
        return response

    user_agent = request.headers.get("user-agent")

    def persist_login() -> tuple[User, str]:
        conn = connect(cfg)
        try:
            with transaction(conn):
                oidc_user = upsert_oidc_user(
                    conn,
                    issuer=identity.issuer,
                    sub=identity.sub,
                    preferred_username=identity.preferred_username,
                    display_name=identity.display_name,
                )
                sess_token = create_oidc_session(
                    cfg,
                    conn,
                    oidc_user,
                    identity=identity,
                    ip=ip,
                    user_agent=user_agent,
                )
                return oidc_user, sess_token
        finally:
            conn.close()

    user, session_tok = await run_in_threadpool(persist_login)
    emit("oidc_login_ok", user=user.username, sub=identity.sub, ip=ip)
    response = RedirectResponse(flow.next_path or "/admin/", status_code=303)
    _clear_flow_cookie(response)
    _set_session_cookie(request, response, session_tok)
    from prvaptmirror.auth import hash_session_token
    from prvaptmirror.csrf import session_token as st

    set_csrf_cookie(
        response,
        st(cfg.secret_key, hash_session_token(session_tok)),
        secure=cookie_secure_flag(request, cfg),
        max_age=cfg.session_days * 86400,
    )
    return response


@router.post("/logout")
async def logout(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
):
    cfg = _cfg(request)
    user = current_user(request)
    expected = _csrf_expected(request, user)
    if not verify_csrf(request, cfg, csrf_token, expected):
        return RedirectResponse("/admin/login", status_code=303)
    conn = connect(cfg)
    try:
        delete_session(conn, request.cookies.get(SESSION_COOKIE))
    finally:
        conn.close()
    dest = "/admin/login?logged_out=1" if cfg.oidc_enabled else "/admin/login"
    response = RedirectResponse(dest, status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/admin")
    _clear_flow_cookie(response)
    return response


def _need_user(request: Request) -> User | RedirectResponse:
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    return user


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    if user.must_change_password:
        return RedirectResponse("/admin/password", status_code=303)
    cfg = _cfg(request)
    conn = connect(cfg)
    try:
        conn.execute("BEGIN")
        inventory = package_inventory(conn)
        last = last_publish_row(conn)
        fpr = get_setting(conn, "gpg_fingerprint") or ""
        pending = (
            get_setting(conn, "publish_dirty", "0") == "1"
            or get_setting(conn, SETTINGS_PENDING_KEY, "0") == "1"
        )
    finally:
        conn.close()
    counts = {"total": 0, "active": 0, "pending_delete": 0, "missing": 0, "bytes": 0}
    skipped = {}
    for row in inventory:
        state, arch, count = row["state"], row["architecture"], row["count"]
        counts["total"] += count
        if state in ("active", "pending_delete", "missing"):
            counts[state] += count
        if state == "active":
            counts["bytes"] += row["bytes"]
            if not package_index_architectures(arch, cfg.architectures):
                skipped[arch] = count
    has_index = bool(fpr) and (cfg.dists_dir / cfg.suite / "InRelease").is_file()
    disk = os.statvfs(cfg.data_dir)
    free = disk.f_bavail * disk.f_frsize
    response = templates.TemplateResponse(
        request,
        "dashboard.html",
        _flash_ctx(
            request,
            user,
            _csrf_expected(request, user),
            {
                "counts": counts,
                "skipped": skipped,
                "last": last,
                "fingerprint": fpr,
                "pending": pending,
                "has_index": has_index,
                "disk_free": free,
            },
        ),
    )
    _attach_csrf(request, response, user)
    return response


@router.get("/setup", response_class=HTMLResponse)
def setup(request: Request):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    cfg = _cfg(request)
    response = templates.TemplateResponse(
        request,
        "setup.html",
        _flash_ctx(
            request,
            user,
            _csrf_expected(request, user),
            {
                "deb822": deb822_snippet(cfg),
                "oneline": oneline_snippet(cfg),
                "cfg": cfg,
            },
        ),
    )
    _attach_csrf(request, response, user)
    return response


def _settings_response(
    request: Request,
    user: User,
    values: dict[str, str],
    *,
    oidc_secret_configured: bool | None = None,
    error: str | None = None,
    status_code: int = 200,
):
    cfg = _cfg(request)
    safe_values = dict(values)
    safe_values.pop("oidc_client_secret_encrypted", None)
    safe_values.pop("oidc_client_secret", None)
    pub = (safe_values.get("public_url") or cfg.public_url).strip().rstrip("/")
    callback_url = f"{pub}/admin/oidc/callback" if pub else cfg.oidc_callback_url()
    secret_set = (
        bool(cfg.oidc_client_secret_encrypted)
        if oidc_secret_configured is None
        else oidc_secret_configured
    )
    response = templates.TemplateResponse(
        request,
        "settings.html",
        _flash_ctx(
            request,
            user,
            _csrf_expected(request, user),
            {
                "values": safe_values,
                "oidc_secret_configured": secret_set,
                "oidc_callback_url": callback_url,
                "error": error,
                "saved": request.query_params.get("saved") == "1",
            },
        ),
        status_code=status_code,
    )
    _attach_csrf(request, response, user)
    return response


def _source_values(source: SourceRow | None = None) -> dict[str, str]:
    if source is None:
        return {
            "name": "",
            "kind": "github_release",
            "location": "",
            "asset_pattern": DEFAULT_ASSET_PATTERN,
            "interval_minutes": "30",
            "release_limit": "1",
            "include_prereleases": "",
            "enabled": "yes",
        }
    return {
        "name": source.name,
        "kind": source.kind,
        "location": source.location,
        "asset_pattern": source.asset_pattern,
        "interval_minutes": str(source.interval_minutes),
        "release_limit": str(source.release_limit),
        "include_prereleases": "yes" if source.include_prereleases else "",
        "enabled": "yes" if source.enabled else "",
    }


def _source_form_response(
    request: Request,
    user: User,
    values: dict[str, str],
    *,
    source: SourceRow | None = None,
    error: str | None = None,
    status_code: int = 200,
):
    runtime = _source_runtime_context(request, source.id) if source else {}
    response = templates.TemplateResponse(
        request,
        "source_form.html",
        _flash_ctx(
            request,
            user,
            _csrf_expected(request, user),
            {
                **runtime,
                "source": runtime.get("source", source),
                "values": values,
                "token_configured": bool(source and source.token_encrypted),
                "error": error,
            },
        ),
        status_code=status_code,
    )
    _attach_csrf(request, response, user)
    return response


def _source_runtime_context(request: Request, source_id: int) -> dict:
    conn = connect(_cfg(request))
    try:
        conn.execute("BEGIN")
        source = get_source(conn, source_id)
        if source is None:
            return {}
        return {
            "source": source,
            "runs": source_runs(conn, source_id),
            "artifacts": source_artifacts(conn, source_id),
        }
    finally:
        conn.close()


def _source_runtime_response(request: Request, user: User, source_id: int, notice: str = ""):
    runtime = _source_runtime_context(request, source_id)
    if not runtime:
        return HTMLResponse("软件来源不存在。", status_code=404)
    response = templates.TemplateResponse(
        request,
        "source_runtime.html",
        _flash_ctx(request, user, _csrf_expected(request, user), {**runtime, "sync_notice": notice}),
        headers={"Cache-Control": "no-store"},
    )
    _attach_csrf(request, response, user)
    return response


@router.get("/sources/{source_id}/runtime", response_class=HTMLResponse)
def source_runtime(request: Request, source_id: int):
    user = current_user(request)
    if user is None or user.must_change_password:
        location = "/admin/login" if user is None else "/admin/password"
        if request.headers.get("HX-Request") == "true":
            return Response(status_code=204, headers={"HX-Redirect": location})
        return RedirectResponse(location, status_code=303)
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(f"/admin/sources/{source_id}", status_code=303)
    return _source_runtime_response(request, user, source_id)


@router.get("/sources", response_class=HTMLResponse)
def sources_list(request: Request):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    if user.must_change_password:
        return RedirectResponse("/admin/password", status_code=303)
    cfg = _cfg(request)
    conn = connect(cfg)
    try:
        rows = list_sources(conn)
    finally:
        conn.close()
    response = templates.TemplateResponse(
        request,
        "sources.html",
        _flash_ctx(
            request,
            user,
            _csrf_expected(request, user),
            {"sources": rows},
        ),
    )
    _attach_csrf(request, response, user)
    return response


@router.get("/sources/new", response_class=HTMLResponse)
def source_new(request: Request):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    if user.must_change_password:
        return RedirectResponse("/admin/password", status_code=303)
    return _source_form_response(request, user, _source_values())


@router.post("/sources")
async def source_create(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
    name: Annotated[str, Form()] = "",
    kind: Annotated[str, Form()] = "",
    location: Annotated[str, Form()] = "",
    asset_pattern: Annotated[str, Form()] = "",
    interval_minutes: Annotated[str, Form()] = "30",
    release_limit: Annotated[str, Form()] = "1",
    include_prereleases: Annotated[str, Form()] = "",
    enabled: Annotated[str, Form()] = "",
    token: Annotated[str, Form()] = "",
):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    cfg = _cfg(request)
    if not verify_csrf(request, cfg, csrf_token, _csrf_expected(request, user)):
        return HTMLResponse("CSRF 校验失败", status_code=403)
    if user.must_change_password:
        return RedirectResponse("/admin/password", status_code=303)
    values = {
        "name": name,
        "kind": kind,
        "location": location,
        "asset_pattern": asset_pattern,
        "interval_minutes": interval_minutes,
        "release_limit": release_limit,
        "include_prereleases": include_prereleases,
        "enabled": enabled,
    }
    conn = connect(cfg)
    try:
        try:
            source = create_source(cfg, conn, values, token)
        except SourceValidationError as exc:
            return _source_form_response(
                request, user, values, error=str(exc), status_code=400
            )
    finally:
        conn.close()
    request.app.state.source_scheduler.wake()
    return RedirectResponse(f"/admin/sources/{source.id}?created=1", status_code=303)


def _source_test_error(request: Request, message: str):
    return templates.TemplateResponse(
        request,
        "source_test_result.html",
        {"error": message, "preview": None},
    )


@router.post("/sources/test", response_class=HTMLResponse)
async def source_test(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
    source_id: Annotated[int, Form()] = 0,
    kind: Annotated[str, Form()] = "",
    location: Annotated[str, Form()] = "",
    asset_pattern: Annotated[str, Form()] = "",
    release_limit: Annotated[str, Form()] = "1",
    include_prereleases: Annotated[str, Form()] = "",
    token: Annotated[str, Form()] = "",
    clear_token: Annotated[str, Form()] = "",
):
    user = current_user(request)
    partial = request.headers.get("HX-Request") == "true"
    if user is None:
        if partial:
            return Response(status_code=204, headers={"HX-Redirect": "/admin/login"})
        return HTMLResponse("请先登录", status_code=401)
    cfg = _cfg(request)
    if not verify_csrf(request, cfg, csrf_token, _csrf_expected(request, user)):
        return HTMLResponse("CSRF 校验失败", status_code=403)
    if user.must_change_password:
        if partial:
            return Response(status_code=204, headers={"HX-Redirect": "/admin/password"})
        return HTMLResponse("请先修改初始密码", status_code=403)
    is_github = kind == "github_release"
    try:
        if is_github:
            test_token = token.strip()
            if not test_token and source_id > 0 and clear_token != "yes":
                conn = connect(cfg)
                try:
                    saved_source = get_source(conn, source_id)
                    if saved_source is not None:
                        test_token = decrypt_token(cfg, saved_source.token_encrypted) or ""
                finally:
                    conn.close()
            preview = await asyncio.to_thread(
                preview_github_source,
                location,
                asset_pattern,
                release_limit,
                include_prereleases=include_prereleases == "yes",
                token=test_token,
            )
        elif kind == "direct_url" and location.strip().endswith("/"):
            preview = await asyncio.to_thread(
                preview_http_directory,
                location,
                asset_pattern,
            )
        elif kind == "direct_url":
            return _source_test_error(request, "单个固定 .deb 地址无需目录匹配测试。")
        else:
            return _source_test_error(request, "不支持的软件来源类型。")
    except SourceValidationError as exc:
        return _source_test_error(request, str(exc))
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if not is_github:
            message = f"HTTP 目录返回 {status}，请检查地址和访问权限。"
        elif status == 401:
            message = "GitHub 拒绝了凭据，请检查 Token。"
        elif status == 403:
            message = "GitHub 拒绝了请求，可能已达到 API 限额或 Token 权限不足。"
        elif status == 404:
            message = "找不到 GitHub 仓库；请检查地址，私有仓库还需要有效 Token。"
        else:
            message = f"GitHub API 返回 HTTP {status}。"
        return _source_test_error(request, message)
    except httpx.TimeoutException:
        return _source_test_error(request, "连接远端超时，请稍后重试。")
    except httpx.RequestError as exc:
        return _source_test_error(request, f"连接远端失败：{str(exc)[:300]}")
    except (RuntimeError, ValueError) as exc:
        return _source_test_error(request, str(exc)[:500])
    return templates.TemplateResponse(
        request,
        "source_test_result.html",
        {"error": None, "preview": preview, "package_patterns": preview_package_patterns(preview)},
    )


@router.get("/sources/{source_id}", response_class=HTMLResponse)
def source_edit(request: Request, source_id: int):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    if user.must_change_password:
        return RedirectResponse("/admin/password", status_code=303)
    cfg = _cfg(request)
    conn = connect(cfg)
    try:
        source = get_source(conn, source_id)
    finally:
        conn.close()
    if source is None:
        return HTMLResponse("not found", status_code=404)
    return _source_form_response(request, user, _source_values(source), source=source)


@router.post("/sources/{source_id}")
async def source_update(
    request: Request,
    source_id: int,
    csrf_token: Annotated[str, Form()] = "",
    name: Annotated[str, Form()] = "",
    kind: Annotated[str, Form()] = "",
    location: Annotated[str, Form()] = "",
    asset_pattern: Annotated[str, Form()] = "",
    interval_minutes: Annotated[str, Form()] = "30",
    release_limit: Annotated[str, Form()] = "1",
    include_prereleases: Annotated[str, Form()] = "",
    enabled: Annotated[str, Form()] = "",
    token: Annotated[str, Form()] = "",
    clear_token: Annotated[str, Form()] = "",
):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    cfg = _cfg(request)
    if not verify_csrf(request, cfg, csrf_token, _csrf_expected(request, user)):
        return HTMLResponse("CSRF 校验失败", status_code=403)
    if user.must_change_password:
        return RedirectResponse("/admin/password", status_code=303)
    values = {
        "name": name,
        "kind": kind,
        "location": location,
        "asset_pattern": asset_pattern,
        "interval_minutes": interval_minutes,
        "release_limit": release_limit,
        "include_prereleases": include_prereleases,
        "enabled": enabled,
    }
    conn = connect(cfg)
    try:
        existing = get_source(conn, source_id)
        if existing is None:
            return HTMLResponse("not found", status_code=404)
        try:
            source = update_source(
                cfg,
                conn,
                source_id,
                values,
                token=token,
                clear_token=clear_token == "yes",
            )
        except SourceValidationError as exc:
            return _source_form_response(
                request,
                user,
                values,
                source=existing,
                error=str(exc),
                status_code=400,
            )
    finally:
        conn.close()
    request.app.state.source_scheduler.wake()
    return RedirectResponse(f"/admin/sources/{source.id}?saved=1", status_code=303)


@router.post("/sources/{source_id}/sync")
async def source_sync_now(
    request: Request,
    source_id: int,
    csrf_token: Annotated[str, Form()] = "",
):
    user = current_user(request)
    partial = request.headers.get("HX-Request") == "true"
    if user is None or user.must_change_password:
        location = "/admin/login" if user is None else "/admin/password"
        if partial:
            return Response(status_code=204, headers={"HX-Redirect": location})
        return RedirectResponse(location, status_code=303)
    cfg = _cfg(request)
    if not verify_csrf(request, cfg, csrf_token, _csrf_expected(request, user)):
        return HTMLResponse("CSRF 校验失败", status_code=403)
    conn = connect(cfg)
    try:
        queued = queue_source(conn, source_id)
    finally:
        conn.close()
    if queued:
        request.app.state.source_scheduler.wake()
    if partial:
        return _source_runtime_response(request, user, source_id, "queued" if queued else "unavailable")
    query = "queued=1" if queued else "err=disabled"
    return RedirectResponse(f"/admin/sources/{source_id}?{query}", status_code=303)


@router.post("/sources/{source_id}/delete")
async def source_delete(
    request: Request,
    source_id: int,
    csrf_token: Annotated[str, Form()] = "",
):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    cfg = _cfg(request)
    if not verify_csrf(request, cfg, csrf_token, _csrf_expected(request, user)):
        return HTMLResponse("CSRF 校验失败", status_code=403)
    if user.must_change_password:
        return RedirectResponse("/admin/password", status_code=303)
    conn = connect(cfg)
    try:
        source = get_source(conn, source_id)
        if source is None:
            return HTMLResponse("not found", status_code=404)
        if source.last_status == "running":
            return RedirectResponse(f"/admin/sources/{source_id}?err=running", status_code=303)
        delete_source(conn, source_id)
    finally:
        conn.close()
    return RedirectResponse("/admin/sources?deleted=1", status_code=303)


@router.get("/settings", response_class=HTMLResponse)
def settings_get(request: Request):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    if user.must_change_password:
        return RedirectResponse("/admin/password", status_code=303)
    cfg = _cfg(request)
    return _settings_response(
        request,
        user,
        ui_setting_values(cfg),
        oidc_secret_configured=bool(cfg.oidc_client_secret_encrypted),
    )


@router.post("/settings/oidc/test", response_class=HTMLResponse)
async def settings_oidc_test(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
    oidc_issuer: Annotated[str, Form()] = "",
    public_url: Annotated[str, Form()] = "",
):
    user = current_user(request)
    partial = request.headers.get("HX-Request") == "true"
    if user is None:
        if partial:
            return Response(status_code=204, headers={"HX-Redirect": "/admin/login"})
        return HTMLResponse("请先登录", status_code=401)
    cfg = _cfg(request)
    if not verify_csrf(request, cfg, csrf_token, _csrf_expected(request, user)):
        return HTMLResponse("CSRF 校验失败", status_code=403)
    if user.must_change_password:
        if partial:
            return Response(status_code=204, headers={"HX-Redirect": "/admin/password"})
        return HTMLResponse("请先修改初始密码", status_code=403)

    effective_public_url = public_url.strip() or cfg.public_url
    try:
        normalized_issuer = normalize_oidc_issuer(oidc_issuer)
        if not normalized_issuer:
            raise OidcConfigError("请先填写 YPASS Issuer 地址")
        probe = await asyncio.to_thread(
            probe_oidc_provider,
            normalized_issuer,
            public_url=effective_public_url,
        )
    except (OidcConfigError, OidcError) as exc:
        return templates.TemplateResponse(
            request,
            "oidc_test_result.html",
            {"error": str(exc), "probe": None},
        )
    return templates.TemplateResponse(
        request,
        "oidc_test_result.html",
        {"error": None, "probe": probe},
    )


def _revoke_stale_auth_sessions(conn, before: Config, after: Config) -> None:
    if (
        not after.oidc_enabled
        or before.oidc_issuer != after.oidc_issuer
        or before.oidc_client_id != after.oidc_client_id
        or before.oidc_client_secret_encrypted != after.oidc_client_secret_encrypted
    ):
        delete_sessions_by_method(conn, "oidc")
    if not after.local_auth_enabled:
        delete_sessions_by_method(conn, "local")


class _SettingsPublishFailure(RuntimeError):
    pass


@router.post("/settings")
async def settings_post(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
    public_url: Annotated[str, Form()] = "",
    suite: Annotated[str, Form()] = "",
    codename: Annotated[str, Form()] = "",
    component: Annotated[str, Form()] = "",
    architectures: Annotated[str, Form()] = "",
    origin: Annotated[str, Form()] = "",
    label: Annotated[str, Form()] = "",
    max_upload_mb: Annotated[str, Form()] = "",
    max_upload_files: Annotated[str, Form()] = "",
    session_days: Annotated[str, Form()] = "",
    package_keep_versions: Annotated[str, Form()] = "",
    auth_mode: Annotated[str | None, Form()] = None,
    oidc_issuer: Annotated[str | None, Form()] = None,
    oidc_client_id: Annotated[str | None, Form()] = None,
    oidc_client_secret: Annotated[str, Form()] = "",
    clear_oidc_secret: Annotated[str, Form()] = "",
    oidc_admin_groups: Annotated[str | None, Form()] = None,
    oidc_admin_users: Annotated[str | None, Form()] = None,
    confirm_ypass_only: Annotated[str, Form()] = "",
    confirm_repository_change: Annotated[str, Form()] = "",
):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    current = _cfg(request)
    expected = _csrf_expected(request, user)
    if not verify_csrf(request, current, csrf_token, expected):
        return HTMLResponse("CSRF 校验失败", status_code=403)
    if user.must_change_password:
        return RedirectResponse("/admin/password", status_code=303)

    base = request.app.state.base_cfg
    if oidc_client_secret.strip():
        secret_enc = encrypt_oidc_secret(base.secret_key, oidc_client_secret.strip())
    elif clear_oidc_secret == "yes":
        secret_enc = ""
    else:
        secret_enc = current.oidc_client_secret_encrypted

    values = {
        "public_url": public_url,
        "suite": suite,
        "codename": codename,
        "component": component,
        "architectures": architectures,
        "origin": origin,
        "label": label,
        "max_upload_mb": max_upload_mb,
        "max_upload_files": max_upload_files,
        "session_days": session_days,
        "package_keep_versions": package_keep_versions or str(current.package_keep_versions),
        "auth_mode": current.auth_mode if auth_mode is None else auth_mode,
        "oidc_issuer": current.oidc_issuer if oidc_issuer is None else oidc_issuer,
        "oidc_client_id": current.oidc_client_id if oidc_client_id is None else oidc_client_id,
        "oidc_client_secret_encrypted": secret_enc,
        "oidc_admin_groups": ",".join(current.oidc_admin_groups) if oidc_admin_groups is None else oidc_admin_groups,
        "oidc_admin_users": ",".join(current.oidc_admin_users) if oidc_admin_users is None else oidc_admin_users,
    }
    secret_configured = bool(secret_enc)
    try:
        candidate = config_from_app_values(base, values)
    except (SettingsValidationError, RuntimeError) as exc:
        return _settings_response(
            request,
            user,
            values,
            oidc_secret_configured=secret_configured,
            error=str(exc),
            status_code=400,
        )

    if user.is_oidc and candidate.oidc_enabled:
        same_issuer = (user.oidc_issuer or "").rstrip("/") == candidate.oidc_issuer.rstrip("/")
        still_admin = is_oidc_admin(
            candidate,
            sub=user.oidc_sub,
            preferred_username=user.session_oidc_username,
            groups=user.oidc_groups,
        )
        if not same_issuer or not still_admin:
            return _settings_response(
                request,
                user,
                values,
                oidc_secret_configured=secret_configured,
                error="新的 YPASS 配置或权限白名单会将你当前登录的账号排除在管理员之外，请确保当前账号或所属用户组仍在允许列表中",
                status_code=400,
            )

    if (
        not user.is_oidc
        and candidate.auth_mode == "ypass_only"
        and current.auth_mode != "ypass_only"
        and confirm_ypass_only != "yes"
    ):
        return _settings_response(
            request,
            user,
            values,
            oidc_secret_configured=secret_configured,
            error="切换到「仅 YPASS 登录」会关闭网页本地密码入口，请勾选确认项后再保存（建议先在混合模式下验证一次 YPASS 登录）",
            status_code=400,
        )

    if repository_settings_changed(current, candidate) and confirm_repository_change != "yes":
        return _settings_response(
            request,
            user,
            values,
            oidc_secret_configured=secret_configured,
            error="仓库元数据发生变化，请勾选确认后再保存",
            status_code=400,
        )

    def work() -> str | None:
        conn = connect(base)
        try:
            before = load_app_config(base, conn)
            if (
                not repository_settings_changed(before, candidate)
                and before.package_keep_versions == candidate.package_keep_versions
            ):
                with transaction(conn):
                    save_app_config(conn, candidate)
                    _revoke_stale_auth_sessions(conn, before, candidate)
                return None

            with publish_lock(before):
                set_setting(conn, SETTINGS_PENDING_KEY, "1")
                try:
                    result = publish_unlocked(candidate, conn, retire_versions=False)
                    if not result.ok:
                        raise _SettingsPublishFailure(result.error or "索引重建失败")
                    with transaction(conn):
                        save_app_config(conn, candidate)
                        _revoke_stale_auth_sessions(conn, before, candidate)
                        set_setting(conn, SETTINGS_PENDING_KEY, "0")
                except Exception as exc:
                    try:
                        recovery = publish_unlocked(before, conn)
                    except Exception as recovery_exc:
                        return f"{exc}；旧配置索引恢复也失败：{recovery_exc}"
                    if not recovery.ok:
                        return f"{exc}；旧配置索引恢复也失败：{recovery.error}"
                    set_setting(conn, SETTINGS_PENDING_KEY, "0")
                    return f"{exc}；设置已回滚"
                finish_retention(candidate, conn)
            return None
        finally:
            conn.close()

    loop = asyncio.get_running_loop()
    error = await loop.run_in_executor(None, work)
    if error:
        return _settings_response(
            request,
            user,
            values,
            oidc_secret_configured=secret_configured,
            error=error,
            status_code=500,
        )
    request.app.state.cfg = candidate
    return RedirectResponse("/admin/settings?saved=1", status_code=303)


def _packages_response(
    request: Request,
    user: User,
    *,
    q: str = "",
    arch: str = "",
    state: str = "",
    page: int = 1,
    status_code: int = 200,
    upload_results: list[dict] | None = None,
    upload_error: str | None = None,
):
    cfg = _cfg(request)
    if state not in ("active", "missing", "pending_delete"):
        state = ""
    conn = connect(cfg)
    try:
        conn.execute("BEGIN")
        rows, total, page, pages = package_page(conn, q, arch, state, page, 50)
        architectures = dict.fromkeys((*cfg.architectures, *sorted(package_architectures(conn))))
    finally:
        conn.close()
    filters = {key: value for key, value in (("q", q), ("arch", arch), ("state", state)) if value}
    page_prefix = "/admin/packages?" + (urlencode(filters) + "&" if filters else "")
    response = templates.TemplateResponse(
        request,
        "packages.html",
        _flash_ctx(
            request,
            user,
            _csrf_expected(request, user),
            {
                "packages": rows,
                "q": q,
                "arch": arch,
                "state": state,
                "cfg": cfg,
                "architectures": architectures,
                "total": total,
                "page": page,
                "pages": pages,
                "page_prefix": page_prefix,
                "upload_results": upload_results,
                "upload_error": upload_error,
            },
        ),
        status_code=status_code,
    )
    _attach_csrf(request, response, user)
    return response


@router.get("/packages", response_class=HTMLResponse)
def packages_list(request: Request, q: str = "", arch: str = "", state: str = "", page: str = "1"):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    return _packages_response(request, user, q=q, arch=arch, state=state, page=_parse_page(page))


@router.post("/packages/delete")
async def delete_packages(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
    package_ids: Annotated[list[int], Form()] = [],
    q: Annotated[str, Form()] = "",
    arch: Annotated[str, Form()] = "",
    state: Annotated[str, Form()] = "",
    page: Annotated[str, Form()] = "1",
):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    if user.must_change_password:
        return RedirectResponse("/admin/password", status_code=303)
    cfg = _cfg(request)
    if not verify_csrf(request, cfg, csrf_token, _csrf_expected(request, user)):
        return HTMLResponse("CSRF 校验失败", status_code=403)
    page_num = _parse_page(page)
    filters = {key: value for key, value in (("q", q), ("arch", arch), ("state", state)) if value}
    if page_num > 1:
        filters["page"] = str(page_num)
    suffix = "&" + urlencode(filters) if filters else ""
    if not package_ids:
        return RedirectResponse(
            "/admin/packages?err=" + quote("请先选择要删除的软件包") + suffix, status_code=303
        )

    def work():
        conn = connect(cfg)
        try:
            return delete_many_commit(cfg, conn, package_ids)
        finally:
            conn.close()

    result = await run_in_threadpool(work)
    query = "deleted=1" if result.ok else "err=publish"
    return RedirectResponse(f"/admin/packages?{query}{suffix}", status_code=303)


@router.get("/packages/{package_id}", response_class=HTMLResponse)
def package_detail(request: Request, package_id: int):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    cfg = _cfg(request)
    conn = connect(cfg)
    try:
        row = get_package(conn, package_id)
    finally:
        conn.close()
    if row is None:
        return HTMLResponse("not found", status_code=404)
    control = json.loads(row.control_json)
    response = templates.TemplateResponse(
        request,
        "package_detail.html",
        _flash_ctx(
            request,
            user,
            _csrf_expected(request, user),
            {"pkg": row, "control": control},
        ),
    )
    _attach_csrf(request, response, user)
    return response


@router.post("/packages/upload")
async def upload_packages(request: Request):
    # No Form/File parameters: authentication must precede multipart parsing.
    user = await run_in_threadpool(current_user, request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    if user.must_change_password:
        return RedirectResponse("/admin/password", status_code=303)
    cfg = _cfg(request)
    if not origin_allowed(request, cfg):
        return HTMLResponse("CSRF 校验失败", status_code=403)
    incoming_paths: list[Path] = []
    items = []
    try:
        async with bounded_upload_form(request, limit=cfg.max_upload_bytes, max_files=cfg.max_upload_files) as form:
            token = form.get("csrf_token", "")
            if not isinstance(token, str) or not verify_csrf(request, cfg, token, _csrf_expected(request, user)):
                return HTMLResponse("CSRF 校验失败", status_code=403)
            uploads = [up for up in form.getlist("files") if isinstance(up, UploadFile) and up.filename]
            if not uploads:
                return RedirectResponse("/admin/packages?err=nofile", status_code=303)
            total = 0
            for up in uploads:
                name = up.filename
                if not name.lower().endswith(".deb"):
                    emit("upload_reject", reason="extension", filename=name)
                    return RedirectResponse("/admin/packages?err=notdeb", status_code=303)

                def prepare_file():
                    chunks = iter(lambda: up.file.read(1024 * 1024), b"")
                    path = write_incoming_stream(cfg, chunks, limit=cfg.max_upload_bytes - total)
                    try:
                        parsed = parse_deb(path, allowed_archs=cfg.architectures)
                    except BaseException:
                        path.unlink(missing_ok=True)
                        raise
                    return path, parsed

                try:
                    path, parsed = await run_in_threadpool(prepare_file)
                except DebParseError as exc:
                    emit("upload_reject", reason=str(exc), filename=name)
                    return RedirectResponse("/admin/packages?err=" + quote(str(exc), safe=""), status_code=303)
                except ValueError:
                    return await run_in_threadpool(
                        _packages_response, request, user, status_code=413, upload_error="上传超过大小限制。"
                    )
                incoming_paths.append(path)
                total += parsed.size
                items.append((parsed, path))

        def work():
            disk_preflight(cfg.repo_dir, total)
            conn = connect(cfg)
            try:
                return upload_commit(cfg, conn, items, user_id=user.id)
            finally:
                conn.close()

        results, pub = await run_in_threadpool(work)
        publish_failed = pub is not None and not pub.ok
        saved_count = sum(1 for result in results if result["ok"])
        if publish_failed and saved_count == len(results):
            return RedirectResponse("/admin/packages?err=upload_publish", status_code=303)
        if saved_count != len(results) or any(not row.get("indexed", True) for row in results):
            return await run_in_threadpool(
                _packages_response,
                request,
                user,
                status_code=200 if saved_count else 409,
                upload_results=results,
                upload_error="upload_publish" if publish_failed else None,
            )
        return RedirectResponse("/admin/packages?ok=1", status_code=303)
    except DiskFullError:
        return await run_in_threadpool(
            _packages_response, request, user, status_code=507, upload_error="磁盘空间不足。"
        )
    except HTTPException as exc:
        if exc.status_code == 413:
            return await run_in_threadpool(
                _packages_response, request, user, status_code=413, upload_error="上传超过大小限制。"
            )
        if exc.status_code == 400 and str(exc.detail).startswith("Too many files."):
            return RedirectResponse("/admin/packages?err=too_many", status_code=303)
        raise
    finally:
        for path in incoming_paths:
            path.unlink(missing_ok=True)


@router.get("/packages/{package_id}/download")
def download_package(request: Request, package_id: int):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    cfg = _cfg(request)
    conn = connect(cfg)
    try:
        row = get_package(conn, package_id)
    finally:
        conn.close()
    if row is None:
        return HTMLResponse("not found", status_code=404)
    blob = cfg.repo_dir / row.filename
    if not blob.is_file():
        return HTMLResponse("blob missing", status_code=404)
    filename = blob.name
    return FileResponse(
        blob,
        media_type="application/vnd.debian.binary-package",
        filename=filename,
    )


@router.post("/packages/{package_id}/delete")
async def delete_package(
    request: Request,
    package_id: int,
    csrf_token: Annotated[str, Form()] = "",
    confirm_name: Annotated[str, Form()] = "",
):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    if user.must_change_password:
        return RedirectResponse("/admin/password", status_code=303)
    cfg = _cfg(request)
    expected = _csrf_expected(request, user)
    if not verify_csrf(request, cfg, csrf_token, expected):
        return HTMLResponse("CSRF 校验失败", status_code=403)
    conn = connect(cfg)
    try:
        row = get_package(conn, package_id)
        if row is None:
            return HTMLResponse("not found", status_code=404)
        if confirm_name.strip() != row.name:
            return RedirectResponse(f"/admin/packages/{package_id}?err=confirm", status_code=303)

        def work():
            inner = connect(cfg)
            try:
                return delete_commit(cfg, inner, package_id)
            finally:
                inner.close()

        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, work)
        if not result.ok:
            return RedirectResponse("/admin/packages?err=publish", status_code=303)
        return RedirectResponse("/admin/packages?deleted=1", status_code=303)
    finally:
        conn.close()


@router.get("/password", response_class=HTMLResponse)
def password_get(request: Request):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    if user.is_oidc:
        return HTMLResponse("YPASS 单点登录账号不使用本地密码，请前往 YPAGE 管理密码。", status_code=403)
    response = templates.TemplateResponse(
        request,
        "password.html",
        _flash_ctx(request, user, _csrf_expected(request, user), {"forced": user.must_change_password}),
    )
    _attach_csrf(request, response, user)
    return response


@router.post("/password")
async def password_post(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
    new_password: Annotated[str, Form()] = "",
    new_password2: Annotated[str, Form()] = "",
):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    if user.is_oidc:
        return HTMLResponse("YPASS 单点登录账号不使用本地密码，请前往 YPAGE 管理密码。", status_code=403)
    cfg = _cfg(request)
    expected = _csrf_expected(request, user)
    if not verify_csrf(request, cfg, csrf_token, expected):
        return HTMLResponse("CSRF 校验失败", status_code=403)
    if len(new_password) < 8 or new_password != new_password2:
        response = templates.TemplateResponse(
            request,
            "password.html",
            _flash_ctx(
                request,
                user,
                expected,
                {"forced": user.must_change_password, "error": "两次输入须一致且至少 8 个字符"},
            ),
            status_code=400,
        )
        _attach_csrf(request, response, user)
        return response
    conn = connect(cfg)
    try:
        change_password(conn, user, new_password)
        bootstrap = cfg.bootstrap_path
        bootstrap.unlink(missing_ok=True)
        token = create_session(
            conn,
            user,
            days=cfg.session_days,
            ip=client_ip(request, cfg),
            user_agent=request.headers.get("user-agent"),
        )
    finally:
        conn.close()
    response = RedirectResponse("/admin/", status_code=303)
    _set_session_cookie(request, response, token)
    from prvaptmirror.auth import hash_session_token
    from prvaptmirror.csrf import session_token as st
    from prvaptmirror.csrf import set_csrf_cookie

    set_csrf_cookie(
        response,
        st(cfg.secret_key, hash_session_token(token)),
        secure=cookie_secure_flag(request, cfg),
        max_age=cfg.session_days * 86400,
    )
    return response


@router.post("/publish")
async def publish_now(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
):
    user = current_user(request)
    if user is None:
        return RedirectResponse("/admin/login", status_code=303)
    if user.must_change_password:
        return RedirectResponse("/admin/password", status_code=303)
    cfg = _cfg(request)
    expected = _csrf_expected(request, user)
    if not verify_csrf(request, cfg, csrf_token, expected):
        return HTMLResponse("CSRF 校验失败", status_code=403)

    def work():
        conn = connect(cfg)
        try:
            return publish(cfg, conn)
        finally:
            conn.close()

    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, work)
    return RedirectResponse("/admin/?ok=1" if result.ok else "/admin/?err=publish", status_code=303)
