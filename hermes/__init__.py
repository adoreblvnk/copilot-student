"""GitHub Copilot Auto model-provider plugin for Hermes (Copilot Student / Free plans).

Registers the ``copilot-student`` provider profile with Copilot Auto routing
(``POST /auto``), device-code sign-in (``hermes auth add copilot-student``), and
GitHub->Copilot token exchange. Self-contained and coexists cleanly alongside the
standard ``github-copilot`` plugin.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import getpass
import hashlib
import json
import logging
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from urllib.parse import urlparse

from agent.credential_pool import (
    AUTH_TYPE_API_KEY,
    PooledCredential,
    load_pool,
    read_credential_pool,
)
from agent.secret_scope import get_secret
from providers.base import ProviderProfile
from utils import atomic_json_write

logger = logging.getLogger(__name__)

# ── Constants ───────────────────────────────────────────────────────────────────────────────────

PROVIDER_ID = "copilot-student"
AUTO_MODEL_ID = "auto"
# Smallest context window in the Copilot Auto pool (gpt-4.1), since any pool model may serve a session.
AUTO_CONTEXT_WINDOW = 128_000
AUTO_REFRESH_MARGIN_SECONDS = 300

COPILOT_BASE_URL = "https://api.githubcopilot.com"
_COPILOT_HOST = "githubcopilot.com"
HOSTNAMES = ("githubcopilot.com",)
_INITIATOR_HOSTS = ("api.githubcopilot.com",)
STATIC_MODELS = (AUTO_MODEL_ID,)

COPILOT_OAUTH_CLIENT_ID = "Iv1.b507a08c87ecfe98"
COPILOT_ENV_VARS = ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")
_COPILOT_ONLY_ENV_VAR = "COPILOT_GITHUB_TOKEN"
_CLASSIC_PAT_PREFIX = "ghp_"
_SUPPORTED_PREFIXES = ("gho_", "github_pat_", "ghu_")
_PAT_PREFIX = "github_pat_"
_PAT_EDITOR_VERSION = "copilot/1.0.99"
_PAT_INTEGRATION_ID = "copilot-developer-cli"
_EDITOR_VERSION = "vscode/1.104.1"
_GITHUB_API_VERSION = "2026-08-01"
_EXCHANGE_USER_AGENT = "GitHubCopilotChat/0.26.7"

_TOKEN_EXCHANGE_URL = "https://api.github.com/copilot_internal/v2/token"
_DEVICE_LOGIN_BASE = "https://github.com"
_DEVICE_VERIFICATION_URL = "https://github.com/login/device"
_DEVICE_CODE_EXPIRES_IN = 900
_DEVICE_CODE_POLL_INTERVAL = 5
_DEVICE_CODE_POLL_SAFETY_MARGIN = 3
_DEVICE_ERRORS = {
    "expired_token": ("expired", "Device code expired. Please try again."),
    "access_denied": ("denied", "Authorization was denied."),
}
_DEVICE_CODE_TERMINAL_ERRORS = {
    "expired_token": "  ✗ Device code expired. Please try again.",
    "access_denied": "  ✗ Authorization was denied.",
}

_COPILOT_AUTH_MAX_RESPONSE_BYTES = 64 * 1024
_EXCHANGE_MAX_ATTEMPTS = 3
_EXCHANGE_BACKOFF_BASE_SECONDS = 1.5
_EXCHANGE_FAILURE_TTL_TRANSIENT_SECONDS = 60.0
_EXCHANGE_FAILURE_TTL_PERMANENT_SECONDS = 1800.0
_EXCHANGE_PERMANENT_HTTP_STATUSES = frozenset({401, 403, 404})
_EXCHANGE_CACHE_MAX_ENTRIES = 64
_JWT_REFRESH_MARGIN_SECONDS = 120
_JWT_DISK_FILENAME = ".copilot_jwt.json"
_JWT_DISK_MAX_BYTES = 1_048_576
_DNS_GRACE_SECONDS = 5.0

_POOL_SOURCES = tuple(f"env:{v}" for v in COPILOT_ENV_VARS)
_EXPLICIT_POOL_SOURCES = frozenset({"manual", "device_code"})
COPILOT_PROVIDER_IDS = frozenset({PROVIDER_ID})

_STALE_CREDENTIAL_MARKERS = (
    "model_not_available_for_integrator",
    "not available for integrator",
    "model_not_supported",
    "the requested model is not supported",
)

_DUAL_RESPONSES_PREFIXES = ("mai-code-",)


# ── Small helpers ───────────────────────────────────────────────────────────────────────────────


def _parse_base_url(base_url: str):
    raw = (base_url or "").strip()
    return urlparse(raw if "://" in raw else f"//{raw}") if raw else None


def base_url_hostname(base_url: str) -> str:
    parsed = _parse_base_url(base_url)
    return (parsed.hostname or "").lower().rstrip(".") if parsed else ""


def base_url_host_matches(base_url: str, domain: str) -> bool:
    hostname = base_url_hostname(base_url)
    domain = (domain or "").strip().lower().rstrip(".")
    return bool(hostname and domain) and (hostname == domain or hostname.endswith("." + domain))


def is_copilot_host(base_url: str) -> bool:
    return base_url_host_matches(str(base_url or ""), _COPILOT_HOST)


def _origin(url: str) -> tuple[str, str, int]:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    return scheme, (parsed.hostname or "").lower(), parsed.port or (443 if scheme == "https" else 80)


class _NoCredentialHopRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and _origin(new.full_url) != _origin(req.full_url):
            for name in list(new.headers):
                if name.lower() == "authorization":
                    del new.headers[name]
            for name in list(new.unredirected_hdrs):
                if name.lower() == "authorization":
                    del new.unredirected_hdrs[name]
        return new


def _open_url(req: urllib.request.Request, *, timeout: float):
    return urllib.request.build_opener(_NoCredentialHopRedirect).open(req, timeout=timeout)


def _ask(prompt: str, *, secret: bool = False, cancel_msg: str | None = "\nCancelled."):
    try:
        return (getpass.getpass(prompt) if secret else input(prompt)).strip()
    except (KeyboardInterrupt, EOFError):
        if cancel_msg:
            print(cancel_msg)
        return None


def _is_auto_model(model: Optional[str]) -> bool:
    raw = str(model or "").strip().lower()
    if raw == AUTO_MODEL_ID:
        return True
    if "/" in raw:
        prefix, _, tail = raw.partition("/")
        return prefix in COPILOT_PROVIDER_IDS and tail.strip() == AUTO_MODEL_ID
    return False


# ── Activation guard ────────────────────────────────────────────────────────────────────────────

_user_flow: contextvars.ContextVar[bool] = contextvars.ContextVar("copilot_student_user_flow", default=False)


@contextlib.contextmanager
def copilot_user_flow():
    token = _user_flow.set(True)
    try:
        yield
    finally:
        _user_flow.reset(token)


def _selects_copilot(slot: Any) -> bool:
    return isinstance(slot, dict) and str(slot.get("provider") or "").strip().lower() in COPILOT_PROVIDER_IDS


def _chain(value: Any) -> list:
    return value if isinstance(value, list) else [value]


def _config_slots(cfg: dict):
    yield cfg.get("model")
    for name in cfg.get("fallback_providers") or ():
        if isinstance(name, str) and name.strip():
            yield {"provider": name}
    yield from _chain(cfg.get("fallback_model"))
    delegation = cfg.get("delegation")
    if isinstance(delegation, dict):
        yield delegation
        for backend in (delegation.get("backends") or {}).values():
            if isinstance(backend, dict) and isinstance(backend.get("options"), list):
                yield from backend["options"]
    auxiliary = cfg.get("auxiliary")
    if isinstance(auxiliary, dict):
        yield from auxiliary.values()
    moa = cfg.get("moa")
    if isinstance(moa, dict):
        for block in moa.values():
            if isinstance(block, dict):
                yield from block.get("models") or ()
                yield block.get("aggregator")


def _config_selects_copilot() -> bool:
    from hermes_cli.config import load_config

    cfg = load_config()
    if not isinstance(cfg, dict):
        return False
    return any(_selects_copilot(slot) for slot in _config_slots(cfg))


def _pool_has_explicit_row() -> bool:
    for entry in read_credential_pool(PROVIDER_ID):
        if isinstance(entry, dict) and str(entry.get("source") or "").split(":", 1)[-1] in _EXPLICIT_POOL_SOURCES:
            return True
    return False


def _copilot_env_token_set() -> bool:
    return bool((get_secret(_COPILOT_ONLY_ENV_VAR) or "").strip())


def copilot_explicitly_configured() -> bool:
    for check in (_copilot_env_token_set, _config_selects_copilot, _pool_has_explicit_row):
        try:
            if check():
                return True
        except Exception:
            logger.debug("copilot activation check %s failed", getattr(check, "__name__", check), exc_info=True)
    return False


def github_calls_allowed() -> bool:
    return _user_flow.get() or copilot_explicitly_configured()


# ── Credentials & token exchange ────────────────────────────────────────────────────────────────

_jwt_cache: dict[str, tuple[str, float, Optional[str]]] = {}
_exchange_failure_cache: dict[str, float] = {}
_exchange_locks: dict[str, threading.Lock] = {}
_exchange_locks_guard = threading.Lock()


def validate_copilot_token(token: str) -> tuple[bool, str]:
    token = token.strip()
    if not token:
        return False, "Empty token"
    if token.startswith(_CLASSIC_PAT_PREFIX):
        return False, (
            "Classic Personal Access Tokens (ghp_*) are not supported by the "
            "Copilot API. Use one of:\n"
            "  → `hermes auth add copilot-student` to sign in with GitHub (device code)\n"
            "  → A fine-grained PAT (github_pat_*) with Copilot Requests permission"
        )
    if not token.startswith(_SUPPORTED_PREFIXES):
        return False, (
            "Unsupported GitHub token format for the Copilot API. "
            f"Supported token prefixes: {', '.join(_SUPPORTED_PREFIXES)}."
        )
    return True, "OK"


def _is_fine_grained_pat(token: str) -> bool:
    return str(token or "").strip().startswith(_PAT_PREFIX)


def _is_raw_github_token(token: str) -> bool:
    return str(token or "").strip().startswith(("gho_", "ghu_"))


def _env_attribution_token() -> str:
    for env_var in COPILOT_ENV_VARS:
        val = (get_secret(env_var) or "").strip()
        if val:
            return val
    return ""


def resolve_copilot_token() -> tuple[str, str]:
    for env_var in COPILOT_ENV_VARS:
        val = (get_secret(env_var) or "").strip()
        if not val:
            continue
        valid, msg = validate_copilot_token(val)
        if valid:
            return val, env_var
        logger.warning("Token from %s is not supported: %s", env_var, msg)
    return "", ""


def _read_copilot_auth_body(resp) -> dict:
    raw = resp.read(_COPILOT_AUTH_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _COPILOT_AUTH_MAX_RESPONSE_BYTES:
        raise ValueError(f"Copilot auth response exceeds {_COPILOT_AUTH_MAX_RESPONSE_BYTES} bytes")
    return json.loads(raw.decode())


def _post_form(url: str, fields: dict, timeout: float) -> dict:
    req = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(fields).encode(),
        headers={
            "Accept": "application/json",
            "User-Agent": "HermesAgent/1.0",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return _read_copilot_auth_body(resp)


def copilot_device_code_login(*, host: str = "github.com", timeout_seconds: float = 300) -> Optional[str]:
    domain = host.rstrip("/")
    try:
        device_data = _post_form(
            f"https://{domain}/login/device/code",
            {"client_id": COPILOT_OAUTH_CLIENT_ID, "scope": "read:user"},
            15,
        )
    except Exception as exc:
        logger.error("Failed to initiate device authorization: %s", exc)
        print(f"  ✗ Failed to start device authorization: {exc}")
        return None

    verification_uri = device_data.get("verification_uri", _DEVICE_VERIFICATION_URL)
    user_code = device_data.get("user_code", "")
    device_code = device_data.get("device_code", "")
    interval = max(device_data.get("interval", _DEVICE_CODE_POLL_INTERVAL), 1)
    if not device_code or not user_code:
        print("  ✗ GitHub did not return a device code.")
        return None
    print(f"\n  Open this URL in your browser: {verification_uri}\n  Enter this code: {user_code}\n")
    print("  Waiting for authorization...", end="", flush=True)
    poll_fields = {
        "client_id": COPILOT_OAUTH_CLIENT_ID,
        "device_code": device_code,
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
    }
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        time.sleep(interval + _DEVICE_CODE_POLL_SAFETY_MARGIN)
        try:
            result = _post_form(f"https://{domain}/login/oauth/access_token", poll_fields, 10)
        except Exception:
            print(".", end="", flush=True)
            continue
        if result.get("access_token"):
            print(" ✓")
            return result["access_token"]
        error = result.get("error", "")
        if error == "slow_down":
            server_interval = result.get("interval")
            is_num = isinstance(server_interval, (int, float)) and server_interval > 0
            interval = int(server_interval) if is_num else interval + 5
        if error in ("authorization_pending", "slow_down"):
            print(".", end="", flush=True)
            continue
        if error:
            print("\n" + _DEVICE_CODE_TERMINAL_ERRORS.get(error, f"  ✗ Authorization failed: {error}"))
            return None
    print("\n  ✗ Timed out waiting for authorization.")
    return None


def _token_fingerprint(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode()).hexdigest()[:16]


def _token_exchange_url() -> str:
    host = (get_secret("COPILOT_GH_HOST") or "").strip().rstrip("/")
    if not host or host.lower() == "github.com":
        return _TOKEN_EXCHANGE_URL
    if host.startswith(("https://", "http://")):
        host = host.split("://", 1)[1]
    return f"https://api.{host}/copilot_internal/v2/token"


def _prune_exchange_caches() -> None:
    now = time.time()
    for fp, entry in list(_jwt_cache.items()):
        if not isinstance(entry, tuple) or len(entry) < 2 or now >= float(entry[1] or 0):
            _jwt_cache.pop(fp, None)
    for fp, deadline in list(_exchange_failure_cache.items()):
        if now >= float(deadline or 0):
            _exchange_failure_cache.pop(fp, None)
    with _exchange_locks_guard:
        if len(_exchange_locks) <= _EXCHANGE_CACHE_MAX_ENTRIES:
            return
        keep = set(_jwt_cache) | set(_exchange_failure_cache)
        for fp, lock in list(_exchange_locks.items()):
            if len(_exchange_locks) <= _EXCHANGE_CACHE_MAX_ENTRIES:
                break
            if fp not in keep and not lock.locked():
                _exchange_locks.pop(fp, None)


def _exchange_lock_for(fp: str) -> threading.Lock:
    _prune_exchange_caches()
    with _exchange_locks_guard:
        lock = _exchange_locks.get(fp)
        if lock is None:
            lock = _exchange_locks[fp] = threading.Lock()
        return lock


def _jwt_disk_path() -> Optional[Path]:
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home()) / _JWT_DISK_FILENAME
    except Exception:
        return None


def _read_jwt_store(path: Path) -> Optional[dict]:
    if not path.exists():
        return None
    try:
        if path.stat().st_size > _JWT_DISK_MAX_BYTES:
            return None
        loaded = json.loads(path.read_text(encoding="utf-8-sig"))
        return loaded if isinstance(loaded, dict) else None
    except Exception as exc:
        logger.debug("Failed to read persisted Copilot JWT store: %s", exc)
        return None


def _with_jwt_store(verb: str, op):
    path = _jwt_disk_path()
    if not path:
        return None
    try:
        return op(path, _read_jwt_store(path))
    except Exception as exc:
        logger.debug("Failed to %s Copilot JWT: %s", verb, exc)
        return None


def _evict_persisted_jwt(fp: str, *, only_token: Optional[str] = None) -> None:
    def _evict(path, store):
        entry = (store or {}).get(fp)
        if entry is None or (only_token is not None and (not isinstance(entry, dict) or entry.get("api_token") != only_token)):
            return
        del store[fp]
        atomic_json_write(path, store, indent=None, mode=0o600)

    _with_jwt_store("evict cached", _evict)


def _load_jwt_from_disk(fp: str) -> Optional[tuple[str, float, Optional[str]]]:
    def _load(path, store):
        entry = (store or {}).get(fp)
        if not isinstance(entry, dict):
            return None
        api_token = entry.get("api_token", "")
        expires_at = float(entry.get("expires_at", 0) or 0)
        return (api_token, expires_at, entry.get("base_url")) if api_token and expires_at else None

    return _with_jwt_store("load persisted", _load)


def _save_jwt_to_disk(fp: str, api_token: str, expires_at: float, base_url: Optional[str]) -> None:
    def _save(path, store):
        now = time.time()
        kept = {
            k: v
            for k, v in (store or {}).items()
            if isinstance(v, dict) and float(v.get("expires_at", 0) or 0) > now
        }
        kept[fp] = {"api_token": api_token, "expires_at": expires_at, "base_url": base_url}
        atomic_json_write(path, kept, indent=None, mode=0o600)

    _with_jwt_store("persist", _save)


def evict_cached_exchanged_token(raw_token: str) -> None:
    if not raw_token:
        return
    fp = _token_fingerprint(raw_token)
    _jwt_cache.pop(fp, None)
    _exchange_failure_cache.pop(fp, None)
    _evict_persisted_jwt(fp)


def _urlopen_bounded(req, timeout: float):
    box: dict = {}
    abandoned = threading.Event()

    def _worker() -> None:
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
        except BaseException as exc:
            box["exc"] = exc
            return
        if abandoned.is_set():
            with contextlib.suppress(Exception):
                resp.close()
            return
        box["resp"] = resp

    t = threading.Thread(target=_worker, name="copilot-token-exchange", daemon=True)
    t.start()
    t.join(timeout + _DNS_GRACE_SECONDS)
    if t.is_alive():
        abandoned.set()
        raise TimeoutError(
            f"copilot token exchange exceeded hard cap of {timeout + _DNS_GRACE_SECONDS:.0f}s"
        )
    if "exc" in box:
        raise box["exc"]
    if "resp" not in box:
        raise TimeoutError("copilot token exchange worker died without result")
    return box["resp"]


def _fetch_exchange_with_retry(req, timeout: float, fp: str) -> dict:
    last_exc: Optional[Exception] = None
    permanent_failure = False
    for attempt in range(1, _EXCHANGE_MAX_ATTEMPTS + 1):
        try:
            with _urlopen_bounded(req, timeout) as resp:
                data = _read_copilot_auth_body(resp)
            _exchange_failure_cache.pop(fp, None)
            return data
        except Exception as exc:
            last_exc = exc
            status = getattr(exc, "code", None) or getattr(exc, "status", None)
            permanent_failure = status in _EXCHANGE_PERMANENT_HTTP_STATUSES
            if permanent_failure:
                break
            if attempt < _EXCHANGE_MAX_ATTEMPTS:
                time.sleep(_EXCHANGE_BACKOFF_BASE_SECONDS * attempt)
    _exchange_failure_cache[fp] = time.time() + (
        _EXCHANGE_FAILURE_TTL_PERMANENT_SECONDS if permanent_failure else _EXCHANGE_FAILURE_TTL_TRANSIENT_SECONDS
    )
    raise ValueError(f"Copilot token exchange failed after {_EXCHANGE_MAX_ATTEMPTS} attempts: {last_exc}") from last_exc


def _cache_entry_fresh(cached) -> bool:
    return bool(cached) and time.time() < cached[1] - _JWT_REFRESH_MARGIN_SECONDS


def _derive_base_url_from_proxy_ep(token: str) -> Optional[str]:
    m = re.search(r"(?:^|;)\s*proxy-ep=([^;\s]+)", token)
    if not m:
        return None
    proxy_ep = re.sub(r"^https?://", "", m.group(1), count=1).rstrip("/")
    proxy_ep = re.sub(r"^proxy\.", "api.", proxy_ep, count=1)
    return f"https://{proxy_ep}"


def exchange_copilot_token(raw_token: str, *, timeout: float = 10.0) -> tuple[str, float, Optional[str]]:
    fp = _token_fingerprint(raw_token)
    cached = _jwt_cache.get(fp)
    if _cache_entry_fresh(cached):
        return cached
    fail_until = _exchange_failure_cache.get(fp, 0.0)
    if time.time() < fail_until:
        raise ValueError(f"Copilot token exchange recently failed; skipping for {int(fail_until - time.time())}s")
    with _exchange_lock_for(fp):
        for lookup in (_jwt_cache.get, _load_jwt_from_disk):
            cached = lookup(fp)
            if _cache_entry_fresh(cached):
                _jwt_cache[fp] = cached
                return cached
        fail_until = _exchange_failure_cache.get(fp, 0.0)
        if time.time() < fail_until:
            raise ValueError(f"Copilot token exchange recently failed; skipping for {int(fail_until - time.time())}s")
        req = urllib.request.Request(
            _token_exchange_url(),
            method="GET",
            headers={
                "Authorization": f"token {raw_token}",
                "User-Agent": _EXCHANGE_USER_AGENT,
                "Accept": "application/json",
                "Editor-Version": _EDITOR_VERSION,
            },
        )
        data = _fetch_exchange_with_retry(req, timeout, fp)
        api_token = data.get("token", "")
        if not api_token:
            raise ValueError("Copilot token exchange returned empty token")
        expires_at = float(data.get("expires_at") or 0) or time.time() + 1800
        endpoints = data.get("endpoints")
        base_url: Optional[str] = (
            str(endpoints.get("api") or "").strip().rstrip("/") if isinstance(endpoints, dict) else ""
        ) or _derive_base_url_from_proxy_ep(api_token)
        _jwt_cache[fp] = (api_token, expires_at, base_url)
        _save_jwt_to_disk(fp, api_token, expires_at, base_url)
        return api_token, expires_at, base_url


def get_copilot_api_token(raw_token: str) -> tuple[str, Optional[str]]:
    if not raw_token or _is_fine_grained_pat(raw_token):
        return raw_token, None
    try:
        api_token, _, base_url = exchange_copilot_token(raw_token)
        return api_token, base_url
    except Exception as exc:
        logger.debug("Copilot token exchange failed, using raw token: %s", exc)
        return raw_token, None


def copilot_request_headers(
    *, is_agent_turn: bool = True, is_vision: bool = False, token: str = ""
) -> dict[str, str]:
    is_pat = _is_fine_grained_pat(token or _env_attribution_token())
    headers: dict[str, str] = {
        "Editor-Version": _PAT_EDITOR_VERSION if is_pat else _EDITOR_VERSION,
        "User-Agent": "HermesAgent/1.0",
        "Copilot-Integration-Id": _PAT_INTEGRATION_ID if is_pat else "vscode-chat",
        "Openai-Intent": "conversation-edits",
        "x-initiator": "agent" if is_agent_turn else "user",
        "X-GitHub-Api-Version": _GITHUB_API_VERSION,
    }
    if is_vision:
        headers["Copilot-Vision-Request"] = "true"
    return headers


def _pool_token() -> tuple[str, str]:
    entry = load_pool(PROVIDER_ID).peek()
    token = str(getattr(entry, "access_token", "") or "").strip() if entry is not None else ""
    return (token, f"credential_pool:{PROVIDER_ID}") if token else ("", "")


def _resolve_active_raw_token() -> tuple[str, str]:
    token, source = resolve_copilot_token()
    if token:
        return token, source
    return _pool_token()


def _refresh_exchanged_token() -> Optional[tuple[str, Optional[str]]]:
    _clear_auto_routes()
    try:
        new_token, token_source = _resolve_active_raw_token()
    except Exception as exc:
        logger.debug("Copilot credential refresh failed: %s", exc)
        return None
    new_token = new_token.strip() if isinstance(new_token, str) else ""
    if not new_token:
        return None
    enterprise_base_url: Optional[str] = None
    try:
        evict_cached_exchanged_token(new_token)
        api_token, exchanged_base_url = get_copilot_api_token(new_token)
        if isinstance(api_token, str) and api_token.strip():
            new_token, enterprise_base_url = api_token.strip(), exchanged_base_url
    except Exception as exc:
        logger.debug("Copilot 401 re-exchange failed, using resolved token: %s", exc)
    logger.info("Copilot credentials refreshed from %s", token_source)
    return new_token, enterprise_base_url


def _reexchange_stale_token() -> Optional[tuple[str, Optional[str]]]:
    _clear_auto_routes()
    try:
        raw_token, token_source = _resolve_active_raw_token()
        if not isinstance(raw_token, str) or not raw_token.strip():
            return None
        raw_token = raw_token.strip()
        evict_cached_exchanged_token(raw_token)
        api_token, enterprise_base_url = get_copilot_api_token(raw_token)
    except Exception as exc:
        logger.debug("Copilot stale-credential recovery failed: %s", exc)
        return None
    if not isinstance(api_token, str) or not api_token.strip():
        return None
    if api_token == raw_token and not enterprise_base_url:
        return None
    logger.info("Copilot credentials re-exchanged after stale-credential refusal (source=%s)", token_source)
    return api_token.strip(), enterprise_base_url


def _revalidate_in_memory_token() -> Optional[tuple[str, Optional[str]]]:
    _clear_auto_routes()
    raw_token, _ = _resolve_active_raw_token()
    if not str(raw_token or "").strip():
        return None
    if _is_fine_grained_pat(raw_token):
        return raw_token, None
    fp = _token_fingerprint(raw_token)
    failed = _jwt_cache.pop(fp, None) or _load_jwt_from_disk(fp)
    if failed:
        _evict_persisted_jwt(fp, only_token=failed[0])
    api_token, _expires_at, base_url = exchange_copilot_token(raw_token)
    return api_token, base_url


_RUNTIME_REFRESHERS = {
    "unauthorized": _refresh_exchanged_token,
    "stale": _reexchange_stale_token,
    "auxiliary_unauthorized": _revalidate_in_memory_token,
}


class CopilotCredentialsMixin:
    def resolve_api_key_secret(self) -> tuple[str, str]:
        try:
            token, source = resolve_copilot_token()
            if not token:
                token, source = _pool_token()
            if not token:
                return "", ""
            if not validate_copilot_token(token)[0] or not github_calls_allowed():
                return token, source
            api_token, _ = get_copilot_api_token(token)
            return api_token, source
        except Exception:
            pass
        return "", ""

    def runtime_base_url(self, *, api_key: str, default: str, env_url: str) -> str:
        del api_key
        base_url = env_url.rstrip("/") if env_url else default
        try:
            raw_token, _ = _resolve_active_raw_token()
            if raw_token and github_calls_allowed():
                resolved = (get_copilot_api_token(raw_token)[1] or "").strip()
                if resolved:
                    base_url = resolved
        except Exception as exc:
            logger.debug("Copilot base URL resolution fell back to default: %s", exc)
        return base_url

    def prepare_pool_entry(self, entry: Any, api_key: str) -> str:
        if not api_key or not validate_copilot_token(api_key)[0]:
            return api_key
        api_token, enterprise_base_url = get_copilot_api_token(api_key)
        entry.access_token = api_token
        if enterprise_base_url:
            entry.base_url = enterprise_base_url
        return api_token

    def seed_pool_credentials(self, *, suppressed_sources: frozenset, explicitly_configured: bool) -> list[dict]:
        del explicitly_configured
        try:
            if all(s in suppressed_sources for s in _POOL_SOURCES):
                return []
            token, source = resolve_copilot_token()
            if not token:
                return []
            source_name = f"env:{source}"
            if source_name in suppressed_sources:
                return []
            if not github_calls_allowed():
                api_token, enterprise_base_url = token, None
            else:
                api_token, enterprise_base_url = get_copilot_api_token(token)
            return [{
                "source": source_name,
                "access_token": api_token,
                "base_url": enterprise_base_url,
                "label": source,
            }]
        except Exception as exc:
            logger.debug("Copilot token seed failed: %s", exc)
            return []

    def remove_credential_source(self, source: str) -> Optional[tuple[tuple[str, ...], tuple[str, ...]]]:
        if not source.startswith("env:"):
            return None
        return _POOL_SOURCES, (
            "Suppressed all copilot-student env token sources — they will not be re-seeded.",
            "Note: Your shell environment is unchanged.",
            "Run `hermes auth add copilot-student` to re-enable if needed.",
        )

    def refresh_runtime_credentials(self, *, reason: str) -> Optional[tuple[str, Optional[str]]]:
        refresher = _RUNTIME_REFRESHERS.get(reason)
        return refresher() if refresher else None

    def credential_refresh_notice(self, *, reason: str) -> str:
        if reason == "stale":
            return "Copilot credential re-exchanged after a stale-credential refusal (403 forbidden / 400 model_not_available). Retrying request..."
        return "Copilot credentials refreshed after 401. Retrying request..." if reason == "unauthorized" else ""

    def is_stale_credential_error(self, *, status_code: Optional[int], message: str) -> bool:
        lowered = (message or "").lower()
        if status_code == 403 and ("forbidden" in lowered or "permission denied" in lowered):
            return True
        if status_code != 400 and "error code: 400" not in lowered:
            return False
        return any(marker in lowered for marker in _STALE_CREDENTIAL_MARKERS)

    def missing_credentials_hint(self) -> str:
        return "Run `hermes auth add copilot-student` to sign in."


# ── Wire & Responses protocol mixins ────────────────────────────────────────────────────────────


def _requires_responses_api(model_id: str) -> bool:
    lower = (model_id or "").strip().lower()
    if not lower or _is_auto_model(lower):
        return False
    if lower.startswith(("grok-", *_DUAL_RESPONSES_PREFIXES)):
        return True
    match = re.match(r"^gpt-(\d+)(?:[.\-]|$)", lower)
    return bool(match) and int(match.group(1)) >= 5 and not lower.startswith("gpt-5-mini")


class CopilotWireMixin:
    def api_mode_for_model(self, model: str, *, api_key: str | None = None) -> str | None:
        del model, api_key
        return "chat_completions"

    def client_headers(
        self, *, base_url: str, api_key: str = "", has_images: bool = False
    ) -> dict[str, str] | None:
        if not is_copilot_host(base_url):
            return None
        return copilot_request_headers(is_agent_turn=True, is_vision=has_images, token=api_key)

    def request_headers(self, *, base_url: str, model: str = "", user_initiated: bool = False) -> dict[str, str]:
        del model
        if user_initiated and any(base_url_host_matches(base_url, h) for h in _INITIATOR_HOSTS):
            return {"x-initiator": "user"}
        return {}

    def max_tokens_param(self, *, base_url: str, model: str = "") -> str | None:
        del model
        host = base_url_hostname(str(base_url or "")) or ""
        return "max_completion_tokens" if host.endswith("." + _COPILOT_HOST) else None


def _is_connection_bound_replay_error(status_code: int | None, message: str) -> bool:
    return status_code == 401 and "input item does not belong to this connection" in (message or "").lower()


def _classify_responses_error(error, *, status_code, error_code, message, body, model):
    del error_code, message, model
    if isinstance(body, dict) and body:
        nested = body.get("error")
        detail = nested.get("message") if isinstance(nested, dict) else body.get("message")
    else:
        detail = getattr(error, "message", "")
    if isinstance(detail, str) and _is_connection_bound_replay_error(status_code, detail):
        return {
            "reason": "invalid_encrypted_content",
            "retryable": False,
            "should_rotate_credential": False,
            "should_fallback": False,
        }
    return None


RESPONSES_PROFILE_FIELDS: dict[str, Any] = {
    "classify_api_error": _classify_responses_error,
    "responses_replay_item_ids": False,
    "responses_prompt_cache_key": False,
    "responses_issuer_kind": "github_responses",
    "responses_trusts_completed_status": False,
    "responses_native_compaction": False,
    "responses_profile_reasoning": True,
    "message_carrier_opaque": "reasoning_opaque",
    "message_carrier_text": "reasoning_text",
    "replays_tool_call_signatures": True,
}


class CopilotResponsesMixin:
    def is_stale_credential_error(self, *, status_code: int | None, message: str) -> bool:
        if _is_connection_bound_replay_error(status_code, message):
            return False
        return super().is_stale_credential_error(status_code=status_code, message=message)

    def replay_message_carriers(self, values: dict[str, Any], *, model: str | None, base_url: str) -> dict[str, Any]:
        del model
        if not is_copilot_host(base_url) or not values.get("reasoning_opaque"):
            return {}
        out = {"reasoning_opaque": values["reasoning_opaque"]}
        if values.get("reasoning_text"):
            out["reasoning_text"] = values["reasoning_text"]
        return out

    def replays_function_thought_signature(self, *, model: str | None, base_url: str) -> bool:
        del model
        return is_copilot_host(base_url)


# ── Auto router (POST /auto) & client wrapper ───────────────────────────────────────────────────

_AUTO_ROUTES_LOCK = threading.Lock()
_AUTO_ROUTES: dict[tuple[str, bool], dict[str, Any]] = {}


def _clear_auto_routes() -> None:
    with _AUTO_ROUTES_LOCK:
        _AUTO_ROUTES.clear()


def _current_session_key(kwargs: dict[str, Any]) -> tuple[str, bool]:
    sid = ""
    try:
        from hermes_logging import _session_context

        sid = str(getattr(_session_context, "session_id", None) or "").strip()
    except Exception:
        sid = ""
    if not sid:
        sid = str(kwargs.get("prompt_cache_key") or "").strip() or "default"
    return sid, bool(kwargs.get("tools"))


def _extract_auto_prompt(messages: Any) -> tuple[str, bool]:
    if not isinstance(messages, list):
        return "", False
    last_user = None
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            last_user = msg
            break
    if last_user is None:
        return "", False
    content = last_user.get("content")
    if isinstance(content, str):
        return content, False
    if not isinstance(content, list):
        return "", False
    text_parts: list[str] = []
    has_image = False
    for part in content:
        if not isinstance(part, dict):
            continue
        ptype = str(part.get("type") or "").strip().lower()
        if ptype in ("text", "input_text") and isinstance(part.get("text"), str):
            text_parts.append(part["text"])
        elif ptype in ("image", "image_url", "input_image"):
            has_image = True
    return "\n".join(text_parts), has_image


def _call_auto_endpoint(
    *,
    base_url: str,
    api_key: str,
    prompt: str,
    has_image: bool,
    timeout: float = 15.0,
) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}/auto"
    payload: dict[str, Any] = {"prompt": prompt}
    if has_image:
        payload["has_image"] = True
    headers = {
        **copilot_request_headers(is_agent_turn=False, is_vision=has_image, token=api_key),
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-GitHub-Api-Version": _GITHUB_API_VERSION,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers=headers,
    )
    try:
        with _open_url(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = ""
        with contextlib.suppress(Exception):
            body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Copilot Auto routing failed: HTTP {exc.code} {body}".strip()) from exc
    if not isinstance(data, dict):
        raise RuntimeError("Copilot Auto routing: unexpected non-object response")
    selected = data.get("selected_model")
    model = selected.get("id") if isinstance(selected, dict) else None
    session_token = data.get("session_token")
    expires_at = data.get("expires_at")
    if not isinstance(model, str) or not model or not isinstance(session_token, str) or not session_token:
        raise RuntimeError("Copilot Auto routing: unexpected response")
    if not isinstance(expires_at, (int, float)):
        expires_at = time.time() + 1800
    return {
        "model": model,
        "session_token": session_token,
        "account": api_key,
        "until": float(expires_at) - AUTO_REFRESH_MARGIN_SECONDS,
    }


def _resolve_auto_route(
    *,
    base_url: str,
    api_key: str,
    kwargs: dict[str, Any],
    force_refresh: bool = False,
) -> tuple[dict[str, Any], bool]:
    key = _current_session_key(kwargs)
    messages = kwargs.get("messages")
    msg_count = len(messages) if isinstance(messages, list) else 0
    now = time.time()

    if not force_refresh:
        with _AUTO_ROUTES_LOCK:
            cached = _AUTO_ROUTES.get(key)
            if (
                cached is not None
                and cached["until"] > now
                and cached["account"] == api_key
                and msg_count >= int(cached.get("msg_count", 0))
            ):
                cached["msg_count"] = msg_count
                return cached, True

    prompt, has_image = _extract_auto_prompt(messages)
    route = _call_auto_endpoint(base_url=base_url, api_key=api_key, prompt=prompt, has_image=has_image)
    route["msg_count"] = msg_count
    with _AUTO_ROUTES_LOCK:
        _AUTO_ROUTES[key] = route
    return route, False


def _invalidate_auto_route(kwargs: dict[str, Any]) -> None:
    key = _current_session_key(kwargs)
    with _AUTO_ROUTES_LOCK:
        _AUTO_ROUTES.pop(key, None)


def _is_session_token_error(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    if status is None:
        resp = getattr(exc, "response", None)
        status = getattr(resp, "status_code", None)
    text = str(exc).lower()
    if status in (401, 403):
        return True
    return "session_token" in text or "copilot-session-token" in text


def _should_use_max_completion_tokens(model: str) -> bool:
    m = (model or "").strip().lower().rsplit("/", 1)[-1]
    return m.startswith(("gpt-4o", "gpt-4.1", "gpt-5", "o1", "o3", "o4"))


class _ResponsesToChatStream:
    """Adapt an OpenAI Responses SSE stream into ChatCompletionChunk-shaped objects."""

    def __init__(self, event_stream: Any, *, model: str, wire_aliases: dict[str, str]):
        self._stream = event_stream
        self._model = model
        self._wire_aliases = wire_aliases
        self._iter = iter(event_stream)
        self._response_id: Optional[str] = None
        self._tool_indices: dict[str, int] = {}
        self._saw_tool_calls = False

    @property
    def response(self) -> Any:
        return getattr(self._stream, "response", None)

    def close(self) -> None:
        close_fn = getattr(self._stream, "close", None)
        if callable(close_fn):
            close_fn()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def __iter__(self):
        return self

    def _chunk(
        self,
        *,
        delta: Optional[Any] = None,
        finish_reason: Optional[str] = None,
        usage: Optional[Any] = None,
    ) -> Any:
        choice = SimpleNamespace(index=0, delta=delta or SimpleNamespace(), finish_reason=finish_reason)
        return SimpleNamespace(
            id=self._response_id,
            model=self._model,
            choices=[choice],
            usage=usage,
        )

    def __next__(self) -> Any:
        while True:
            event = next(self._iter)
            etype = getattr(event, "type", "") or ""
            if etype == "response.created":
                resp = getattr(event, "response", None)
                if resp is not None and getattr(resp, "id", None):
                    self._response_id = resp.id
                continue
            if etype == "response.output_text.delta":
                delta = getattr(event, "delta", "")
                if delta:
                    return self._chunk(delta=SimpleNamespace(content=delta))
                continue
            if etype in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
                delta = getattr(event, "delta", "")
                if delta:
                    return self._chunk(delta=SimpleNamespace(content=None, reasoning_content=delta))
                continue
            if etype == "response.output_item.added":
                item = getattr(event, "item", None)
                if getattr(item, "type", None) == "function_call":
                    item_id = getattr(item, "id", None) or getattr(item, "call_id", "") or str(len(self._tool_indices))
                    call_id = getattr(item, "call_id", None) or item_id
                    idx = self._tool_indices.setdefault(item_id, len(self._tool_indices))
                    self._saw_tool_calls = True
                    raw_name = getattr(item, "name", "") or ""
                    name = self._wire_aliases.get(raw_name, raw_name)
                    tc = SimpleNamespace(
                        index=idx,
                        id=call_id,
                        type="function",
                        function=SimpleNamespace(name=name, arguments=""),
                    )
                    return self._chunk(delta=SimpleNamespace(content=None, tool_calls=[tc]))
                continue
            if etype == "response.function_call_arguments.delta":
                item_id = getattr(event, "item_id", "") or ""
                idx = self._tool_indices.get(item_id)
                if idx is None and self._tool_indices:
                    idx = len(self._tool_indices) - 1
                if idx is None:
                    idx = 0
                delta = getattr(event, "delta", "") or ""
                if delta:
                    tc = SimpleNamespace(
                        index=idx,
                        id=None,
                        type=None,
                        function=SimpleNamespace(name=None, arguments=delta),
                    )
                    return self._chunk(delta=SimpleNamespace(content=None, tool_calls=[tc]))
                continue
            if etype == "response.failed":
                resp = getattr(event, "response", None)
                err = getattr(resp, "error", None)
                msg = getattr(err, "message", None) or str(err or "Responses stream failed")
                raise RuntimeError(msg)
            if etype in ("response.completed", "response.incomplete"):
                resp = getattr(event, "response", None)
                usage_obj = None
                resp_usage = getattr(resp, "usage", None)
                if resp_usage is not None:
                    inp = getattr(resp_usage, "input_tokens", 0) or 0
                    out = getattr(resp_usage, "output_tokens", 0) or 0
                    tot = getattr(resp_usage, "total_tokens", 0) or (inp + out)
                    usage_obj = SimpleNamespace(prompt_tokens=inp, completion_tokens=out, total_tokens=tot)
                finish = "tool_calls" if self._saw_tool_calls else ("length" if etype == "response.incomplete" else "stop")
                return self._chunk(delta=SimpleNamespace(content=None), finish_reason=finish, usage=usage_obj)


class _CopilotCompletionsProxy:
    def __init__(self, real_client: Any, api_key: str, base_url: str):
        self._real = real_client
        self._api_key = api_key
        self._base_url = base_url

    def _call_responses(self, patched: dict[str, Any], selected_model: str) -> Any:
        from agent.auxiliary_client import _CodexCompletionsAdapter
        from agent.sdk_transform_bypass import bypass_sdk_request_transform

        adapter = _CodexCompletionsAdapter(self._real, selected_model)
        if not patched.get("stream"):
            return adapter.create(**patched)
        resp_kwargs, _, _ = adapter._build_responses_kwargs(patched)
        wire_aliases = resp_kwargs.pop("_wire_aliases", None) or {}
        resp_kwargs.pop("_issuer_kind", None)
        stream_kwargs = bypass_sdk_request_transform({**resp_kwargs, "stream": True})
        event_stream = self._real.responses.create(**stream_kwargs)
        return _ResponsesToChatStream(event_stream, model=selected_model, wire_aliases=wire_aliases)

    def _call_chat_completions(self, patched: dict[str, Any], selected_model: str) -> Any:
        from agent.sdk_transform_bypass import bypass_chat_sdk_request_transform

        if "max_tokens" in patched and "max_completion_tokens" not in patched and _should_use_max_completion_tokens(selected_model):
            patched["max_completion_tokens"] = patched.pop("max_tokens")
        patched = bypass_chat_sdk_request_transform(patched, self._real)
        return self._real.chat.completions.create(**patched)

    def _dispatch_routed(self, kwargs: dict[str, Any], route: dict[str, Any]) -> Any:
        selected_model = route["model"]
        patched = dict(kwargs)
        patched["model"] = selected_model
        headers = dict(patched.get("extra_headers") or {})
        headers["Copilot-Session-Token"] = route["session_token"]
        patched["extra_headers"] = headers
        if _requires_responses_api(selected_model):
            return self._call_responses(patched, selected_model)
        return self._call_chat_completions(patched, selected_model)

    def create(self, **kwargs: Any) -> Any:
        if not _is_auto_model(kwargs.get("model")):
            raise ValueError(f"{PROVIDER_ID} only supports model '{AUTO_MODEL_ID}' (got {kwargs.get('model')!r})")

        route, from_cache = _resolve_auto_route(
            base_url=self._base_url,
            api_key=self._api_key,
            kwargs=kwargs,
        )
        try:
            return self._dispatch_routed(kwargs, route)
        except Exception as exc:
            if not (from_cache and _is_session_token_error(exc)):
                raise
            _invalidate_auto_route(kwargs)
            fresh_route, _ = _resolve_auto_route(
                base_url=self._base_url,
                api_key=self._api_key,
                kwargs=kwargs,
                force_refresh=True,
            )
            return self._dispatch_routed(kwargs, fresh_route)


class _AsyncCopilotCompletionsProxy:
    def __init__(self, sync_completions: _CopilotCompletionsProxy):
        self._sync = sync_completions

    async def create(self, **kwargs: Any) -> Any:
        result = await asyncio.to_thread(self._sync.create, **kwargs)
        if kwargs.get("stream"):
            return self._async_stream(result)
        return result

    async def _async_stream(self, iterator: Any) -> Any:
        sentinel = object()
        while True:
            chunk = await asyncio.to_thread(next, iterator, sentinel)
            if chunk is sentinel:
                break
            yield chunk


class AsyncCopilotAutoClient:
    def __init__(self, sync_client: "CopilotAutoClient"):
        self._sync = sync_client
        self._real_client = sync_client._real
        self.api_key = sync_client.api_key
        self.base_url = sync_client.base_url
        self.chat = SimpleNamespace(completions=_AsyncCopilotCompletionsProxy(sync_client.chat.completions))

    async def close(self) -> None:
        await asyncio.to_thread(self._sync.close)


class CopilotAutoClient:
    """OpenAI-compatible client wrapper that resolves Copilot Auto routes before inference."""

    HERMES_ASYNC_CLIENT = AsyncCopilotAutoClient

    def __init__(self, real_client: Any, *, api_key: str, base_url: str):
        self._real = real_client
        self._real_client = real_client
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self.chat = SimpleNamespace(completions=_CopilotCompletionsProxy(real_client, api_key, self._base_url))

    @property
    def api_key(self) -> str:
        return self._real.api_key

    @property
    def base_url(self) -> Any:
        return self._real.base_url

    @property
    def responses(self) -> Any:
        return self._real.responses

    @property
    def _client(self) -> Any:
        return getattr(self._real, "_client", None)

    def close(self) -> None:
        self._real.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


# ── Setup & auth flows ──────────────────────────────────────────────────────────────────────────


def _copilot_api_key() -> tuple[str, str]:
    raw, source = _resolve_active_raw_token()
    if not raw:
        return "", ""
    if not validate_copilot_token(raw)[0]:
        return raw, source
    return get_copilot_api_token(raw)[0], source


def _copilot_obtain_token() -> bool:
    from hermes_cli.config import save_env_value

    print("  No GitHub Copilot token found.")
    print("  Sign in with GitHub or set COPILOT_GITHUB_TOKEN / GH_TOKEN / GITHUB_TOKEN.")
    print()
    choice = _ask("  Sign in with GitHub in your browser? [Y/n] (or 't' to enter a token): ", cancel_msg=None)
    if choice is None:
        return False
    choice = choice.lower()
    if choice in ("", "y", "yes"):
        token = copilot_device_code_login()
        if not token:
            return False
        save_env_value(_COPILOT_ONLY_ENV_VAR, token)
        print("  ✓ GitHub Copilot token saved to ~/.hermes/.env")
        return True
    if choice == "t":
        token = _ask("  Paste GitHub token (gho_*, ghu_*, or github_pat_*): ", secret=True, cancel_msg=None)
        if not token:
            print("  Cancelled.")
            return False
        valid, msg = validate_copilot_token(token)
        if not valid:
            print(f"  ✗ {msg}")
            return False
        save_env_value(_COPILOT_ONLY_ENV_VAR, token)
        print("  ✓ Token saved to ~/.hermes/.env")
        return True
    print("  Aborted.")
    return False


def model_flow_copilot(config, current_model: str = "", args=None):
    del config, current_model, args
    from hermes_cli.model_setup import persist_model_selection

    with copilot_user_flow():
        print("\n── GitHub Copilot Auto (copilot-student) ───────────────\n")
        api_key, source = _copilot_api_key()
        if not api_key and not _copilot_obtain_token():
            return
        if not api_key:
            api_key, source = _copilot_api_key()
        if source:
            print(f"  ✓ Authenticated via {source}")
        persist_model_selection(AUTO_MODEL_ID, PROVIDER_ID)
        print(f"Default model set to: {AUTO_MODEL_ID} (via {PROVIDER_ID})")


def setup_reasoning_efforts(model: str) -> tuple:
    del model
    return ()


def account_status() -> dict[str, Any]:
    token, source = resolve_copilot_token()
    if token:
        return {"logged_in": True, "source": f"env:{source}", "source_label": f"env var ({source})"}
    pool_token, pool_source = _pool_token()
    if pool_token:
        return {"logged_in": True, "source": pool_source, "source_label": "credential pool"}
    return {"logged_in": False, "source": None}


def start_device_login() -> dict[str, Any]:
    data = _post_form(
        f"{_DEVICE_LOGIN_BASE}/login/device/code",
        {"client_id": COPILOT_OAUTH_CLIENT_ID, "scope": "read:user"},
        15,
    )
    device_code = data.get("device_code") or ""
    user_code = data.get("user_code") or ""
    if not device_code or not user_code:
        raise ValueError("GitHub did not return a device code")
    interval = max(int(data.get("interval") or _DEVICE_CODE_POLL_INTERVAL), 1)
    expires_in = max(int(data.get("expires_in") or _DEVICE_CODE_EXPIRES_IN), 1)
    return {
        "user_code": user_code,
        "verification_url": data.get("verification_uri") or _DEVICE_VERIFICATION_URL,
        "expires_in": expires_in,
        "interval": interval,
        "state": {"device_code": device_code, "interval": interval},
    }


def poll_device_login(state: dict[str, Any]) -> dict[str, Any]:
    device_code = (state or {}).get("device_code") or ""
    if not device_code:
        raise ValueError("Missing device_code in poll state")
    interval = max(int((state or {}).get("interval") or _DEVICE_CODE_POLL_INTERVAL), 1)
    try:
        result = _post_form(
            f"{_DEVICE_LOGIN_BASE}/login/oauth/access_token",
            {
                "client_id": COPILOT_OAUTH_CLIENT_ID,
                "device_code": device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            },
            10,
        )
    except Exception:
        return {"status": "pending", "interval": interval}
    if token := result.get("access_token"):
        return {"status": "approved", "credential": token}
    error = result.get("error") or ""
    if error == "slow_down":
        srv = result.get("interval")
        new_interval = int(srv) if isinstance(srv, (int, float)) and srv > 0 else interval + 5
        state["interval"] = new_interval
        return {"status": "pending", "interval": new_interval}
    if error in ("", "authorization_pending"):
        return {"status": "pending", "interval": interval}
    status, message = _DEVICE_ERRORS.get(error, ("denied", f"Authorization failed: {error}"))
    return {"status": status, "message": message}


def save_device_login(token: str) -> None:
    from hermes_cli.config import save_env_value

    save_env_value(_COPILOT_ONLY_ENV_VAR, token)


def _has_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def auth_handler(action: str, args: Any) -> bool:
    if action != "add" or getattr(args, "api_key", None):
        return False
    if str(getattr(args, "auth_type", "") or "").strip().lower() in ("api-key", "api_key") or not _has_terminal():
        return False
    token = copilot_device_code_login()
    if not token:
        raise SystemExit("GitHub sign-in did not complete; nothing was saved.")
    valid, msg = validate_copilot_token(token)
    if not valid:
        raise SystemExit(msg)
    pool = load_pool(PROVIDER_ID)
    label = (getattr(args, "label", None) or "").strip() or f"github-device-{len(pool.entries()) + 1}"
    pool.add_entry(
        PooledCredential(
            provider=PROVIDER_ID,
            id=uuid.uuid4().hex[:6],
            label=label,
            auth_type=AUTH_TYPE_API_KEY,
            priority=0,
            source="manual:device_code",
            access_token=token,
            base_url=COPILOT_BASE_URL,
        )
    )
    print(f'Added {PROVIDER_ID} credential #{len(pool.entries())}: "{label}"')
    return True


# ── Profile definition & registration ───────────────────────────────────────────────────────────


class CopilotStudentProfile(
    CopilotWireMixin,
    CopilotResponsesMixin,
    CopilotCredentialsMixin,
    ProviderProfile,
):
    """GitHub Copilot Auto profile."""

    def get_model_context_length(self, model: str) -> int | None:
        return AUTO_CONTEXT_WINDOW if _is_auto_model(model) else None

    def create_client(self, **client_kwargs: Any) -> Any:
        from openai import OpenAI

        kwargs = dict(client_kwargs)
        kwargs.pop("auxiliary_chain", None)
        ssl_ca_cert = kwargs.pop("ssl_ca_cert", None)
        ssl_verify = kwargs.pop("ssl_verify", None)

        api_key = str(kwargs.get("api_key") or "").strip()
        base_url = str(kwargs.get("base_url") or self.base_url or COPILOT_BASE_URL).strip().rstrip("/")
        if api_key and _is_raw_github_token(api_key):
            exchanged, exchanged_base = get_copilot_api_token(api_key)
            if exchanged:
                api_key = exchanged
            if exchanged_base and base_url.rstrip("/") == COPILOT_BASE_URL:
                base_url = exchanged_base.rstrip("/")
        kwargs["api_key"] = api_key
        kwargs["base_url"] = base_url

        if is_copilot_host(base_url):
            required = copilot_request_headers(is_agent_turn=True, token=api_key)
            existing = dict(kwargs.get("default_headers") or {})
            existing_lower = {k.lower() for k in existing}
            for hk, hv in required.items():
                if hk.lower() not in existing_lower:
                    existing[hk] = hv
            kwargs["default_headers"] = existing

        if "http_client" not in kwargs:
            with contextlib.suppress(Exception):
                from agent.process_bootstrap import build_keepalive_http_client
                from agent.ssl_verify import resolve_httpx_verify

                verify = resolve_httpx_verify(ca_bundle=ssl_ca_cert, ssl_verify=ssl_verify, base_url=base_url)
                if (http_client := build_keepalive_http_client(base_url, verify=verify)) is not None:
                    kwargs["http_client"] = http_client

        real_client = OpenAI(**kwargs)
        return CopilotAutoClient(real_client, api_key=api_key, base_url=base_url)


copilot = CopilotStudentProfile(
    name=PROVIDER_ID,
    display_name="GitHub Copilot Auto",
    description="GitHub Copilot Auto (Student / Free plans)",
    env_vars=COPILOT_ENV_VARS,
    base_url=COPILOT_BASE_URL,
    auth_type="copilot",
    supports_vision=True,
    supports_health_check=False,
    supports_model_listing=False,
    default_aux_model=AUTO_MODEL_ID,
    model_capabilities={
        AUTO_MODEL_ID: {
            "supports_vision": True,
            "supports_reasoning": True,
        },
    },
    ambient_credentials=True,
    hostnames=HOSTNAMES,
    static_models=STATIC_MODELS,
    picker_after="copilot",
    registry_auth_type="api_key",
    base_url_env_var="COPILOT_API_BASE_URL",
    registry_after="lmstudio",
    model_setup_flow=model_flow_copilot,
    setup_reasoning_efforts=setup_reasoning_efforts,
    account_card={"name": "GitHub Copilot Auto", "docs_url": "https://docs.github.com/en/copilot"},
    account_status=account_status,
    start_device_login=start_device_login,
    poll_device_login=poll_device_login,
    save_device_login=save_device_login,
    auth_handler=auth_handler,
    **RESPONSES_PROFILE_FIELDS,
)


def _register() -> bool:
    from providers import register_provider

    register_provider(copilot)
    return True


ACTIVE = _register() if __package__ else False
