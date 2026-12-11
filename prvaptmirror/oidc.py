"""OIDC (YPASS) discovery, PKCE authorization code exchange, JWKS verification, and group ACLs."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils

from prvaptmirror.config import Config

FLOW_COOKIE = "prvapt_oidc_flow"
FLOW_TTL_SECONDS = 300
DISCOVERY_CACHE_TTL_SECONDS = 600
USERINFO_REVERIFY_SECONDS = 300
OIDC_SESSION_MAX_SECONDS = 12 * 3600
DEFAULT_OIDC_SCOPE = "openid profile email groups"
ALLOWED_JWS_ALGS = frozenset({"RS256", "ES256"})

_ISSUER_CHARS = re.compile(r"^[A-Za-z0-9:/._~%+\[\]-]+$")
_CLIENT_ID_CHARS = re.compile(r"^[\x21-\x7e]{1,256}$")


class OidcError(RuntimeError):
    """Raised when OIDC discovery, token exchange, or token validation fails."""


class OidcConfigError(ValueError):
    """Raised when OIDC configuration values are syntactically invalid."""


@dataclass(frozen=True)
class OidcProviderMetadata:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    userinfo_endpoint: str | None = None
    end_session_endpoint: str | None = None
    revocation_endpoint: str | None = None
    scopes_supported: tuple[str, ...] = ()
    response_types_supported: tuple[str, ...] = ()


@dataclass(frozen=True)
class OidcFlowState:
    issuer: str
    client_id: str
    state: str
    nonce: str
    code_verifier: str
    next_path: str


@dataclass(frozen=True)
class OidcIdentity:
    issuer: str
    sub: str
    preferred_username: str | None
    display_name: str
    email: str | None
    groups: tuple[str, ...]
    access_token: str | None = None
    access_token_expires_in: int | None = None


@dataclass(frozen=True)
class OidcProbeResult:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    userinfo_endpoint: str | None
    end_session_endpoint: str | None
    jwks_uri: str
    signing_key_count: int
    signing_algorithms: tuple[str, ...]
    groups_scope_supported: bool
    callback_url: str


_cache_lock = threading.Lock()
_discovery_cache: dict[str, tuple[float, OidcProviderMetadata]] = {}
_jwks_cache: dict[str, tuple[float, tuple[dict[str, Any], ...]]] = {}


def clear_oidc_caches() -> None:
    with _cache_lock:
        _discovery_cache.clear()
        _jwks_cache.clear()


def _fernet_for(domain: bytes, secret_key: str) -> Fernet:
    digest = hashlib.sha256(domain + b"\0" + secret_key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_oidc_secret(secret_key: str, raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    return _fernet_for(b"prvaptmirror/oidc-secret/v1", secret_key).encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_oidc_secret(secret_key: str, encrypted: str | None) -> str | None:
    if not encrypted:
        return None
    try:
        return _fernet_for(b"prvaptmirror/oidc-secret/v1", secret_key).decrypt(encrypted.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeError) as exc:
        raise OidcError("YPASS Client Secret 无法解密；应用密钥可能已变更，请重新填写") from exc


def encrypt_session_token(secret_key: str, token: str | None) -> str | None:
    if not token:
        return None
    return _fernet_for(b"prvaptmirror/oidc-session-token/v1", secret_key).encrypt(token.encode("utf-8")).decode("ascii")


def decrypt_session_token(secret_key: str, encrypted: str | None) -> str | None:
    if not encrypted:
        return None
    try:
        return (
            _fernet_for(b"prvaptmirror/oidc-session-token/v1", secret_key)
            .decrypt(encrypted.encode("ascii"))
            .decode("utf-8")
        )
    except (InvalidToken, ValueError, UnicodeError):
        return None


def encode_flow_cookie(secret_key: str, flow: OidcFlowState) -> str:
    payload = json.dumps(
        {
            "iss": flow.issuer,
            "cid": flow.client_id,
            "st": flow.state,
            "nc": flow.nonce,
            "cv": flow.code_verifier,
            "nx": flow.next_path,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    return _fernet_for(b"prvaptmirror/oidc-flow/v1", secret_key).encrypt(payload).decode("ascii")


def decode_flow_cookie(secret_key: str, raw_cookie: str | None) -> OidcFlowState | None:
    if not raw_cookie:
        return None
    try:
        raw = _fernet_for(b"prvaptmirror/oidc-flow/v1", secret_key).decrypt(
            raw_cookie.encode("ascii"),
            ttl=FLOW_TTL_SECONDS,
        )
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return None
        return OidcFlowState(
            issuer=str(data["iss"]),
            client_id=str(data["cid"]),
            state=str(data["st"]),
            nonce=str(data["nc"]),
            code_verifier=str(data["cv"]),
            next_path=safe_admin_next(str(data.get("nx", "/admin/"))),
        )
    except (InvalidToken, KeyError, TypeError, ValueError, UnicodeError):
        return None


def normalize_oidc_issuer(raw: str) -> str:
    value = raw.strip().rstrip("/")
    if not value:
        return ""
    if len(value) > 2048:
        raise OidcConfigError("YPASS Issuer 地址过长")
    parsed = urlparse(value)
    try:
        parsed.port
    except ValueError as exc:
        raise OidcConfigError("YPASS Issuer 的端口无效") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or any(ord(ch) <= 32 or ord(ch) == 127 for ch in value)
        or not _ISSUER_CHARS.fullmatch(value)
    ):
        raise OidcConfigError("YPASS Issuer 必须是无账号、查询参数和片段的 http(s) 地址")
    return value


def normalize_oidc_client_id(raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    if not _CLIENT_ID_CHARS.fullmatch(value):
        raise OidcConfigError("Client ID 只能包含可见 ASCII 字符（不含空格），最长 256 个字符")
    return value


def normalize_acl_items(raw: str, *, field_name: str, lowercase: bool = False) -> tuple[str, ...]:
    items: list[str] = []
    for part in raw.replace("\n", ",").split(","):
        item = part.strip()
        if not item:
            continue
        if len(item) > 128 or any(ord(ch) < 32 or ord(ch) == 127 for ch in item):
            raise OidcConfigError(f"{field_name} 中包含无效条目")
        normalized = item.lower() if lowercase else item
        if normalized not in items:
            items.append(normalized)
    if len(items) > 64:
        raise OidcConfigError(f"{field_name} 最多配置 64 项")
    return tuple(items)


def safe_admin_next(raw: str | None) -> str:
    if not raw or len(raw) > 512:
        return "/admin/"
    value = raw.strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/admin/"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return "/admin/"
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc:
        return "/admin/"
    path = parsed.path
    if not (path == "/admin" or path.startswith("/admin/")):
        return "/admin/"
    blocked_prefixes = ("/admin/login", "/admin/logout", "/admin/oidc", "/admin/forbidden", "/admin/password")
    if any(path == prefix or path.startswith(prefix + "/") for prefix in blocked_prefixes):
        return "/admin/"
    return path + (f"?{parsed.query}" if parsed.query else "")


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    if not segment or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", segment):
        raise OidcError("无效的 Base64URL 编码数据")
    padded = segment + "=" * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except ValueError as exc:
        raise OidcError("无效的 Base64URL 编码数据") from exc


def _int_from_b64url(segment: str) -> int:
    raw = _b64url_decode(segment)
    if not raw:
        raise OidcError("JWK 数值字段为空")
    return int.from_bytes(raw, "big")


def pkce_s256_challenge(verifier: str) -> str:
    return _b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest())


def _validate_endpoint_url(url: object, *, label: str, require_https: bool) -> str:
    if not isinstance(url, str) or not url.strip():
        raise OidcError(f"OIDC Discovery 缺少 {label}")
    value = url.strip()
    parsed = urlparse(value)
    allowed_schemes = {"https"} if require_https else {"http", "https"}
    if parsed.scheme not in allowed_schemes or not parsed.netloc or not parsed.hostname:
        scheme_msg = "https" if require_https else "http(s)"
        raise OidcError(f"OIDC Discovery 的 {label} 必须是有效的 {scheme_msg} 地址")
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise OidcError(f"OIDC Discovery 的 {label} 包含非法凭据或片段")
    return value


def _optional_endpoint_url(url: object, *, label: str, require_https: bool) -> str | None:
    if url is None or url == "":
        return None
    return _validate_endpoint_url(url, label=label, require_https=require_https)


def discover_provider(
    issuer: str,
    *,
    force_refresh: bool = False,
    http_client: httpx.Client | None = None,
) -> OidcProviderMetadata:
    normalized = normalize_oidc_issuer(issuer)
    if not normalized:
        raise OidcError("尚未配置 YPASS Issuer")
    now = time.monotonic()
    if not force_refresh:
        with _cache_lock:
            cached = _discovery_cache.get(normalized)
            if cached and cached[0] > now:
                return cached[1]

    discovery_url = f"{normalized}/.well-known/openid-configuration"
    require_https = urlparse(normalized).scheme == "https"
    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=8.0, follow_redirects=False)
    try:
        resp = client.get(discovery_url, headers={"Accept": "application/json"})
        resp.raise_for_status()
        doc = resp.json()
    except httpx.HTTPStatusError as exc:
        raise OidcError(f"获取 OIDC Discovery 失败（HTTP {exc.response.status_code}）") from exc
    except httpx.RequestError as exc:
        raise OidcError(f"无法连接 YPASS Discovery 地址：{exc}") from exc
    except ValueError as exc:
        raise OidcError("YPASS Discovery 返回了无效的 JSON") from exc
    finally:
        if owns_client:
            client.close()

    if not isinstance(doc, dict):
        raise OidcError("YPASS Discovery 响应格式无效")
    discovered_issuer = str(doc.get("issuer", "")).strip().rstrip("/")
    if discovered_issuer != normalized:
        raise OidcError(f"Discovery 返回的 issuer（{discovered_issuer or '空'}）与配置值不一致")

    response_types = tuple(
        str(item) for item in doc.get("response_types_supported", []) if isinstance(item, str)
    )
    if response_types and not any("code" in rt.split() for rt in response_types):
        raise OidcError("该 OIDC 服务不支持 Authorization Code（response_type=code）流程")

    scopes_supported = tuple(
        str(item) for item in doc.get("scopes_supported", []) if isinstance(item, str)
    )
    metadata = OidcProviderMetadata(
        issuer=normalized,
        authorization_endpoint=_validate_endpoint_url(
            doc.get("authorization_endpoint"),
            label="authorization_endpoint",
            require_https=require_https,
        ),
        token_endpoint=_validate_endpoint_url(
            doc.get("token_endpoint"),
            label="token_endpoint",
            require_https=require_https,
        ),
        jwks_uri=_validate_endpoint_url(
            doc.get("jwks_uri"),
            label="jwks_uri",
            require_https=require_https,
        ),
        userinfo_endpoint=_optional_endpoint_url(
            doc.get("userinfo_endpoint"),
            label="userinfo_endpoint",
            require_https=require_https,
        ),
        end_session_endpoint=_optional_endpoint_url(
            doc.get("end_session_endpoint"),
            label="end_session_endpoint",
            require_https=require_https,
        ),
        revocation_endpoint=_optional_endpoint_url(
            doc.get("revocation_endpoint"),
            label="revocation_endpoint",
            require_https=require_https,
        ),
        scopes_supported=scopes_supported,
        response_types_supported=response_types,
    )
    with _cache_lock:
        _discovery_cache[normalized] = (time.monotonic() + DISCOVERY_CACHE_TTL_SECONDS, metadata)
    return metadata


def fetch_jwks(
    jwks_uri: str,
    *,
    force_refresh: bool = False,
    http_client: httpx.Client | None = None,
) -> tuple[dict[str, Any], ...]:
    now = time.monotonic()
    if not force_refresh:
        with _cache_lock:
            cached = _jwks_cache.get(jwks_uri)
            if cached and cached[0] > now:
                return cached[1]

    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=8.0, follow_redirects=False)
    try:
        resp = client.get(jwks_uri, headers={"Accept": "application/json"})
        resp.raise_for_status()
        doc = resp.json()
    except httpx.HTTPStatusError as exc:
        raise OidcError(f"获取 JWKS 签名公钥失败（HTTP {exc.response.status_code}）") from exc
    except httpx.RequestError as exc:
        raise OidcError(f"连接 JWKS 签名公钥端点失败：{exc}") from exc
    except ValueError as exc:
        raise OidcError("JWKS 端点返回了无效的 JSON") from exc
    finally:
        if owns_client:
            client.close()

    if not isinstance(doc, dict) or not isinstance(doc.get("keys"), list):
        raise OidcError("JWKS 响应格式无效")
    keys = tuple(item for item in doc["keys"] if isinstance(item, dict))
    if not keys:
        raise OidcError("JWKS 未包含任何签名公钥")
    with _cache_lock:
        _jwks_cache[jwks_uri] = (time.monotonic() + DISCOVERY_CACHE_TTL_SECONDS, keys)
    return keys


def probe_oidc_provider(
    issuer: str,
    *,
    public_url: str,
    http_client: httpx.Client | None = None,
) -> OidcProbeResult:
    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=8.0, follow_redirects=False)
    try:
        meta = discover_provider(issuer, force_refresh=True, http_client=client)
        keys = fetch_jwks(meta.jwks_uri, force_refresh=True, http_client=client)
    finally:
        if owns_client:
            client.close()

    algs: list[str] = []
    valid_keys = 0
    for key in keys:
        if key.get("use") not in {None, "sig"}:
            continue
        kty = key.get("kty")
        alg = key.get("alg") or ("RS256" if kty == "RSA" else "ES256" if kty == "EC" else "")
        if alg in ALLOWED_JWS_ALGS:
            valid_keys += 1
            if alg not in algs:
                algs.append(alg)
    if valid_keys == 0:
        raise OidcError("JWKS 中未找到支持的 RS256 或 ES256 签名公钥")
    groups_supported = (not meta.scopes_supported) or ("groups" in meta.scopes_supported)
    callback = public_url.strip().rstrip("/") + "/admin/oidc/callback"
    return OidcProbeResult(
        issuer=meta.issuer,
        authorization_endpoint=meta.authorization_endpoint,
        token_endpoint=meta.token_endpoint,
        userinfo_endpoint=meta.userinfo_endpoint,
        end_session_endpoint=meta.end_session_endpoint,
        jwks_uri=meta.jwks_uri,
        signing_key_count=valid_keys,
        signing_algorithms=tuple(algs),
        groups_scope_supported=groups_supported,
        callback_url=callback,
    )


def build_authorization_request(
    cfg: Config,
    metadata: OidcProviderMetadata,
    *,
    next_path: str | None = None,
    prompt: str | None = None,
) -> tuple[str, OidcFlowState]:
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    safe_next = safe_admin_next(next_path)
    params = {
        "response_type": "code",
        "client_id": cfg.oidc_client_id,
        "redirect_uri": cfg.oidc_callback_url(),
        "scope": DEFAULT_OIDC_SCOPE,
        "state": state,
        "nonce": nonce,
        "code_challenge": pkce_s256_challenge(verifier),
        "code_challenge_method": "S256",
    }
    if prompt:
        params["prompt"] = prompt
    sep = "&" if "?" in metadata.authorization_endpoint else "?"
    url = f"{metadata.authorization_endpoint}{sep}{urlencode(params)}"
    flow = OidcFlowState(
        issuer=cfg.oidc_issuer,
        client_id=cfg.oidc_client_id,
        state=state,
        nonce=nonce,
        code_verifier=verifier,
        next_path=safe_next,
    )
    return url, flow


def _verify_jws_with_jwk(alg: str, jwk: dict[str, Any], signing_input: bytes, signature: bytes) -> bool:
    try:
        if alg == "RS256":
            if jwk.get("kty") != "RSA" or "n" not in jwk or "e" not in jwk:
                return False
            pub_rsa = rsa.RSAPublicNumbers(
                e=_int_from_b64url(str(jwk["e"])),
                n=_int_from_b64url(str(jwk["n"])),
            ).public_key()
            if pub_rsa.key_size < 2048:
                return False
            pub_rsa.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
            return True
        if alg == "ES256":
            if jwk.get("kty") != "EC" or jwk.get("crv") != "P-256" or "x" not in jwk or "y" not in jwk:
                return False
            if len(signature) != 64:
                return False
            r = int.from_bytes(signature[:32], "big")
            s = int.from_bytes(signature[32:], "big")
            der_sig = utils.encode_dss_signature(r, s)
            pub_ec = ec.EllipticCurvePublicNumbers(
                x=_int_from_b64url(str(jwk["x"])),
                y=_int_from_b64url(str(jwk["y"])),
                curve=ec.SECP256R1(),
            ).public_key()
            pub_ec.verify(der_sig, signing_input, ec.ECDSA(hashes.SHA256()))
            return True
    except (InvalidSignature, OidcError, ValueError, TypeError):
        return False
    return False


def _matching_jwks(keys: tuple[dict[str, Any], ...], alg: str, kid: str | None) -> list[dict[str, Any]]:
    expected_kty = "RSA" if alg == "RS256" else "EC"
    matched: list[dict[str, Any]] = []
    for jwk in keys:
        if jwk.get("use") not in {None, "sig"}:
            continue
        if jwk.get("kty") != expected_kty:
            continue
        if jwk.get("alg") not in {None, alg}:
            continue
        if kid is not None and jwk.get("kid") != kid:
            continue
        matched.append(jwk)
    return matched


def verify_id_token(
    id_token: str,
    *,
    issuer: str,
    client_id: str,
    expected_nonce: str,
    jwks_uri: str,
    http_client: httpx.Client | None = None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    parts = id_token.split(".")
    if len(parts) != 3:
        raise OidcError("ID Token 格式无效")
    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise OidcError("ID Token JSON 解析失败") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise OidcError("ID Token 结构无效")

    alg = str(header.get("alg", ""))
    if alg not in ALLOWED_JWS_ALGS:
        raise OidcError(f"不支持的 ID Token 签名算法：{alg or '未知'}")
    kid = str(header["kid"]) if isinstance(header.get("kid"), str) and header["kid"] else None
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = _b64url_decode(sig_b64)

    keys = fetch_jwks(jwks_uri, force_refresh=False, http_client=http_client)
    candidates = _matching_jwks(keys, alg, kid)
    if not candidates:
        keys = fetch_jwks(jwks_uri, force_refresh=True, http_client=http_client)
        candidates = _matching_jwks(keys, alg, kid)
    if not any(_verify_jws_with_jwk(alg, jwk, signing_input, signature) for jwk in candidates):
        raise OidcError("ID Token 签名校验失败")

    token_iss = str(claims.get("iss", "")).strip().rstrip("/")
    if token_iss != issuer.rstrip("/"):
        raise OidcError("ID Token 的签发者（iss）不匹配")

    aud = claims.get("aud")
    if isinstance(aud, str):
        if aud != client_id:
            raise OidcError("ID Token 的受众（aud）不匹配")
        if "azp" in claims and claims.get("azp") != client_id:
            raise OidcError("ID Token 的授权方（azp）不匹配")
    elif isinstance(aud, list):
        if client_id not in aud:
            raise OidcError("ID Token 的受众（aud）不匹配")
        if (len(aud) > 1 or "azp" in claims) and claims.get("azp") != client_id:
            raise OidcError("ID Token 的授权方（azp）不匹配")
    else:
        raise OidcError("ID Token 缺少有效的受众（aud）")

    now = time.time() if now_epoch is None else now_epoch
    exp = claims.get("exp")
    iat = claims.get("iat")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool) or now >= float(exp) + 30.0:
        raise OidcError("ID Token 已过期")
    if not isinstance(iat, (int, float)) or isinstance(iat, bool) or float(iat) > now + 60.0:
        raise OidcError("ID Token 签发时间（iat）无效")
    nbf = claims.get("nbf")
    if nbf is not None and (not isinstance(nbf, (int, float)) or isinstance(nbf, bool) or now + 30.0 < float(nbf)):
        raise OidcError("ID Token 尚未生效")

    token_nonce = claims.get("nonce")
    if not isinstance(token_nonce, str) or not hmac.compare_digest(token_nonce, expected_nonce):
        raise OidcError("ID Token 的 nonce 校验失败")

    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub.strip() or len(sub.strip()) > 512:
        raise OidcError("ID Token 缺少有效的用户标识（sub）")
    return claims


def _extract_groups(claims: dict[str, Any]) -> tuple[str, ...]:
    raw_groups = claims.get("groups")
    if not isinstance(raw_groups, list):
        return ()
    groups: list[str] = []
    for item in raw_groups:
        if isinstance(item, str):
            val = item.strip()
            if val and len(val) <= 128 and val not in groups:
                groups.append(val)
    return tuple(groups)


def _clean_claim(value: object, max_len: int = 160) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return None
    return cleaned[:max_len]


def fetch_userinfo(
    userinfo_endpoint: str,
    access_token: str,
    *,
    expected_sub: str,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=6.0, follow_redirects=False)
    try:
        resp = client.get(
            userinfo_endpoint,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json",
            },
        )
        resp.raise_for_status()
        data = resp.json()
    finally:
        if owns_client:
            client.close()
    if not isinstance(data, dict):
        raise OidcError("UserInfo 响应格式无效")
    if str(data.get("sub", "")).strip() != expected_sub:
        raise OidcError("UserInfo 返回的 sub 与 ID Token 不一致")
    return data


def exchange_code_for_identity(
    cfg: Config,
    *,
    code: str,
    flow: OidcFlowState,
    http_client: httpx.Client | None = None,
) -> OidcIdentity:
    client_secret = decrypt_oidc_secret(cfg.secret_key, cfg.oidc_client_secret_encrypted)
    if not client_secret:
        raise OidcError("YPASS Client Secret 未配置")

    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=8.0, follow_redirects=False)
    try:
        metadata = discover_provider(cfg.oidc_issuer, http_client=client)
        base_form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": cfg.oidc_callback_url(),
            "code_verifier": flow.code_verifier,
        }
        resp = client.post(
            metadata.token_endpoint,
            data={**base_form, "client_id": cfg.oidc_client_id, "client_secret": client_secret},
            headers={"Accept": "application/json"},
        )
        if resp.status_code in {400, 401}:
            try:
                err_payload = resp.json()
            except ValueError:
                err_payload = {}
            if isinstance(err_payload, dict) and err_payload.get("error") == "invalid_client":
                # Compatible with clients registered as client_secret_basic in YPASS.
                resp = client.post(
                    metadata.token_endpoint,
                    data=base_form,
                    auth=(cfg.oidc_client_id, client_secret),
                    headers={"Accept": "application/json"},
                )
        if resp.status_code >= 400:
            detail = ""
            try:
                err_body = resp.json()
                if isinstance(err_body, dict) and isinstance(err_body.get("error"), str):
                    detail = f"（{err_body['error']}）"
            except ValueError:
                pass
            raise OidcError(f"YPASS 令牌交换失败：HTTP {resp.status_code}{detail}")
        try:
            token_data = resp.json()
        except ValueError as exc:
            raise OidcError("YPASS 令牌端点返回了无效的 JSON") from exc
        if not isinstance(token_data, dict) or not isinstance(token_data.get("id_token"), str):
            raise OidcError("YPASS 响应缺少 id_token")

        claims = verify_id_token(
            token_data["id_token"],
            issuer=metadata.issuer,
            client_id=cfg.oidc_client_id,
            expected_nonce=flow.nonce,
            jwks_uri=metadata.jwks_uri,
            http_client=client,
        )
        sub = str(claims["sub"]).strip()
        access_token = token_data.get("access_token") if isinstance(token_data.get("access_token"), str) else None
        expires_in_raw = token_data.get("expires_in")
        expires_in = (
            int(expires_in_raw)
            if isinstance(expires_in_raw, int) and not isinstance(expires_in_raw, bool) and expires_in_raw > 0
            else None
        )

        merged = dict(claims)
        if access_token and metadata.userinfo_endpoint and ("groups" not in merged or "preferred_username" not in merged):
            try:
                userinfo = fetch_userinfo(
                    metadata.userinfo_endpoint,
                    access_token,
                    expected_sub=sub,
                    http_client=client,
                )
                for key in ("preferred_username", "name", "email", "groups"):
                    if key in userinfo and key not in merged:
                        merged[key] = userinfo[key]
            except (httpx.HTTPError, ValueError) as exc:
                raise OidcError(f"获取 YPASS 用户信息失败：{exc}") from exc

        preferred_username = _clean_claim(merged.get("preferred_username"), 64)
        name = _clean_claim(merged.get("name"), 160)
        email = _clean_claim(merged.get("email"), 254)
        groups = _extract_groups(merged)
        display_name = preferred_username or name or f"ypass:{sub[:8]}"
        return OidcIdentity(
            issuer=metadata.issuer,
            sub=sub,
            preferred_username=preferred_username,
            display_name=display_name,
            email=email,
            groups=groups,
            access_token=access_token,
            access_token_expires_in=expires_in,
        )
    except httpx.RequestError as exc:
        raise OidcError(f"连接 YPASS 令牌端点失败：{exc}") from exc
    finally:
        if owns_client:
            client.close()


def is_oidc_admin(
    cfg: Config,
    *,
    sub: str | None,
    preferred_username: str | None,
    groups: tuple[str, ...] | list[str],
) -> bool:
    """Fail-closed admin check against configured YPASS groups and user/sub allowlist."""
    if not cfg.oidc_enabled:
        return False
    if not cfg.oidc_admin_groups and not cfg.oidc_admin_users:
        return False
    allowed_users = {item.lower() for item in cfg.oidc_admin_users if item}
    if sub and sub.strip().lower() in allowed_users:
        return True
    if preferred_username and preferred_username.strip().lower() in allowed_users:
        return True
    if cfg.oidc_admin_groups:
        allowed_groups = set(cfg.oidc_admin_groups)
        if any(group in allowed_groups for group in groups):
            return True
    return False


def build_end_session_url(cfg: Config) -> str | None:
    if not cfg.oidc_enabled or not cfg.oidc_issuer:
        return None
    with _cache_lock:
        cached = _discovery_cache.get(cfg.oidc_issuer)
    end_session = cached[1].end_session_endpoint if cached else f"{cfg.oidc_issuer}/logout"
    if not end_session:
        return None
    sep = "&" if "?" in end_session else "?"
    return f"{end_session}{sep}{urlencode({'client_id': cfg.oidc_client_id})}"
