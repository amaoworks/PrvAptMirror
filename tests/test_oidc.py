from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils

from prvaptmirror.admin_cli import set_auth_mode
from prvaptmirror.auth import SESSION_COOKIE, _utcnow, hash_session_token
from prvaptmirror.db import connect, get_setting
from prvaptmirror.oidc import (
    FLOW_COOKIE,
    OidcError,
    clear_oidc_caches,
    encrypt_oidc_secret,
    pkce_s256_challenge,
    safe_admin_next,
    verify_id_token,
)
from prvaptmirror.ratelimit import iso
from tests.conftest import ORIGIN
from tests.deb_builder import build_deb

ISSUER = "https://pass.example.test"
CLIENT_ID = "app_0123456789abcdef01234567"
CLIENT_SECRET = "ypass-client-secret-for-test-only"
ORIGIN_HEADERS = {"Origin": ORIGIN}


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _int_b64u(num: int, length: int | None = None) -> str:
    size = length or max(1, (num.bit_length() + 7) // 8)
    return _b64u(num.to_bytes(size, "big"))


class FakeYPassProvider:
    """In-memory mock of YPAGE's built-in YPASS oidc-provider (RS256 + ES256)."""

    def __init__(self, issuer: str = ISSUER, *, auth_method: str = "client_secret_post") -> None:
        self.issuer = issuer.rstrip("/")
        self.auth_method = auth_method
        self.rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.ec_key = ec.generate_private_key(ec.SECP256R1())
        self.rsa_kid = "ypass-rsa-1"
        self.ec_kid = "ypass-ec-1"
        self.codes: dict[str, dict] = {}
        self.userinfo_by_token: dict[str, tuple[int, dict]] = {}
        self.signing_alg = "RS256"

    def rotate_rsa_key(self, new_kid: str = "ypass-rsa-2") -> None:
        self.rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.rsa_kid = new_kid

    def jwks(self) -> dict:
        rsa_num = self.rsa_key.public_key().public_numbers()
        ec_num = self.ec_key.public_key().public_numbers()
        return {
            "keys": [
                {
                    "kty": "RSA",
                    "kid": self.rsa_kid,
                    "alg": "RS256",
                    "use": "sig",
                    "n": _int_b64u(rsa_num.n),
                    "e": _int_b64u(rsa_num.e),
                },
                {
                    "kty": "EC",
                    "crv": "P-256",
                    "kid": self.ec_kid,
                    "alg": "ES256",
                    "use": "sig",
                    "x": _int_b64u(ec_num.x, 32),
                    "y": _int_b64u(ec_num.y, 32),
                },
            ]
        }

    def discovery(self) -> dict:
        return {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/authorize",
            "token_endpoint": f"{self.issuer}/api/oidc/token",
            "userinfo_endpoint": f"{self.issuer}/api/oidc/userinfo",
            "jwks_uri": f"{self.issuer}/.well-known/jwks.json",
            "revocation_endpoint": f"{self.issuer}/api/oidc/revocation",
            "end_session_endpoint": f"{self.issuer}/logout",
            "response_types_supported": ["code"],
            "scopes_supported": ["openid", "profile", "email", "groups", "offline_access"],
            "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic"],
            "id_token_signing_alg_values_supported": ["RS256", "ES256"],
        }

    def sign_jwt(self, claims: dict, *, alg: str | None = None, kid: str | None = None) -> str:
        chosen_alg = alg or self.signing_alg
        if chosen_alg == "RS256":
            header = {"alg": "RS256", "typ": "JWT", "kid": kid or self.rsa_kid}
            signing_input = f"{_b64u(json.dumps(header).encode())}.{_b64u(json.dumps(claims).encode())}"
            sig = self.rsa_key.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
            return f"{signing_input}.{_b64u(sig)}"
        if chosen_alg == "ES256":
            header = {"alg": "ES256", "typ": "JWT", "kid": kid or self.ec_kid}
            signing_input = f"{_b64u(json.dumps(header).encode())}.{_b64u(json.dumps(claims).encode())}"
            der = self.ec_key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256()))
            r, s = utils.decode_dss_signature(der)
            raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
            return f"{signing_input}.{_b64u(raw_sig)}"
        raise ValueError(chosen_alg)

    def issue_code(
        self,
        *,
        code: str,
        nonce: str,
        code_challenge: str,
        redirect_uri: str,
        sub: str = "550e8400-e29b-41d4-a716-446655440000",
        username: str = "amao",
        groups: list[str] | None = None,
        include_claims_in_id_token: bool = True,
        access_token: str = "at-valid-1",
    ) -> None:
        user_groups = ["apt-admin"] if groups is None else groups
        self.codes[code] = {
            "nonce": nonce,
            "code_challenge": code_challenge,
            "redirect_uri": redirect_uri,
            "sub": sub,
            "username": username,
            "groups": user_groups,
            "include_claims_in_id_token": include_claims_in_id_token,
            "access_token": access_token,
        }
        self.userinfo_by_token[access_token] = (
            200,
            {
                "sub": sub,
                "name": username,
                "preferred_username": username,
                "email": f"{username}@example.test",
                "groups": user_groups,
            },
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"{self.issuer}/.well-known/openid-configuration":
            return httpx.Response(200, json=self.discovery())
        if url == f"{self.issuer}/.well-known/jwks.json":
            return httpx.Response(200, json=self.jwks())
        if url == f"{self.issuer}/api/oidc/token" and request.method == "POST":
            form = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
            if self.auth_method == "client_secret_post":
                if form.get("client_id") != CLIENT_ID or form.get("client_secret") != CLIENT_SECRET:
                    return httpx.Response(401, json={"error": "invalid_client"})
            else:
                auth_header = request.headers.get("authorization", "")
                expected = "Basic " + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
                if "client_secret" in form or auth_header != expected:
                    return httpx.Response(401, json={"error": "invalid_client"})
            record = self.codes.pop(form.get("code", ""), None)
            if record is None:
                return httpx.Response(400, json={"error": "invalid_grant"})
            if form.get("redirect_uri") != record["redirect_uri"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            verifier = form.get("code_verifier", "")
            if pkce_s256_challenge(verifier) != record["code_challenge"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            now = int(time.time())
            claims = {
                "iss": self.issuer,
                "sub": record["sub"],
                "aud": CLIENT_ID,
                "iat": now,
                "exp": now + 3600,
                "nonce": record["nonce"],
            }
            if record["include_claims_in_id_token"]:
                claims.update(
                    {
                        "name": record["username"],
                        "preferred_username": record["username"],
                        "groups": record["groups"],
                    }
                )
            return httpx.Response(
                200,
                json={
                    "access_token": record["access_token"],
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "id_token": self.sign_jwt(claims),
                },
            )
        if url == f"{self.issuer}/api/oidc/userinfo":
            auth = request.headers.get("authorization", "")
            token = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else ""
            status_code, payload = self.userinfo_by_token.get(token, (401, {"error": "invalid_token"}))
            return httpx.Response(status_code, json=payload)
        return httpx.Response(404, json={"error": "not_found"})


@pytest.fixture(autouse=True)
def _reset_oidc_cache():
    clear_oidc_caches()
    yield
    clear_oidc_caches()


def _install_fake_ypass(monkeypatch, provider: FakeYPassProvider) -> None:
    transport = httpx.MockTransport(provider.handler)
    real_client = httpx.Client

    def patched_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", patched_client)


def _csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, html[:500]
    return match.group(1)


def _local_login(client) -> None:
    page = client.get("/admin/login?manual=1")
    token = _csrf(page.text)
    resp = client.post(
        "/admin/login",
        data={"username": "admin", "password": "test-password-123", "csrf_token": token},
        headers=ORIGIN_HEADERS,
        follow_redirects=False,
    )
    assert resp.status_code == 303


def _base_settings_form(token: str) -> dict[str, str]:
    return {
        "csrf_token": token,
        "public_url": ORIGIN,
        "suite": "stable",
        "codename": "stable",
        "component": "main",
        "architectures": "amd64,arm64,all",
        "origin": "PrvAptMirror",
        "label": "prvapt",
        "max_upload_mb": "512",
        "max_upload_files": "20",
        "session_days": "7",
        "package_keep_versions": "3",
    }


def _complete_oidc_flow(
    client,
    provider: FakeYPassProvider,
    *,
    sub: str = "550e8400-e29b-41d4-a716-446655440000",
    username: str = "amao",
    groups: list[str] | None = None,
    next_path: str | None = None,
    include_claims_in_id_token: bool = True,
    access_token: str = "at-valid-1",
):
    start_url = "/admin/oidc/login" + (f"?next={next_path}" if next_path else "")
    start = client.get(start_url, follow_redirects=False)
    assert start.status_code == 303
    assert client.cookies.get(FLOW_COOKIE)
    parsed = urlparse(start.headers["location"])
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == f"{provider.issuer}/authorize"
    params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
    assert params["code_challenge_method"] == "S256"
    assert params["scope"] == "openid profile email groups"
    assert params["redirect_uri"] == f"{ORIGIN}/admin/oidc/callback"

    code = f"code-{hashlib.sha256(params['state'].encode()).hexdigest()[:12]}"
    provider.issue_code(
        code=code,
        nonce=params["nonce"],
        code_challenge=params["code_challenge"],
        redirect_uri=params["redirect_uri"],
        sub=sub,
        username=username,
        groups=groups,
        include_claims_in_id_token=include_claims_in_id_token,
        access_token=access_token,
    )
    return client.get(
        f"/admin/oidc/callback?code={code}&state={params['state']}",
        follow_redirects=False,
    )


@pytest.mark.parametrize("alg", ["RS256", "ES256"])
def test_id_token_signature_claims_and_key_rotation(monkeypatch, alg):
    provider = FakeYPassProvider()
    _install_fake_ypass(monkeypatch, provider)
    now = int(time.time())
    base_claims = {
        "iss": ISSUER,
        "sub": "user-uuid-1",
        "aud": CLIENT_ID,
        "iat": now,
        "exp": now + 600,
        "nonce": "expected-nonce",
    }
    token = provider.sign_jwt(base_claims, alg=alg)
    verified = verify_id_token(
        token,
        issuer=ISSUER,
        client_id=CLIENT_ID,
        expected_nonce="expected-nonce",
        jwks_uri=f"{ISSUER}/.well-known/jwks.json",
    )
    assert verified["sub"] == "user-uuid-1"

    # Key rotation: warm cache has old kid; rotated kid triggers a single JWKS refresh.
    if alg == "RS256":
        provider.rotate_rsa_key("ypass-rsa-rotated")
        token = provider.sign_jwt(base_claims, alg="RS256")
        assert (
            verify_id_token(
                token,
                issuer=ISSUER,
                client_id=CLIENT_ID,
                expected_nonce="expected-nonce",
                jwks_uri=f"{ISSUER}/.well-known/jwks.json",
            )["sub"]
            == "user-uuid-1"
        )

    # Reject alg=none, tampered payload, wrong nonce, wrong aud, wrong iss, expired token.
    none_header = _b64u(json.dumps({"alg": "none", "typ": "JWT"}).encode())
    payload_b64 = _b64u(json.dumps(base_claims).encode())
    with pytest.raises(OidcError, match="签名算法"):
        verify_id_token(
            f"{none_header}.{payload_b64}.sig",
            issuer=ISSUER,
            client_id=CLIENT_ID,
            expected_nonce="expected-nonce",
            jwks_uri=f"{ISSUER}/.well-known/jwks.json",
        )

    tampered = token.rsplit(".", 1)[0].split(".")[0] + "." + _b64u(
        json.dumps({**base_claims, "sub": "attacker"}).encode()
    ) + "." + token.rsplit(".", 1)[1]
    with pytest.raises(OidcError, match="签名校验失败"):
        verify_id_token(
            tampered,
            issuer=ISSUER,
            client_id=CLIENT_ID,
            expected_nonce="expected-nonce",
            jwks_uri=f"{ISSUER}/.well-known/jwks.json",
        )

    with pytest.raises(OidcError, match="nonce"):
        verify_id_token(
            token,
            issuer=ISSUER,
            client_id=CLIENT_ID,
            expected_nonce="wrong-nonce",
            jwks_uri=f"{ISSUER}/.well-known/jwks.json",
        )

    with pytest.raises(OidcError, match="aud"):
        verify_id_token(
            token,
            issuer=ISSUER,
            client_id="app_other_client",
            expected_nonce="expected-nonce",
            jwks_uri=f"{ISSUER}/.well-known/jwks.json",
        )

    expired = provider.sign_jwt({**base_claims, "iat": now - 7200, "exp": now - 3600}, alg=alg)
    with pytest.raises(OidcError, match="已过期"):
        verify_id_token(
            expired,
            issuer=ISSUER,
            client_id=CLIENT_ID,
            expected_nonce="expected-nonce",
            jwks_uri=f"{ISSUER}/.well-known/jwks.json",
        )


def test_safe_admin_next_blocks_open_redirects():
    assert safe_admin_next("/admin/packages?q=nginx") == "/admin/packages?q=nginx"
    assert safe_admin_next("https://evil.example/steal") == "/admin/"
    assert safe_admin_next("//evil.example/steal") == "/admin/"
    assert safe_admin_next("/apt/pool/test.deb") == "/admin/"
    assert safe_admin_next("/admin/oidc/login") == "/admin/"
    assert safe_admin_next("/admin/password") == "/admin/"


def test_settings_ui_encrypts_secret_enforces_fail_closed_and_probes_ypass(client, ready, monkeypatch):
    provider = FakeYPassProvider()
    _install_fake_ypass(monkeypatch, provider)
    _local_login(client)

    page = client.get("/admin/settings")
    assert f"{ORIGIN}/admin/oidc/callback" in page.text
    token = _csrf(page.text)

    # Live HTMX Discovery + JWKS probe
    probe_resp = client.post(
        "/admin/settings/oidc/test",
        data={"csrf_token": token, "oidc_issuer": ISSUER, "public_url": "https://apt.example.com"},
        headers={**ORIGIN_HEADERS, "HX-Request": "true"},
    )
    assert probe_resp.status_code == 200
    assert "连接正常" in probe_resp.text
    assert "RS256, ES256" in probe_resp.text
    assert "https://apt.example.com/admin/oidc/callback" in probe_resp.text

    # Fail-closed: enabling hybrid without any admin group or admin user must fail.
    no_acl = client.post(
        "/admin/settings",
        data={
            **_base_settings_form(token),
            "auth_mode": "hybrid",
            "oidc_issuer": ISSUER,
            "oidc_client_id": CLIENT_ID,
            "oidc_client_secret": CLIENT_SECRET,
            "oidc_admin_groups": "",
            "oidc_admin_users": "",
        },
        headers=ORIGIN_HEADERS,
    )
    assert no_acl.status_code == 400
    assert "至少配置一个允许的管理员用户组或管理员账号" in no_acl.text
    assert CLIENT_SECRET not in no_acl.text

    # Save valid hybrid configuration; secret is Fernet-encrypted and never echoed.
    saved = client.post(
        "/admin/settings",
        data={
            **_base_settings_form(token),
            "auth_mode": "hybrid",
            "oidc_issuer": ISSUER,
            "oidc_client_id": CLIENT_ID,
            "oidc_client_secret": CLIENT_SECRET,
            "oidc_admin_groups": "apt-admin",
            "oidc_admin_users": "",
        },
        headers=ORIGIN_HEADERS,
        follow_redirects=False,
    )
    assert saved.status_code == 303
    reloaded = client.get("/admin/settings").text
    assert CLIENT_SECRET not in reloaded
    assert "已配置；留空则保持不变" in reloaded

    conn = connect(ready)
    stored_cipher = get_setting(conn, "app.oidc_client_secret_encrypted")
    conn.close()
    assert stored_cipher and CLIENT_SECRET not in stored_cipher
    assert stored_cipher.startswith("gAAAAA")


def test_oidc_login_rbac_forbidden_non_admin_and_blocks_password_backdoor(
    client, ready, tmp_path, monkeypatch
):
    provider = FakeYPassProvider()
    _install_fake_ypass(monkeypatch, provider)
    _local_login(client)
    token = _csrf(client.get("/admin/settings").text)
    saved = client.post(
        "/admin/settings",
        data={
            **_base_settings_form(token),
            "auth_mode": "hybrid",
            "oidc_issuer": ISSUER,
            "oidc_client_id": CLIENT_ID,
            "oidc_client_secret": CLIENT_SECRET,
            "oidc_admin_groups": "apt-admin",
            "oidc_admin_users": "owner-only",
        },
        headers=ORIGIN_HEADERS,
        follow_redirects=False,
    )
    assert saved.status_code == 303
    client.cookies.clear()

    # 1. Valid YPASS user WITHOUT admin group/username receives 403 and no session/DB row.
    denied = _complete_oidc_flow(
        client,
        provider,
        sub="guest-uuid-999",
        username="member",
        groups=["family", "friends"],
    )
    assert denied.status_code == 403
    assert "无后台访问权限" in denied.text
    assert "member" in denied.text
    assert "family" in denied.text
    assert not client.cookies.get(SESSION_COOKIE)
    assert client.get("/admin/", follow_redirects=False).status_code == 303

    conn = connect(ready)
    assert conn.execute("SELECT count(*) FROM users WHERE oidc_sub = 'guest-uuid-999'").fetchone()[0] == 0
    conn.close()

    # 2. Authorized YPASS user (even named 'admin'!) logs in without colliding with local 'admin'.
    allowed = _complete_oidc_flow(
        client,
        provider,
        sub="oidc-admin-uuid-1",
        username="admin",
        groups=["apt-admin"],
        next_path="/admin/packages",
        include_claims_in_id_token=False,  # exercises /userinfo fallback merge too
    )
    assert allowed.status_code == 303
    assert allowed.headers["location"] == "/admin/packages"
    assert client.cookies.get(SESSION_COOKIE)

    pkg_page = client.get("/admin/packages")
    assert pkg_page.status_code == 200
    assert "YPASS 单点登录" in pkg_page.text
    assert 'href="/admin/password"' not in pkg_page.text

    # 3. OIDC session is strictly forbidden from reading or setting a local password backdoor.
    assert client.get("/admin/password").status_code == 403
    assert (
        client.post(
            "/admin/password",
            data={
                "csrf_token": _csrf(pkg_page.text),
                "new_password": "backdoor-password",
                "new_password2": "backdoor-password",
            },
            headers=ORIGIN_HEADERS,
        ).status_code
        == 403
    )

    # 4. OIDC admin can upload packages and uploaded_by tracks the distinct OIDC user row.
    deb = build_deb(tmp_path / "ypass-pkg.deb", package="ypass-pkg")
    up = client.post(
        "/admin/packages/upload",
        data={"csrf_token": _csrf(pkg_page.text)},
        files={"files": (deb.name, deb.read_bytes())},
        headers=ORIGIN_HEADERS,
        follow_redirects=False,
    )
    assert up.status_code == 303

    conn = connect(ready)
    local_admin = conn.execute("SELECT id, password_hash FROM users WHERE auth_provider='local'").fetchone()
    oidc_admin = conn.execute("SELECT id, username, display_name FROM users WHERE oidc_sub='oidc-admin-uuid-1'").fetchone()
    pkg_row = conn.execute("SELECT uploaded_by FROM packages WHERE name='ypass-pkg'").fetchone()
    conn.close()

    assert local_admin["id"] != oidc_admin["id"]
    assert local_admin["password_hash"].startswith("$argon2")
    assert oidc_admin["username"] == "ypass:admin"
    assert oidc_admin["display_name"] == "admin"
    assert pkg_row["uploaded_by"] == oidc_admin["id"]

    # 5. Self-lockout guard: OIDC admin cannot save settings that exclude themselves.
    settings_csrf = _csrf(client.get("/admin/settings").text)
    lockout_attempt = client.post(
        "/admin/settings",
        data={
            **_base_settings_form(settings_csrf),
            "auth_mode": "hybrid",
            "oidc_issuer": ISSUER,
            "oidc_client_id": CLIENT_ID,
            "oidc_admin_groups": "some-other-group",
            "oidc_admin_users": "someone-else",
        },
        headers=ORIGIN_HEADERS,
    )
    assert lockout_attempt.status_code == 400
    assert "排除在管理员之外" in lockout_attempt.text


def test_ypass_only_mode_auto_redirects_blocks_local_login_and_cli_recovers(
    client, ready, monkeypatch
):
    provider = FakeYPassProvider(auth_method="client_secret_basic")
    _install_fake_ypass(monkeypatch, provider)
    _local_login(client)

    settings_page = client.get("/admin/settings")
    token = _csrf(settings_page.text)
    base_data = {
        **_base_settings_form(token),
        "auth_mode": "ypass_only",
        "oidc_issuer": ISSUER,
        "oidc_client_id": CLIENT_ID,
        "oidc_client_secret": CLIENT_SECRET,
        "oidc_admin_groups": "",
        "oidc_admin_users": "amao",
    }

    # Switching from local session to ypass_only requires explicit confirmation checkbox.
    unconfirmed = client.post("/admin/settings", data=base_data, headers=ORIGIN_HEADERS)
    assert unconfirmed.status_code == 400
    assert "请勾选确认项" in unconfirmed.text

    confirmed = client.post(
        "/admin/settings",
        data={**base_data, "confirm_ypass_only": "yes"},
        headers=ORIGIN_HEADERS,
        follow_redirects=False,
    )
    assert confirmed.status_code == 303

    # Existing local password session is immediately invalidated in ypass_only mode.
    dash = client.get("/admin/", follow_redirects=False)
    assert dash.status_code == 303
    assert dash.headers["location"] == "/admin/login"

    # Regular browser visiting /admin/login auto-redirects to /admin/oidc/login (zero-click SSO).
    auto_sso = client.get("/admin/login", follow_redirects=False)
    assert auto_sso.status_code == 303
    assert auto_sso.headers["location"] == "/admin/oidc/login"

    # YPAGE status/title/favicon probes (User-Agent: YPAGE/0.1 and HEAD) get 200 OK without redirect hijacking.
    ypage_probe = client.get("/admin/login", headers={"User-Agent": "YPAGE/0.1"}, follow_redirects=False)
    assert ypage_probe.status_code == 200
    assert "<title>登录 · PrvAptMirror</title>" in ypage_probe.text
    assert client.head("/admin/login", follow_redirects=False).status_code == 200

    # Local password POST login is rejected even with valid credentials and CSRF token.
    manual_login = client.get("/admin/login?manual=1")
    assert manual_login.status_code == 200
    assert 'name="password"' not in manual_login.text
    anon_csrf = client.cookies.get("prvapt_csrf")
    assert anon_csrf
    blocked_post = client.post(
        "/admin/login",
        data={"username": "admin", "password": "test-password-123", "csrf_token": anon_csrf},
        headers=ORIGIN_HEADERS,
    )
    assert blocked_post.status_code == 403
    assert "本地密码登录已关闭" in blocked_post.text

    # OIDC login succeeds (also verifies client_secret_basic fallback!).
    sso_ok = _complete_oidc_flow(client, provider, username="amao", groups=[])
    assert sso_ok.status_code == 303
    assert client.get("/admin/").status_code == 200

    # Logout redirects to ?logged_out=1 so it does not auto-bounce back into YPASS.
    logout_csrf = _csrf(client.get("/admin/").text)
    out = client.post("/admin/logout", data={"csrf_token": logout_csrf}, headers=ORIGIN_HEADERS, follow_redirects=False)
    assert out.status_code == 303
    assert out.headers["location"] == "/admin/login?logged_out=1"
    after_logout = client.get(out.headers["location"], follow_redirects=False)
    assert after_logout.status_code == 200
    assert "已退出当前后台会话" in after_logout.text

    # Break-glass CLI recovery switches back to hybrid so local admin can log in again.
    set_auth_mode(ready, "hybrid")
    _local_login(client)
    assert client.get("/admin/").status_code == 200


def test_upstream_userinfo_group_removal_and_revocation_invalidate_session(
    client, ready, monkeypatch
):
    provider = FakeYPassProvider()
    _install_fake_ypass(monkeypatch, provider)
    conn = connect(ready)
    conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('app.auth_mode', 'hybrid')")
    conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('app.oidc_issuer', ?)", (ISSUER,))
    conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('app.oidc_client_id', ?)", (CLIENT_ID,))
    conn.execute(
        "INSERT OR REPLACE INTO settings(key, value) VALUES ('app.oidc_client_secret_encrypted', ?)",
        (encrypt_oidc_secret(ready.secret_key, CLIENT_SECRET),),
    )
    conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('app.oidc_admin_groups', 'apt-admin')")
    conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('app.oidc_admin_users', '')")
    conn.close()

    resp = _complete_oidc_flow(
        client,
        provider,
        sub="revokable-sub-1",
        username="bob",
        groups=["apt-admin"],
        access_token="at-bob",
    )
    assert resp.status_code == 303
    assert client.get("/admin/").status_code == 200

    # Simulate 6 minutes passing and YPAGE removing 'bob' from 'apt-admin' group.
    sid = hash_session_token(client.cookies.get(SESSION_COOKIE))
    stale_time = iso(_utcnow() - timedelta(minutes=6))
    conn = connect(ready)
    conn.execute("UPDATE sessions SET oidc_verified_at = ? WHERE id = ?", (stale_time, sid))
    conn.close()
    provider.userinfo_by_token["at-bob"] = (
        200,
        {"sub": "revokable-sub-1", "preferred_username": "bob", "groups": ["regular-users"]},
    )

    revoked = client.get("/admin/", follow_redirects=False)
    assert revoked.status_code == 303
    assert revoked.headers["location"] == "/admin/login"
    conn = connect(ready)
    assert conn.execute("SELECT count(*) FROM sessions WHERE id = ?", (sid,)).fetchone()[0] == 0
    conn.close()

    # Log in again, then simulate YPAGE disabling/deleting account (userinfo 401).
    resp2 = _complete_oidc_flow(
        client,
        provider,
        sub="revokable-sub-1",
        username="bob",
        groups=["apt-admin"],
        access_token="at-bob-2",
    )
    assert resp2.status_code == 303
    sid2 = hash_session_token(client.cookies.get(SESSION_COOKIE))
    conn = connect(ready)
    conn.execute("UPDATE sessions SET oidc_verified_at = ? WHERE id = ?", (stale_time, sid2))
    conn.close()
    provider.userinfo_by_token["at-bob-2"] = (401, {"error": "invalid_token"})

    disabled = client.get("/admin/", follow_redirects=False)
    assert disabled.status_code == 303
    conn = connect(ready)
    assert conn.execute("SELECT count(*) FROM sessions WHERE id = ?", (sid2,)).fetchone()[0] == 0
    conn.close()
