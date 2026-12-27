"""115 Open Platform client: device-code PKCE login, offline download, STRM hooks.

Reimplemented from public Open API shapes (Apache 115-sdk-go / Open Platform docs).
Do not vendor GPL Miyabi/OpenList sources. Magnets stay local; offline is separate.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import secrets
import time as time_module
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from weakref import WeakValueDictionary

import httpx
from pydantic import BaseModel, ConfigDict

from ..http_clients import ExternalAsyncClient
from ..media.strm import write_strm
from .openlist import (
    DEFAULT_DELETE_POLICY,
    DEFAULT_OPENLIST_TOOL,
    DELETE_POLICIES,
    OpenListConfig,
    OpenListCredentials,
    OpenListCredentialStore,
    OpenListService,
    normalize_base_url,
    normalize_openlist_path,
)
from .pan_common import (
    SCAN_JITTER_SECONDS as SCAN_JITTER_SECONDS,
)
from .pan_common import (
    SCAN_PACE_SECONDS as SCAN_PACE_SECONDS,
)
from .pan_common import (
    AuthRejectionStore,
    BackoffGate,
    SingleFlight,
    VideoListing,
    shared_gate,
)
from .pan_common import (
    PanApiError as PanApiError,
)
from .pan_common import (
    PanAuthRejectedError as PanAuthRejectedError,
)
from .pan_common import (
    PanNotConfiguredError as PanNotConfiguredError,
)
from .pan_common import (
    PanOfflineConflictError as PanOfflineConflictError,
)
from .pan_common import (
    PanOfflineExistsError as PanOfflineExistsError,
)
from .pan_common import (
    RemoteVideo as RemoteVideo,
)
from .pan_common import (
    ScanPacer as ScanPacer,
)
from .pan_common import (
    _is_video_name as _is_video_name,
)
from .pan_common import (
    is_video_name as is_video_name,
)
from .pan_common import (
    parse_retry_after as parse_retry_after,
)

logger = logging.getLogger(__name__)

# Temporary community OpenList-compatible app id — prefer your own app at open.115.com.
DEFAULT_PAN_CLIENT_ID = "100197303"
PASSPORT_URL = "https://passportapi.115.com"
QRCODE_URL = "https://qrcodeapi.115.com"
PROAPI_URL = "https://proapi.115.com"
# ~4 req/s safe ceiling for 115 Open (Miyabi-style hygiene; reimplemented).
RATE_LIMIT_SECONDS = 0.25
MAX_IN_FLIGHT = 2
REQUEST_RETRIES = 3
LOGIN_TTL_SECONDS = 300
OFFLINE_EXISTS_CODE = 10008
# 115 reports these codes when a file/folder id no longer exists. Table checked
# against p115client ``check_response`` (MIT): 70004 is "upload incomplete", not
# gone, and must not trigger export cleanup.
FILE_GONE_CODES = frozenset({20013, 20018, 31003, 50015, 70005, 70008, 90008, 430004})
# The access token itself is dead/garbled: refresh once, then retry the call.
ACCESS_TOKEN_CODES = frozenset(
    {
        99,
        990001,
        40101032,
        40140116,
        40140119,
        40140123,
        40140124,
        40140125,
        40140126,
    }
)
# "Too frequent" answers (590075 web, 40140117 refresh throttled): back off, don't refresh.
THROTTLE_CODES = frozenset({590075, 40140117})
# refreshToken answers with these when the refresh token itself is dead
# (revoked, expired, superseded by a newer login): permanent, never retried.
REFRESH_REJECT_CODES = frozenset({99, 40140114, 40140115, 40140116, 40140118, 40140119, 40140120, 40140137})
# One UA for every 115 media call (downurl / play / probe). 115 binds download
# URLs to the UA that requested them, so the relay passes the player UA through
# and only falls back to this when the player sends none.
DEFAULT_MEDIA_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)


class PanClient(Protocol):
    """Minimal surface for cloud pan integration."""

    async def list_directory(self, directory_id: str) -> object: ...

    async def enqueue_remote_urls(self, urls: list[str], *, directory_id: str) -> object: ...


class SourceChangedError(RuntimeError):
    """Account / mount / auth version changed while a source-bound read was in flight."""


@dataclass(frozen=True, slots=True)
class SourceFingerprint:
    account_id: str
    directory_id: str
    auth_version: int
    backend: str
    read_scope: str = field(default="", repr=False)
    account_scope: str = field(default="", repr=False)


class PanCredentials(BaseModel):
    model_config = ConfigDict(extra="ignore")

    access_token: str
    refresh_token: str
    expires_at: str  # ISO-8601 UTC
    user_id: str | None = None
    user_name: str | None = None
    login_scope: str | None = None

    def account_scope(self) -> str:
        # A refresh may omit the user ID. Preserve its original credential
        # lineage instead of treating every rotation as a different account.
        if self.user_id:
            return hashlib.sha256(("115:" + self.user_id).encode()).hexdigest()
        return self.login_scope or hashlib.sha256(self.refresh_token.encode()).hexdigest()


class PanSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offline_directory_id: str | None = None
    strm_enabled: bool = False
    strm_output_root: str | None = None
    strm_url_prefix: str = "http://openlist:5244/d/115"
    # "openlist": .strm = {strm_url_prefix}/{remote path} (legacy, unsigned OpenList /d).
    # "relay": .strm = {strm_public_base_url}/api/strm/play/{file_id}[?token=…] → 302 to 115.
    strm_mode: str = "openlist"
    # Base URL players/Emby use to reach this API, e.g. http://192.168.0.21:8700
    strm_public_base_url: str | None = None
    # Optional shared secret appended as ?token= and required by the relay.
    strm_token: str | None = None
    # UA used for 115 downurl/play when the player sends none.
    strm_user_agent: str | None = None
    # Path of strm_output_root as seen by Emby (container mount); used for notify paths.
    strm_emby_root: str | None = None
    # Relative folder template under strm_output_root. Default is multi-level
    # Emby-friendly ``{studio}/{code}`` (never a flat dump). Placeholders:
    # studio, code, group (JAV/国产/…), subgroup (有码/无码/…).
    strm_layout_template: str = "{studio}/{code}"
    # Periodic delete reconciliation (hours, 0 = off). Removes local export dirs
    # whose 115 source files are all gone and notifies Emby.
    strm_reconcile_interval_hours: int = 24
    use_proxy: bool = False
    # When true, background watcher refreshes magnets for subscribed/want
    # works and submits the best magnet to 115 offline (if connected).
    subscription_auto_offline: bool = True
    # When true, offline recovery may cancel a stalled/failed remote task and
    # submit the next ranked magnet (timeouts/max attempts are internal policy).
    auto_switch: bool = True
    # Optional per-instance app credentials; unset values fall back to environment defaults.
    client_id: str | None = None
    client_secret: str | None = None
    # Which backend drives offline download / listing / STRM:
    # "115_open" = built-in 115 Open Platform client (QR login / token import);
    # "openlist" = the user's OpenList instance that already mounts 115.
    pan_backend: str = "115_open"
    # OpenList backend (secrets live in openlist-credentials.json, not here).
    openlist_base_url: str | None = None
    # Base URL written into .strm files (/d links) when Emby reaches OpenList
    # via a different address than this service does; defaults to openlist_base_url.
    openlist_strm_base_url: str | None = None
    # Offline target directory inside the mounted 115 storage, e.g. /115/云下载.
    openlist_offline_path: str | None = None
    openlist_offline_tool: str = DEFAULT_OPENLIST_TOOL
    openlist_delete_policy: str = DEFAULT_DELETE_POLICY
    # Append ?sign= to /d links (needed when OpenList signing is enabled).
    openlist_strm_sign: bool = False


class CredentialStore:
    def __init__(self, path: Path):
        self._path = path

    def load(self) -> PanCredentials | None:
        if not self._path.is_file():
            return None
        try:
            return PanCredentials.model_validate_json(self._path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
            return None

    def save(self, credentials: PanCredentials) -> PanCredentials:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_suffix(f"{self._path.suffix}.tmp")
        temporary.write_text(credentials.model_dump_json(indent=2) + "\n", encoding="utf-8")
        temporary.replace(self._path)
        with contextlib.suppress(OSError):
            os.chmod(self._path, 0o600)
        return credentials

    def clear(self) -> None:
        if self._path.is_file():
            self._path.unlink()


class PanConfigStore:
    def __init__(self, path: Path):
        self._path = path

    def load(self) -> PanSettings:
        if not self._path.is_file():
            return PanSettings()
        try:
            return PanSettings.model_validate_json(self._path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
            return PanSettings()

    def save(self, settings: PanSettings) -> PanSettings:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_suffix(f"{self._path.suffix}.tmp")
        temporary.write_text(settings.model_dump_json(indent=2) + "\n", encoding="utf-8")
        temporary.replace(self._path)
        with contextlib.suppress(OSError):
            os.chmod(self._path, 0o600)
        return settings


def generate_pkce() -> tuple[str, str]:
    """Return (code_verifier, code_challenge).

    verifier = base64url(48 random bytes); challenge = standard base64(SHA256(verifier)).
    """

    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).decode("ascii").rstrip("=")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.b64encode(digest).decode("ascii")
    return verifier, challenge


def map_remote_status(status: int | None) -> str:
    """Map 115 offline status to local: running | done | failed."""

    if status is None:
        return "running"
    if status in (0, 1):
        return "running"
    if status == 2:
        return "done"
    if status == -1:
        return "failed"
    return "running"


def _parse_progress(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return 0.0
    return 0.0


def is_offline_exists_code(code: Any) -> bool:
    try:
        return int(code) == OFFLINE_EXISTS_CODE
    except (TypeError, ValueError):
        return False


def is_file_gone_error(exc: BaseException) -> bool:
    return isinstance(exc, PanApiError) and exc.code in FILE_GONE_CODES


def _unwrap_data(payload: dict[str, Any]) -> Any:
    if "data" in payload:
        return payload["data"]
    return payload


def api_error_code(payload: dict[str, Any]) -> int | None:
    """115 spreads the error code over ``errno``/``errNo``/``errcode``/``code``."""

    for key in ("errno", "errNo", "errcode", "code"):
        value = payload.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value not in (0, 200):
            return value
        if isinstance(value, str) and value.strip().isdigit() and int(value) not in (0, 200):
            return int(value)
    return None


def _state_failed(payload: dict[str, Any]) -> bool:
    # Web endpoints answer ``state: false``, open endpoints ``state: 0``.
    state = payload.get("state")
    return state is False or (type(state) is int and state == 0)


def _check_api_ok(payload: dict[str, Any], *, context: str) -> None:
    if _state_failed(payload):
        raise PanApiError(
            f"{context}: {payload.get('message') or payload.get('error') or 'request failed'}",
            code=api_error_code(payload),
        )
    code = payload.get("code")
    # Some endpoints use code!=0 with state true; only fail when clearly errored.
    if (
        isinstance(code, int)
        and code not in (0, 200)
        and payload.get("state") is not True
        and (payload.get("state") is False or "error" in payload)
    ):
        raise PanApiError(
            f"{context}: {payload.get('message') or payload.get('error') or f'code {code}'}",
            code=code,
        )


@dataclass
class _LoginSession:
    id: str
    uid: str
    time: int
    sign: str
    verifier: str
    qr_png_b64: str
    created_at: float = field(default_factory=time_module.monotonic)
    state: str = "waiting"  # waiting|scanned|ok|expired|canceled|error
    error: str | None = None


class Pan115Client:
    """httpx client for 115 Open Platform. Prefer direct egress (no proxy) by default."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str | None = None,
        proxy_url: str | None = None,
        use_proxy: bool = False,
        user_agent: str = "ShadowMDC/0.1",
        timeout: float = 30.0,
        gate: BackoffGate | None = None,
    ):
        self.client_id = client_id
        self.client_secret = client_secret
        self._proxy = proxy_url if use_proxy and proxy_url else None
        self._user_agent = user_agent
        self._timeout = timeout
        self._lock = asyncio.Lock()
        self._inflight = asyncio.Semaphore(MAX_IN_FLIGHT)
        self._last_call = 0.0
        # Process-wide: survives client re-creation and is shared with every
        # other 115 caller (poller, relay, subscription watcher, API).
        self.gate = gate or shared_gate("115")
        self._http: httpx.AsyncClient | None = None
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._expires_at: datetime | None = None
        self._on_tokens: Any = None
        # (refresh token that was rejected, detail) → owner clears stored creds.
        self._on_rejected: Callable[[str, str], None] | None = None
        # Concurrent refreshes share one call: 115 rotates the refresh token, so
        # a second parallel refresh with the old one would be rejected.
        self._refresh_flight: SingleFlight[PanCredentials | None] = SingleFlight()
        self._account_revision = 0

    def bind_tokens(
        self,
        credentials: PanCredentials | None,
        *,
        on_tokens: Any = None,
        on_rejected: Callable[[str, str], None] | None = None,
        refreshed: bool = False,
    ) -> None:
        if not refreshed:
            self._account_revision += 1
        self._on_tokens = on_tokens
        if on_rejected is not None:
            self._on_rejected = on_rejected
        if credentials is None:
            self._access_token = None
            self._refresh_token = None
            self._expires_at = None
            return
        self._access_token = credentials.access_token
        self._refresh_token = credentials.refresh_token
        try:
            self._expires_at = datetime.fromisoformat(credentials.expires_at)
        except ValueError:
            self._expires_at = None

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    def _ensure_http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = ExternalAsyncClient(
                timeout=self._timeout,
                follow_redirects=True,
                headers={"User-Agent": self._user_agent},
                proxy=self._proxy,
            )
        return self._http

    async def _throttle(self) -> None:
        """Wait out the shared Retry-After gate, then enforce request spacing."""

        while True:
            honoured = await self.gate.wait()
            async with self._lock:
                if self.gate.deadline > honoured:
                    # A concurrent 429 extended the window while we queued: re-wait.
                    continue
                now = time_module.monotonic()
                wait_gap = RATE_LIMIT_SECONDS - (now - self._last_call)
                if wait_gap <= 0:
                    self._last_call = time_module.monotonic()
                    return
            await asyncio.sleep(wait_gap)

    def _note_retry_after(self, response: httpx.Response) -> float:
        return self.gate.note(response.status_code, response.headers.get("Retry-After"))

    async def _request(
        self,
        method: str,
        url: str,
        *,
        form: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        bearer: bool = False,
        raw: bool = False,
        idempotent: bool | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        http = self._ensure_http()
        headers: dict[str, str] = {}
        if bearer:
            if not self._access_token:
                raise PanNotConfiguredError("115 access token missing")
            headers["Authorization"] = f"Bearer {self._access_token}"

        if extra_headers:
            headers.update(extra_headers)
        # Only idempotent calls are retried on gateway errors. A POST that hit a
        # 502/503/504 may already have been applied by 115 (offline submit,
        # history delete, token refresh rotation), so it is surfaced instead.
        # 429 is the exception: the server explicitly rejected it unprocessed.
        safe_to_retry = idempotent if idempotent is not None else method.upper() in {"GET", "HEAD"}
        async with self._inflight:
            last: httpx.Response | None = None
            for attempt in range(REQUEST_RETRIES + 1):
                await self._throttle()
                response = await http.request(
                    method,
                    url,
                    data=form,
                    params=params,
                    headers=headers,
                )
                last = response
                ra = self._note_retry_after(response)
                retryable = response.status_code == 429 or (
                    safe_to_retry and response.status_code in {502, 503, 504}
                )
                if retryable and attempt < REQUEST_RETRIES:
                    if ra <= 0:
                        # Gateway hiccup without Retry-After: local linear backoff only.
                        await asyncio.sleep(float(attempt + 1))
                    # With Retry-After / 429 the shared gate (awaited in _throttle)
                    # holds this and every other 115 request until the deadline.
                    continue
                return response
            assert last is not None
            return last

    async def begin_device_login(self) -> tuple[str, str, int, str, bytes]:
        """Start PKCE device login. Returns (verifier, uid, time, sign, qr_png)."""

        verifier, challenge = generate_pkce()
        response = await self._request(
            "POST",
            f"{PASSPORT_URL}/open/authDeviceCode",
            form={
                "client_id": self.client_id,
                "code_challenge": challenge,
                "code_challenge_method": "sha256",
            },
        )
        response.raise_for_status()
        payload = response.json()
        _check_api_ok(payload if isinstance(payload, dict) else {}, context="authDeviceCode")
        data = _unwrap_data(payload) if isinstance(payload, dict) else {}
        if not isinstance(data, dict):
            raise PanApiError("authDeviceCode: unexpected response")
        uid = str(data.get("uid") or "")
        sign = str(data.get("sign") or "")
        time_val = data.get("time")
        if not uid or not sign or time_val is None:
            raise PanApiError("authDeviceCode: missing uid/time/sign")
        time_int = int(time_val)
        qr = await self._request(
            "GET",
            f"{QRCODE_URL}/api/1.0/web/1.0/qrcode",
            params={"uid": uid},
            raw=True,
        )
        qr.raise_for_status()
        if not qr.content.startswith(b"\x89PNG"):
            # Some gateways wrap JSON errors; surface briefly without leaking secrets.
            raise PanApiError("qrcode: expected PNG image")
        return verifier, uid, time_int, sign, qr.content

    async def poll_login_status(self, *, uid: str, time_value: int, sign: str) -> str:
        """Return waiting|scanned|ok|expired|canceled."""

        response = await self._request(
            "GET",
            f"{QRCODE_URL}/get/status/",
            params={"uid": uid, "time": str(time_value), "sign": sign},
        )
        # Expired/canceled may still be HTTP 200 with status field.
        try:
            payload = response.json()
        except ValueError:
            return "waiting"
        if not isinstance(payload, dict):
            return "waiting"
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        status = data.get("status") if isinstance(data, dict) else None
        if status is None:
            return "waiting"
        try:
            code = int(status)
        except (TypeError, ValueError):
            return "waiting"
        if code == 0:
            return "waiting"
        if code == 1:
            return "scanned"
        if code == 2:
            return "ok"
        if code == -1:
            return "expired"
        if code == -2:
            return "canceled"
        return "waiting"

    async def exchange_token(self, *, uid: str, code_verifier: str) -> PanCredentials:
        response = await self._request(
            "POST",
            f"{PASSPORT_URL}/open/deviceCodeToToken",
            form={"uid": uid, "code_verifier": code_verifier},
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise PanApiError("deviceCodeToToken: unexpected response")
        _check_api_ok(payload, context="deviceCodeToToken")
        data = _unwrap_data(payload)
        if not isinstance(data, dict):
            raise PanApiError("deviceCodeToToken: missing data")
        return self._credentials_from_token_payload(data)

    @property
    def refresh_in_flight(self) -> bool:
        return self._refresh_flight.in_flight("refresh")

    async def refresh_access_token(self, *, stale_access: str | None = None) -> PanCredentials | None:
        """Single-flight token refresh.

        ``stale_access`` is the access token the caller saw rejected; when the
        client already holds a different one (another caller refreshed in the
        meantime) no new refresh is issued. Returns None in that case.
        A permanent rejection clears the bound tokens, notifies the owner (which
        clears the stored credentials) and raises :class:`PanAuthRejectedError`.
        """

        if stale_access is not None and self._access_token and self._access_token != stale_access:
            return None
        return await self._refresh_flight.run("refresh", self._refresh_once)

    def _reject_refresh(self, refresh_used: str, detail: str) -> PanAuthRejectedError:
        if self._refresh_token == refresh_used:
            self._access_token = None
            self._refresh_token = None
            self._expires_at = None
        if self._on_rejected is not None:
            try:
                self._on_rejected(refresh_used, detail)
            except Exception:
                logger.warning("115 credential rejection handler failed", exc_info=True)
        return PanAuthRejectedError(f"115 login rejected, please log in again ({detail})")

    async def _refresh_once(self) -> PanCredentials | None:
        refresh_used = self._refresh_token
        if not refresh_used:
            raise PanNotConfiguredError("115 refresh token missing")
        response = await self._request(
            "POST",
            f"{PASSPORT_URL}/open/refreshToken",
            form={"refresh_token": refresh_used},
        )
        if response.status_code == 401:
            raise self._reject_refresh(refresh_used, "refreshToken HTTP 401")
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError as exc:
            raise PanApiError("refreshToken: non-JSON response") from exc
        if not isinstance(payload, dict):
            raise PanApiError("refreshToken: unexpected response")
        code = payload.get("code")
        if isinstance(code, int) and code in REFRESH_REJECT_CODES:
            message = str(payload.get("message") or payload.get("error") or f"code {code}")
            raise self._reject_refresh(refresh_used, f"refreshToken: {message} (code {code})")
        _check_api_ok(payload, context="refreshToken")
        data = _unwrap_data(payload)
        if not isinstance(data, dict):
            raise PanApiError("refreshToken: missing data")
        if self._refresh_token != refresh_used:
            # A new login / token import replaced the credentials while this
            # refresh was in flight: never overwrite the newer ones.
            return None
        credentials = self._credentials_from_token_payload(data)
        self.bind_tokens(credentials, on_tokens=self._on_tokens, refreshed=True)
        if self._on_tokens:
            self._on_tokens(credentials)
        return credentials

    def _credentials_from_token_payload(self, data: dict[str, Any]) -> PanCredentials:
        access = data.get("access_token")
        refresh = data.get("refresh_token")
        expires_in = data.get("expires_in")
        if not isinstance(access, str) or not isinstance(refresh, str):
            raise PanApiError("token response missing access_token/refresh_token")
        seconds = int(expires_in) if isinstance(expires_in, (int, float, str)) else 7200
        try:
            seconds = int(expires_in)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            seconds = 7200
        expires_at = datetime.now(UTC) + timedelta(seconds=max(60, seconds))
        self._access_token = access
        self._refresh_token = refresh
        self._expires_at = expires_at
        return PanCredentials(
            access_token=access,
            refresh_token=refresh,
            expires_at=expires_at.isoformat(),
            user_id=str(data["user_id"]) if data.get("user_id") is not None else None,
            user_name=str(data["user_name"]) if isinstance(data.get("user_name"), str) else None,
        )

    async def ensure_access_token(self) -> None:
        if not self._access_token:
            raise PanNotConfiguredError("115 not logged in")
        # Refresh slightly early when expiry is known.
        if self._expires_at is not None and datetime.now(UTC) + timedelta(seconds=120) < self._expires_at:
            return
        await self.refresh_access_token(stale_access=self._access_token)

    async def _authed_json(
        self,
        method: str,
        url: str,
        *,
        form: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        idempotent: bool | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        await self.ensure_access_token()
        options: dict[str, Any] = {
            "form": form,
            "params": params,
            "bearer": True,
            "idempotent": idempotent,
            "extra_headers": extra_headers,
        }
        used_access = self._access_token
        response = await self._request(method, url, **options)
        if response.status_code == 401:
            await self.refresh_access_token(stale_access=used_access)
            used_access = self._access_token
            response = await self._request(method, url, **options)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise PanApiError(f"{url}: unexpected response")
        if _state_failed(payload) or (
            isinstance(payload.get("code"), int)
            and payload["code"] not in (0, 200)
            and payload.get("state") is not True
        ):
            code = api_error_code(payload)
            if code in THROTTLE_CODES:
                self.gate.note(429, None)
                message = str(payload.get("message") or payload.get("error") or "115 rate limited")
                raise PanApiError(message, code=code)
            # Token expired codes — try refresh once.
            if code in ACCESS_TOKEN_CODES:
                await self.refresh_access_token(stale_access=used_access)
                response = await self._request(method, url, **options)
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict):
                    raise PanApiError(f"{url}: unexpected response after refresh")
            else:
                message = str(payload.get("message") or payload.get("error") or f"API error code={code}")
                code_int = code
                if is_offline_exists_code(code_int):
                    raise PanOfflineExistsError(message, code=OFFLINE_EXISTS_CODE)
                raise PanApiError(message, code=code_int)
        return payload

    async def fetch_user_info(self) -> dict[str, Any]:
        payload = await self._authed_json("GET", f"{PROAPI_URL}/open/user/info")
        data = _unwrap_data(payload)
        return data if isinstance(data, dict) else {}

    async def list_directory(
        self,
        directory_id: str = "0",
        *,
        page: int = 1,
        limit: int = 100,
    ) -> dict[str, Any]:
        offset = max(0, (max(1, page) - 1) * limit)
        payload = await self._authed_json(
            "GET",
            f"{PROAPI_URL}/open/ufile/files",
            params={
                "cid": directory_id or "0",
                "offset": str(offset),
                "limit": str(limit),
                "show_dir": "1",
                "stdir": "1",
                "cur": "1",
                "o": "file_name",
                "asc": "1",
            },
        )
        # AuthRequestRaw-style: list may live under data, count at top-level.
        items_raw = payload.get("data")
        if not isinstance(items_raw, list):
            raise PanApiError("115 incomplete directory listing")
        entries: list[dict[str, Any]] = []
        for item in items_raw:
            if not isinstance(item, dict):
                continue
            fid = str(item.get("fid") or item.get("cid") or "")
            name = str(item.get("fn") or item.get("file_name") or "")
            fc = str(item.get("fc", ""))
            is_dir = fc in ("0", "folder") or (item.get("fid") is None and item.get("cid") is not None)
            # Open API: fc 0 folder, 1 file (string).
            if fc == "0":
                is_dir = True
            elif fc == "1":
                is_dir = False
            entries.append(
                {
                    "id": fid,
                    "name": name,
                    "is_directory": is_dir,
                    "size": int(item["fs"]) if isinstance(item.get("fs"), int) else None,
                    "pick_code": item.get("pc"),
                    "parent_id": str(item["pid"]) if item.get("pid") is not None else None,
                }
            )
        count = payload.get("count")
        if (
            len(entries) != len(items_raw)
            or not isinstance(count, (int, str))
            or not str(count).isdecimal()
            or str(payload.get("offset", offset)) != str(offset)
        ):
            raise PanApiError("115 incomplete directory page or total")
        total = int(count)
        return {
            "directory_id": str(payload.get("cid", directory_id or "0")),
            "page": page,
            "limit": limit,
            "total": total,
            "items": entries,
            "path": payload.get("path") if isinstance(payload.get("path"), list) else [],
        }

    async def enqueue_remote_urls(self, urls: list[str], *, directory_id: str) -> list[dict[str, Any]]:
        if not urls:
            raise ValueError("urls is empty")
        joined = "\n".join(urls)
        payload = await self._authed_json(
            "POST",
            f"{PROAPI_URL}/open/offline/add_task_urls",
            form={"urls": joined, "wp_path_id": directory_id},
        )
        data = _unwrap_data(payload)
        results: list[dict[str, Any]] = []
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    results.append(
                        {
                            "state": bool(item.get("state", True)),
                            "info_hash": str(item.get("info_hash") or ""),
                            "url": str(item.get("url") or ""),
                            "message": str(item.get("message") or ""),
                            "code": item.get("code"),
                        }
                    )
        elif isinstance(data, dict) and data.get("info_hash"):
            results.append(
                {
                    "state": True,
                    "info_hash": str(data["info_hash"]),
                    "url": urls[0] if urls else "",
                    "message": "",
                    "code": 0,
                }
            )
        for item in results:
            if item.get("state"):
                continue
            if is_offline_exists_code(item.get("code")):
                raise PanOfflineExistsError(
                    str(item.get("message") or "115 offline task already exists"),
                    code=OFFLINE_EXISTS_CODE,
                )
        return results

    async def remove_offline_history(self, info_hash: str) -> None:
        """Clear offline *history* only; never delete cloud source files."""

        digest = (info_hash or "").strip()
        if not digest:
            raise ValueError("info_hash is empty")
        await self._authed_json(
            "POST",
            f"{PROAPI_URL}/open/offline/del_task",
            form={"info_hash": digest, "del_source_file": "0"},
        )

    async def find_remote_offline_task(self, info_hash: str, *, max_pages: int = 20) -> dict[str, Any] | None:
        digest = (info_hash or "").strip().upper()
        if not digest:
            return None
        for page in range(1, max(1, max_pages) + 1):
            listing = await self.get_task_list(page=page)
            for task in listing.get("tasks") or []:
                if not isinstance(task, dict):
                    continue
                if str(task.get("info_hash") or "").upper() == digest:
                    return task
            page_count = int(listing.get("page_count") or 1)
            if page >= page_count:
                break
        return None

    async def remote_has_video(self, file_id: str) -> bool:
        """Best-effort check whether a completed offline result still has video content."""

        fid = (file_id or "").strip()
        if not fid:
            return False
        try:
            info = await self.get_folder_info(fid)
        except PanApiError as exc:
            if exc.code == 430004:
                return False
            # Unknown: treat as present so we do not wipe history blindly.
            logger.warning("115 folder info check failed: %s", type(exc).__name__)
            return True
        except Exception:
            logger.warning("115 folder info check failed", exc_info=True)
            return True
        name = str(info.get("file_name") or info.get("fn") or info.get("name") or "")
        # Open API folder/get_info: directories often carry file_category / fc.
        fc = str(info.get("file_category") or info.get("fc") or "")
        is_dir = fc in {"0", "folder"} or bool(info.get("is_dir"))
        if not is_dir and name:
            return _is_video_name(name)
        # Shallow list of the folder; do not deep-walk entire libraries.
        try:
            listing = await self.list_directory(fid, page=1, limit=100)
        except Exception:
            return True
        for entry in listing.get("items") or []:
            if not isinstance(entry, dict):
                continue
            if entry.get("is_directory"):
                continue
            if _is_video_name(str(entry.get("name") or "")):
                return True
        return False

    async def submit_offline_url(
        self,
        url: str,
        *,
        directory_id: str,
        info_hash_hint: str | None = None,
    ) -> dict[str, Any]:
        """Submit one offline URL with duplicate / wrong-dir / stale-history reconcile.

        Reimplemented from public Open API shapes (not GPL source). Returns a result
        dict with info_hash and optional adopted remote task fields.
        """

        try:
            results = await self.enqueue_remote_urls([url], directory_id=directory_id)
        except PanOfflineExistsError:
            results = None
        else:
            if not results:
                raise PanApiError("115 offline submit returned no result")
            first = results[0]
            if first.get("state") or first.get("info_hash"):
                digest = str(first.get("info_hash") or info_hash_hint or "").upper()
                if not digest:
                    raise PanApiError("115 offline submit missing info_hash")
                return {
                    "info_hash": digest,
                    "state": True,
                    "message": str(first.get("message") or ""),
                    "adopted": False,
                    "remote": None,
                }
            code = first.get("code") if isinstance(first.get("code"), int) else None
            raise PanApiError(
                str(first.get("message") or "115 offline submit rejected"),
                code=code,
            )

        hint = (info_hash_hint or "").strip().upper()
        if not hint:
            # Try extract from magnet URI if present.
            from ..media.magnets import info_hash_from_uri

            extracted = info_hash_from_uri(url)
            hint = (extracted or "").upper()
        if not hint:
            raise PanOfflineExistsError(
                "115 offline task already exists, but info_hash is unknown",
                code=OFFLINE_EXISTS_CODE,
            )

        remote = await self.find_remote_offline_task(hint)
        if remote is None:
            raise PanOfflineConflictError(
                "115 提示任务已存在，但任务列表中未找到它，请稍后重试",  # noqa: RUF001
                code=OFFLINE_EXISTS_CODE,
            )

        status = remote.get("status")
        remote_dir = str(remote.get("directory_id") or "") or None
        file_id = str(remote.get("file_id") or "") or None
        digest = str(remote.get("info_hash") or hint).upper()

        if status in (0, 1, 2) and remote_dir and remote_dir != directory_id:
            raise PanOfflineConflictError(
                f"115 已有该磁力的离线任务，原目录 ID 为 {remote_dir}",  # noqa: RUF001
                code=OFFLINE_EXISTS_CODE,
            )
        if status in (0, 1):
            return {
                "info_hash": digest,
                "state": True,
                "message": "adopted running remote task",
                "adopted": True,
                "remote": remote,
            }

        if status not in (2, -1):
            raise PanOfflineConflictError(
                f"115 returned unknown offline status {status}",
                code=OFFLINE_EXISTS_CODE,
            )

        if not file_id:
            raise PanOfflineConflictError(
                "115 的历史任务未提供资源位置，请先在 115 客户端清理该任务记录",  # noqa: RUF001
                code=OFFLINE_EXISTS_CODE,
            )

        present = await self.remote_has_video(file_id)
        if present:
            if status == -1:
                raise PanOfflineConflictError(
                    "115 任务失败但目录内仍有视频，请先在 115 客户端确认完整性",  # noqa: RUF001
                    code=OFFLINE_EXISTS_CODE,
                )
            return {
                "info_hash": digest,
                "state": True,
                "message": "adopted completed remote task",
                "adopted": True,
                "remote": remote,
            }

        # Stale history without files: clear history only, then resubmit.
        await self.remove_offline_history(digest)
        results = await self.enqueue_remote_urls([url], directory_id=directory_id)
        if not results:
            raise PanApiError("115 offline resubmit returned no result")
        first = results[0]
        if not first.get("state") and not first.get("info_hash"):
            code = first.get("code") if isinstance(first.get("code"), int) else None
            raise PanApiError(
                str(first.get("message") or "115 offline resubmit rejected"),
                code=code,
            )
        new_hash = str(first.get("info_hash") or digest).upper()
        return {
            "info_hash": new_hash,
            "state": True,
            "message": "cleared stale history and resubmitted",
            "adopted": False,
            "remote": None,
        }

    async def get_task_list(self, page: int = 1) -> dict[str, Any]:
        payload = await self._authed_json(
            "GET",
            f"{PROAPI_URL}/open/offline/get_task_list",
            params={"page": str(max(1, page))},
        )
        data = _unwrap_data(payload)
        if not isinstance(data, dict):
            data = payload
        tasks_raw = data.get("tasks") if isinstance(data, dict) else None
        if not isinstance(tasks_raw, list):
            tasks_raw = []
        tasks: list[dict[str, Any]] = []
        for item in tasks_raw:
            if not isinstance(item, dict):
                continue
            status_raw = item.get("status")
            try:
                status_int = int(status_raw) if status_raw is not None else None
            except (TypeError, ValueError):
                status_int = None
            tasks.append(
                {
                    "info_hash": str(item.get("info_hash") or ""),
                    "name": str(item.get("name") or ""),
                    "status": status_int,
                    "local_status": map_remote_status(status_int),
                    "progress": _parse_progress(item.get("percentDone")),
                    "file_id": str(item.get("file_id") or "") or None,
                    "directory_id": str(item.get("wp_path_id") or "") or None,
                    "size": int(item["size"]) if isinstance(item.get("size"), int) else None,
                    "url": str(item.get("url") or "") or None,
                }
            )
        return {
            "page": int(data.get("page") or page) if isinstance(data, dict) else page,
            "page_count": int(data["page_count"]) if isinstance(data.get("page_count"), int) else 1,
            "count": int(data["count"]) if isinstance(data.get("count"), int) else len(tasks),
            "tasks": tasks,
        }

    async def get_folder_info(self, file_id: str) -> dict[str, Any]:
        payload = await self._authed_json(
            "GET",
            f"{PROAPI_URL}/open/folder/get_info",
            params={"file_id": file_id},
        )
        data = _unwrap_data(payload)
        return data if isinstance(data, dict) else {}

    async def download_url(self, pick_code: str, *, user_agent: str) -> str | None:
        """Direct CDN download URL for a file (bound by 115 to ``user_agent``)."""

        # Read-only lookup even though 115 exposes it as POST: safe to retry.
        payload = await self._authed_json(
            "POST",
            f"{PROAPI_URL}/open/ufile/downurl",
            form={"pick_code": pick_code},
            idempotent=True,
            extra_headers={"User-Agent": user_agent},
        )
        data = _unwrap_data(payload)
        if not isinstance(data, dict):
            return None
        for item in data.values():
            if not isinstance(item, dict):
                continue
            url_field = item.get("url")
            if isinstance(url_field, dict):
                url_field = url_field.get("url")
            if isinstance(url_field, str) and url_field.startswith("http"):
                return url_field
        return None

    async def video_play_url(self, pick_code: str, *, user_agent: str) -> str | None:
        """Best play/transcode URL (fallback when the direct link is unavailable)."""

        payload = await self._authed_json(
            "GET",
            f"{PROAPI_URL}/open/video/play",
            params={"pick_code": pick_code},
            extra_headers={"User-Agent": user_agent},
        )
        data = _unwrap_data(payload)
        if not isinstance(data, dict):
            return None
        options = data.get("video_url")
        if not isinstance(options, list):
            return None
        best: tuple[int, str] | None = None
        for option in options:
            if not isinstance(option, dict):
                continue
            url = option.get("url")
            if not isinstance(url, str) or not url.startswith("http"):
                continue
            rank = 0
            for key in ("definition_n", "definition", "height"):
                value = option.get(key)
                if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
                    rank = max(rank, int(value))
            if best is None or rank > best[0]:
                best = (rank, url)
        return best[1] if best else None

    async def walk_videos(
        self,
        root_id: str,
        *,
        pacer: ScanPacer | None = None,
        max_depth: int = 3,
        max_entries: int = 2000,
    ) -> list[RemoteVideo]:
        """List video files under a file or folder id with paced directory calls.

        A single file id resolves via ``get_folder_info``; folders are walked
        breadth-first with ~350 ms + jitter between list calls.
        """

        revision = self._account_revision

        def check_account() -> None:
            if revision != self._account_revision:
                raise SourceChangedError("115 account changed during directory enumeration")

        pace = pacer or ScanPacer()
        await pace.wait()
        check_account()
        info = await self.get_folder_info(root_id)
        check_account()
        if not info:
            raise PanApiError("115 missing file or directory details")
        name = str(info.get("file_name") or info.get("fn") or info.get("name") or "")
        category = str(info.get("file_category", info.get("fc", "")))
        is_dir = category in {"0", "folder"} or info.get("is_dir") in (True, "true", "1")
        if not is_dir and not name:
            raise PanApiError("115 incomplete file information")
        if not is_dir:
            if not name or not _is_video_name(name):
                return []
            pick = info.get("pick_code") or info.get("pc")
            size = info.get("size") or info.get("file_size")
            return [
                RemoteVideo(
                    file_id=str(root_id),
                    name=name,
                    pick_code=str(pick) if pick else None,
                    relative_path=name,
                    size=int(size) if isinstance(size, int) else None,
                )
            ]
        found = VideoListing()
        queue = deque([(str(root_id), name, 0)])
        seen = 0
        visited = {str(root_id)}
        while queue:
            folder_id, prefix, depth = queue.popleft()
            page = 1
            expected: int | None = None
            consumed = 0
            while True:
                await pace.wait()
                check_account()
                listing = await self.list_directory(folder_id, page=page, limit=200)
                check_account()
                items = listing.get("items")
                total = listing.get("total")
                if (
                    not isinstance(items, list)
                    or not isinstance(total, int)
                    or isinstance(total, bool)
                    or total < 0
                ):
                    found.complete = False
                    break
                if expected is None:
                    expected = total
                invalid = (
                    total != expected
                    or listing.get("directory_id", folder_id) != folder_id
                    or listing.get("page", page) != page
                )
                for entry in items:
                    seen += 1
                    if seen > max_entries:
                        found.complete = False
                        return found
                    if not isinstance(entry, dict):
                        invalid = True
                        continue
                    entry_name = str(entry.get("name") or "")
                    entry_id = str(entry.get("id") or "")
                    if (
                        not entry_id
                        or not entry_name
                        or entry_id in visited
                        or entry_name in {".", ".."}
                        or "/" in entry_name
                        or "\\" in entry_name
                        or entry.get("parent_id") not in (None, "", folder_id)
                    ):
                        invalid = True
                        continue
                    visited.add(entry_id)
                    consumed += 1
                    relative = f"{prefix}/{entry_name}" if prefix else entry_name
                    if entry.get("is_directory"):
                        if depth + 1 <= max_depth:
                            queue.append((str(entry.get("id")), relative, depth + 1))
                        else:
                            found.complete = False
                        continue
                    if _is_video_name(entry_name):
                        found.append(
                            RemoteVideo(
                                file_id=str(entry.get("id")),
                                name=entry_name,
                                pick_code=str(entry["pick_code"]) if entry.get("pick_code") else None,
                                relative_path=relative,
                                size=entry.get("size") if isinstance(entry.get("size"), int) else None,
                            )
                        )
                if invalid or consumed > total or (not items and consumed < total):
                    found.complete = False
                    break
                if consumed == total:
                    break
                page += 1
        return found


class PanService:
    """Orchestrates login sessions, credentials, config, and 115 client."""

    def __init__(
        self,
        *,
        data_dir: Path,
        client_id: str = DEFAULT_PAN_CLIENT_ID,
        client_secret: str | None = None,
        proxy_url: str | None = None,
        user_agent: str = "ShadowMDC/0.1",
        openlist_transport: httpx.AsyncBaseTransport | None = None,
    ):
        pan_dir = data_dir / "pan"
        pan_dir.mkdir(parents=True, exist_ok=True)
        self.credentials_store = CredentialStore(pan_dir / "credentials.json")
        self.config_store = PanConfigStore(pan_dir / "config.json")
        self.openlist_credentials = OpenListCredentialStore(pan_dir / "openlist-credentials.json")
        # "needs re-login" markers set when a backend permanently rejects creds.
        self.auth_rejections = AuthRejectionStore(pan_dir / "auth-state.json")
        self.openlist = OpenListService(
            credentials=self.openlist_credentials,
            config_loader=self._openlist_config,
            transport=openlist_transport,
            user_agent=user_agent,
            rejections=self.auth_rejections,
        )
        self.client_id = client_id or DEFAULT_PAN_CLIENT_ID
        self.client_secret = client_secret
        self.proxy_url = proxy_url
        self.user_agent = user_agent
        self._logins: dict[str, _LoginSession] = {}
        self._client: Pan115Client | None = None
        self._submit_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        # Bumped on login / disconnect / mount / backend change; scopes derived reads.
        self._auth_version = 1

    def _config(self) -> PanSettings:
        return self.config_store.load()

    def _openlist_config(self) -> OpenListConfig:
        cfg = self._config()
        return OpenListConfig(
            base_url=cfg.openlist_base_url,
            offline_path=cfg.openlist_offline_path,
            tool=cfg.openlist_offline_tool or DEFAULT_OPENLIST_TOOL,
            delete_policy=cfg.openlist_delete_policy or DEFAULT_DELETE_POLICY,
            strm_base_url=cfg.openlist_strm_base_url or cfg.openlist_base_url,
            strm_sign=cfg.openlist_strm_sign,
        )

    def backend(self) -> str:
        return self._config().pan_backend

    def offline_target(self, cfg: PanSettings | None = None) -> str | None:
        """115 cid (115_open) or OpenList directory path (openlist) for new offline tasks."""

        settings = cfg or self._config()
        if settings.pan_backend == "openlist":
            return settings.openlist_offline_path
        return settings.offline_directory_id

    def bump_auth_version(self) -> int:
        self._auth_version += 1
        return self._auth_version

    @property
    def authorization_version(self) -> int:
        return self._auth_version

    def source_fingerprint(self) -> SourceFingerprint:
        cfg = self._config()
        backend = cfg.pan_backend
        if backend == "openlist":
            creds = self.openlist_credentials.load()
            account = creds.username or ("token" if creds.token else "") or (cfg.openlist_base_url or "")
            scope = self.openlist.read_scope()
            binding = hashlib.sha256(
                json.dumps(
                    [
                        cfg.openlist_base_url,
                        creds.token,
                        None if creds.token else creds.username,
                    ]
                ).encode()
            ).hexdigest()
            directory = cfg.openlist_offline_path or ""
        else:
            stored = self.credentials_store.load()
            account = (stored.user_id if stored else None) or (stored.user_name if stored else None) or ""
            scope = self._effective_client_id(cfg)
            binding = stored.account_scope() if stored else ""
            directory = cfg.offline_directory_id or ""
        return SourceFingerprint(
            account_id=str(account),
            directory_id=str(directory),
            auth_version=self._auth_version,
            backend=backend,
            read_scope=scope,
            account_scope=binding,
        )

    async def read_after_check[T](self, factory: Callable[[], Awaitable[T]]) -> T:
        """Run a source-bound read; discard the result if account/mount/auth changed mid-flight."""

        before = self.source_fingerprint()
        result = await factory()
        after = self.source_fingerprint()
        if after != before:
            raise SourceChangedError(
                f"pan source changed during read (was {before.backend}:{before.account_id}/"
                f"{before.directory_id}@v{before.auth_version})"
            )
        return result

    def open115_connected(self) -> bool:
        creds = self.credentials_store.load()
        return creds is not None and bool(creds.access_token and creds.refresh_token)

    def openlist_configured(self) -> bool:
        return self.openlist.configured()

    def openlist_credentials_status(self) -> dict[str, object]:
        creds = self.openlist_credentials.load()
        return {
            "openlist_username": creds.username,
            "openlist_token_set": bool(creds.token),
            "openlist_password_set": bool(creds.password),
        }

    def set_openlist_credentials(
        self,
        *,
        token: str | None = None,
        username: str | None = None,
        password: str | None = None,
    ) -> dict[str, object]:
        """Write-only secret update. ``None`` keeps a value, ``""`` clears it.

        A token takes precedence over username/password; changing anything drops
        the cached login session.
        """

        current = self.openlist_credentials.load()
        data = current.model_dump()
        for key, value in (("token", token), ("username", username), ("password", password)):
            if value is None:
                continue
            cleaned = value.strip() if key != "password" else value
            data[key] = cleaned or None
        data["session_token"] = None
        data["session_expires_at"] = None
        self.openlist_credentials.save(OpenListCredentials.model_validate(data))
        self.openlist.reset_session()
        # New secrets: lift the "needs re-login" block so the next call tries them.
        self.auth_rejections.clear("openlist")
        self.bump_auth_version()
        return self.openlist_credentials_status()

    def clear_openlist_credentials(self) -> None:
        self.bump_auth_version()
        self.openlist_credentials.clear()
        self.openlist.reset_session()
        self.auth_rejections.clear("openlist")

    def _on_115_rejected(self, refresh_used: str, detail: str) -> None:
        """115 permanently rejected a refresh token: drop it now (if still current)."""

        stored = self.credentials_store.load()
        if stored is not None and stored.refresh_token != refresh_used:
            # A newer login already replaced it; a late rejection must not clear it.
            return
        self.credentials_store.clear()
        self.auth_rejections.mark("115_open", detail)
        self.bump_auth_version()
        logger.warning("115 rejected the stored login; credentials cleared (%s)", detail)

    def _persist_credentials(self, credentials: PanCredentials) -> None:
        existing = self.credentials_store.load()
        merged = credentials
        if existing is not None:
            merged = credentials.model_copy(
                update={
                    "user_id": credentials.user_id or existing.user_id,
                    "user_name": credentials.user_name or existing.user_name,
                    "login_scope": existing.account_scope(),
                }
            )
        self.credentials_store.save(merged)

    def _effective_client_id(self, cfg: PanSettings | None = None) -> str:
        settings = cfg or self._config()
        return settings.client_id or self.client_id or DEFAULT_PAN_CLIENT_ID

    def _effective_client_secret(self, cfg: PanSettings | None = None) -> str | None:
        settings = cfg or self._config()
        return settings.client_secret if settings.client_secret is not None else self.client_secret

    def settings_status(self) -> dict[str, object]:
        cfg = self._config()
        return {
            **cfg.model_dump(exclude={"client_id", "client_secret", "strm_token"}),
            "strm_token_set": bool(cfg.strm_token),
            "client_id": self._effective_client_id(cfg),
            "client_secret_set": bool(self._effective_client_secret(cfg)),
            **self.openlist_credentials_status(),
        }

    def get_client(self) -> Pan115Client:
        cfg = self._config()
        if self._client is None:
            self._client = Pan115Client(
                client_id=self._effective_client_id(cfg),
                client_secret=self._effective_client_secret(cfg),
                proxy_url=self.proxy_url,
                use_proxy=cfg.use_proxy,
                user_agent=self.user_agent,
            )

            self._client.bind_tokens(
                self.credentials_store.load(),
                on_tokens=self._persist_credentials,
                on_rejected=self._on_115_rejected,
            )
        else:
            # Keep use_proxy in sync if config changed.
            self._client._proxy = self.proxy_url if cfg.use_proxy and self.proxy_url else None
        return self._client

    def status(self) -> dict[str, object]:
        cfg = self._config()
        if cfg.pan_backend == "openlist":
            return self._openlist_status(cfg)
        return {**self._open115_status(cfg), "backend": "115_open"}

    def _openlist_status(self, cfg: PanSettings) -> dict[str, object]:
        has_url = bool(cfg.openlist_base_url)
        has_auth = self.openlist_credentials.load().has_auth()
        rejection = self.auth_rejections.get("openlist")
        configured = has_url and has_auth and rejection is None
        if rejection is not None:
            reason = (
                "Needs re-login: OpenList rejected the saved credentials "
                f"({rejection.detail}). Enter a new API token or username/password."
            )
        elif not has_url:
            reason = "OpenList mode: set the OpenList base URL in Settings."
        elif not has_auth:
            reason = "OpenList mode: set an API token or username/password."
        elif not cfg.openlist_offline_path:
            reason = "OpenList configured; set a default path for automatic downloads."
        else:
            reason = "OpenList configured (use Test connection to verify)."
        return {
            "provider": "openlist",
            "backend": "openlist",
            "configured": configured,
            "available": configured,
            "connected": configured,
            "needs_relogin": rejection is not None,
            "auth_rejected_at": rejection.at if rejection else None,
            "reason": reason,
            "offline_target": cfg.openlist_offline_path,
            "offline_ready": bool(configured and cfg.openlist_offline_path),
            "offline_directory_id": cfg.offline_directory_id,
            "openlist_base_url": cfg.openlist_base_url,
            "openlist_offline_path": cfg.openlist_offline_path,
            "openlist_offline_tool": cfg.openlist_offline_tool,
            "strm_enabled": cfg.strm_enabled,
            "strm_output_root": cfg.strm_output_root,
            "client_id": self._effective_client_id(cfg),
            "account": None,
        }

    def _open115_status(self, cfg: PanSettings) -> dict[str, object]:
        creds = self.credentials_store.load()
        configured = creds is not None and bool(creds.access_token and creds.refresh_token)
        directory_set = bool(cfg.offline_directory_id)
        if not configured:
            rejection = self.auth_rejections.get("115_open")
            reason = (
                "Not logged in. Use Settings → 115 QR login "
                f"(client_id={self._effective_client_id(cfg)}; prefer your own app at open.115.com)."
            )
            if rejection is not None:
                reason = (
                    "Needs re-login: 115 rejected the saved login and it was cleared "
                    f"({rejection.detail}). Scan the QR code again."
                )
            return {
                "provider": "115",
                "configured": False,
                "available": False,
                "needs_relogin": rejection is not None,
                "auth_rejected_at": rejection.at if rejection else None,
                "reason": reason,
                "client_id": self._effective_client_id(cfg),
                "offline_directory_id": cfg.offline_directory_id,
                "offline_target": cfg.offline_directory_id,
                "offline_ready": False,
                "strm_enabled": cfg.strm_enabled,
                "connected": False,
            }
        return {
            "provider": "115",
            "configured": True,
            "available": True,
            "needs_relogin": False,
            "reason": (
                "Connected."
                if directory_set
                else "Connected; set a default directory ID for automatic downloads."
            ),
            "client_id": self._effective_client_id(cfg),
            "offline_directory_id": cfg.offline_directory_id,
            "offline_target": cfg.offline_directory_id,
            "offline_ready": directory_set,
            "strm_enabled": cfg.strm_enabled,
            "strm_output_root": cfg.strm_output_root,
            "strm_url_prefix": cfg.strm_url_prefix,
            "connected": True,
            "account": {
                "user_id": creds.user_id if creds else None,
                "user_name": creds.user_name if creds else None,
                "expires_at": creds.expires_at if creds else None,
            },
        }

    def import_tokens(
        self,
        access_token: str,
        refresh_token: str,
        *,
        expires_in: int | None = None,
        user_id: str | None = None,
        user_name: str | None = None,
    ) -> dict[str, object]:
        """Import OpenList-compatible tokens without exposing them in the result."""

        access = access_token.strip()
        refresh = refresh_token.strip()
        if not access or not refresh:
            raise ValueError("access_token and refresh_token are required")
        seconds = 7200 if expires_in is None else max(60, int(expires_in))
        credentials = PanCredentials(
            access_token=access,
            refresh_token=refresh,
            expires_at=(datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(),
            user_id=user_id,
            user_name=user_name,
        )
        self.credentials_store.save(credentials)
        self.auth_rejections.clear("115_open")
        self.bump_auth_version()
        self.get_client().bind_tokens(credentials, on_tokens=self._persist_credentials)
        return self.status()

    async def start_login(self) -> dict[str, str]:
        self._purge_logins()
        client = self.get_client()
        verifier, uid, time_value, sign, png = await client.begin_device_login()
        login_id = str(uuid.uuid4())
        session = _LoginSession(
            id=login_id,
            uid=uid,
            time=time_value,
            sign=sign,
            verifier=verifier,
            qr_png_b64=base64.b64encode(png).decode("ascii"),
        )
        self._logins[login_id] = session
        return {"id": login_id, "qr_code": session.qr_png_b64}

    async def login_status(self, login_id: str) -> dict[str, object]:
        session = self._logins.get(login_id)
        if session is None:
            return {"state": "expired", "error": "unknown login id"}
        if time_module.monotonic() - session.created_at > LOGIN_TTL_SECONDS:
            session.state = "expired"
            return {"state": "expired"}
        if session.state in {"ok", "expired", "canceled", "error"}:
            return {"state": session.state, "error": session.error}
        client = self.get_client()
        try:
            state = await client.poll_login_status(
                uid=session.uid, time_value=session.time, sign=session.sign
            )
        except Exception as exc:
            logger.warning("115 login poll failed: %s", type(exc).__name__)
            return {"state": session.state}
        session.state = state
        if state == "ok":
            try:
                credentials = await client.exchange_token(uid=session.uid, code_verifier=session.verifier)
                # Enrich account meta when possible.
                self.bump_auth_version()
                client.bind_tokens(credentials)
                try:
                    info = await client.fetch_user_info()
                    credentials = credentials.model_copy(
                        update={
                            "user_id": (
                                str(info.get("user_id") or info.get("uid") or "") or credentials.user_id
                            ),
                            "user_name": (
                                str(info.get("user_name") or info.get("name") or "") or credentials.user_name
                            ),
                        }
                    )
                except Exception:
                    pass
                self.credentials_store.save(credentials)
                self.auth_rejections.clear("115_open")
                self.bump_auth_version()
                client.bind_tokens(credentials, on_tokens=self._persist_credentials)
            except Exception as exc:
                session.state = "error"
                session.error = f"{type(exc).__name__}: {exc}"
                logger.warning("115 token exchange failed: %s", type(exc).__name__)
        return {"state": session.state, "error": session.error}

    def disconnect(self) -> None:
        self.credentials_store.clear()
        self.auth_rejections.clear("115_open")
        if self._client is not None:
            self._client.bind_tokens(None)
        self._logins.clear()
        self.bump_auth_version()

    def account(self) -> dict[str, object]:
        status = self.status()
        cfg = self._config()
        return {
            "connected": bool(status.get("connected")),
            "account": status.get("account"),
            "directory": {"id": cfg.offline_directory_id} if cfg.offline_directory_id else None,
            "strm": {
                "enabled": cfg.strm_enabled,
                "output_root": cfg.strm_output_root,
                "url_prefix": cfg.strm_url_prefix,
                "mode": cfg.strm_mode,
                "public_base_url": cfg.strm_public_base_url,
                "token_set": bool(cfg.strm_token),
            },
            "use_proxy": cfg.use_proxy,
            "client_id": self._effective_client_id(cfg),
            "client_secret_set": bool(self._effective_client_secret(cfg)),
            "backend": cfg.pan_backend,
            "openlist": {
                "base_url": cfg.openlist_base_url,
                "offline_path": cfg.openlist_offline_path,
                "tool": cfg.openlist_offline_tool,
                **self.openlist_credentials_status(),
            },
        }

    def save_settings(self, patch: dict[str, Any]) -> PanSettings:
        current = self._config()
        data = current.model_dump()
        for key in (
            "offline_directory_id",
            "strm_enabled",
            "strm_output_root",
            "strm_url_prefix",
            "strm_mode",
            "strm_public_base_url",
            "strm_token",
            "strm_user_agent",
            "strm_emby_root",
            "strm_layout_template",
            "strm_reconcile_interval_hours",
            "use_proxy",
            "subscription_auto_offline",
            "auto_switch",
            "client_id",
            "client_secret",
            "pan_backend",
            "openlist_base_url",
            "openlist_strm_base_url",
            "openlist_offline_path",
            "openlist_offline_tool",
            "openlist_delete_policy",
            "openlist_strm_sign",
        ):
            if key in patch:
                value = patch[key]
                if key == "pan_backend":
                    if value is None:
                        continue
                    if value not in {"115_open", "openlist"}:
                        raise ValueError("pan_backend must be '115_open' or 'openlist'")
                if key in {"openlist_base_url", "openlist_strm_base_url"}:
                    value = normalize_base_url(value) if isinstance(value, str) else None
                if key == "openlist_offline_path":
                    value = normalize_openlist_path(value) if isinstance(value, str) else None
                if key == "openlist_offline_tool":
                    value = (value or "").strip() if isinstance(value, str) else ""
                    if not value:
                        value = DEFAULT_OPENLIST_TOOL
                if key == "openlist_delete_policy":
                    value = (value or "").strip() if isinstance(value, str) else ""
                    value = value or DEFAULT_DELETE_POLICY
                    if value not in DELETE_POLICIES:
                        raise ValueError(f"openlist_delete_policy must be one of {sorted(DELETE_POLICIES)}")
                if key == "openlist_strm_sign" and value is None:
                    continue
                if key == "client_id" and isinstance(value, str):
                    value = value.strip() or None
                if key == "client_secret" and isinstance(value, str):
                    value = value.strip() or None
                if key in {
                    "strm_public_base_url",
                    "strm_token",
                    "strm_user_agent",
                    "strm_emby_root",
                } and isinstance(value, str):
                    value = value.strip() or None
                if key == "strm_mode" and value not in {"openlist", "relay"}:
                    raise ValueError("strm_mode must be 'openlist' or 'relay'")
                if key == "strm_layout_template":
                    if value is None:
                        continue
                    if not isinstance(value, str) or not value.strip():
                        value = "{studio}/{code}"
                    else:
                        value = value.strip().replace("\\", "/")
                        # Validate placeholders without requiring a Work.
                        from .strm_export import export_relative_dir

                        export_relative_dir("CODE-1", None, template=value)
                data[key] = value
        old_client_id = self._effective_client_id(current)
        saved = self.config_store.save(PanSettings.model_validate(data))
        new_client_id = self._effective_client_id(saved)
        if new_client_id != old_client_id:
            self.bump_auth_version()
            self.credentials_store.clear()
            self._logins.clear()
            self.client_id = new_client_id
            if self._client is not None:
                self._client.bind_tokens(None)
                self._client.client_id = new_client_id
                self._client.client_secret = self._effective_client_secret(saved)
        elif self._client is not None:
            self._client.client_secret = self._effective_client_secret(saved)
        # Keep use_proxy in sync if config changed.
        if self._client is not None and "use_proxy" in patch:
            self._client._proxy = self.proxy_url if saved.use_proxy and self.proxy_url else None
        source_keys = {
            "pan_backend",
            "offline_directory_id",
            "openlist_offline_path",
            "openlist_base_url",
        }
        if source_keys & set(patch) and (
            current.pan_backend != saved.pan_backend
            or current.offline_directory_id != saved.offline_directory_id
            or current.openlist_offline_path != saved.openlist_offline_path
            or current.openlist_base_url != saved.openlist_base_url
        ):
            self.bump_auth_version()
        return saved

    def set_directory(self, directory_id: str) -> PanSettings:
        before = self.offline_target()
        saved = self.save_settings({"offline_directory_id": directory_id.strip() or None})
        if self.offline_target(saved) != before:
            self.bump_auth_version()
        return saved

    def _purge_logins(self) -> None:
        now = time_module.monotonic()
        expired = [key for key, item in self._logins.items() if now - item.created_at > LOGIN_TTL_SECONDS]
        for key in expired:
            self._logins.pop(key, None)

    def _submission_lock(self, key: str) -> asyncio.Lock:
        lock = self._submit_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._submit_locks[key] = lock
        return lock

    def offline_enqueue_lock(self, digest: str) -> asyncio.Lock:
        """Serialize local tracking for a download identity across catalog works."""
        return self._submission_lock(f"local:{digest}")

    def offline_work_enqueue_lock(self, work_id: str) -> asyncio.Lock:
        return self._submission_lock(f"work:{work_id}")

    async def submit_offline_url(
        self,
        url: str,
        *,
        directory_id: str,
        info_hash_hint: str | None = None,
        work_code: str | None = None,
        expected_backend: str | None = None,
        ensure_directory: bool = False,
    ) -> dict[str, Any]:
        """Per-hash locked offline submit with duplicate reconcile (either backend)."""

        from ..media.magnets import info_hash_from_uri

        hint = (info_hash_hint or info_hash_from_uri(url) or "").upper()
        lock = self._submission_lock(f"remote:{hint or url}")
        async with lock:
            backend = self.backend()
            if expected_backend is not None and backend != expected_backend:
                raise PanOfflineConflictError("离线后端已切换。请切回原后端或重新选择目录")
            if backend == "openlist":
                return await self.openlist.submit_offline(
                    url,
                    target_path=directory_id,
                    info_hash_hint=hint or None,
                    work_code=work_code,
                    ensure_directory=ensure_directory,
                )
            client = self.get_client()
            return await client.submit_offline_url(
                url, directory_id=directory_id, info_hash_hint=hint or None
            )

    async def aclose(self) -> None:
        await self.openlist.aclose()
        if self._client is not None:
            await self._client.aclose()
            self._client = None


def build_strm_locator(*, prefix: str, relative_path: str) -> str:
    base = prefix.rstrip("/")
    rel = relative_path.lstrip("/")
    return f"{base}/{rel}" if rel else base


def plan_offline_strm(
    *,
    settings: PanSettings,
    work_code: str | None,
    file_name: str | None,
    remote_relative: str | None = None,
) -> tuple[Path, str] | None:
    """Target path + locator for the legacy single-file OpenList-prefix ``.strm``."""

    if not settings.strm_enabled:
        return None
    root = settings.strm_output_root
    if not root:
        return None
    code = (work_code or "").strip() or None
    name = (file_name or "").strip() or None
    stem = code or (Path(name).stem if name else "offline")
    from .strm_export import export_relative_dir

    relative = export_relative_dir(stem, None, template=settings.strm_layout_template)
    # Prefer known relative path under OpenList/115; else file name only.
    if remote_relative:
        locator = build_strm_locator(prefix=settings.strm_url_prefix, relative_path=remote_relative)
    elif name:
        locator = build_strm_locator(prefix=settings.strm_url_prefix, relative_path=name)
    else:
        locator = build_strm_locator(prefix=settings.strm_url_prefix, relative_path=f"{stem}.mp4")
    return Path(root) / relative / f"{stem}.strm", locator


def write_offline_strm_changed(
    *,
    settings: PanSettings,
    work_code: str | None,
    file_name: str | None,
    remote_relative: str | None = None,
) -> tuple[str | None, bool]:
    """Like :func:`write_offline_strm` but skips identical bytes; returns (path, changed)."""

    planned = plan_offline_strm(
        settings=settings, work_code=work_code, file_name=file_name, remote_relative=remote_relative
    )
    if planned is None:
        return None, False
    path, locator = planned
    payload = (locator.strip() + "\n").encode("utf-8")
    try:
        unchanged = path.is_file() and path.read_bytes() == payload
    except OSError:
        unchanged = False
    if unchanged:
        return str(path), False
    write_strm(path, locator)
    return str(path), True


def write_offline_strm(
    *,
    settings: PanSettings,
    work_code: str | None,
    file_name: str | None,
    remote_relative: str | None = None,
) -> str | None:
    """Write `{root}/{studio}/{CODE}/{CODE}.strm` (Unknown Studio when no work). Returns path or None."""

    path, _changed = write_offline_strm_changed(
        settings=settings, work_code=work_code, file_name=file_name, remote_relative=remote_relative
    )
    return path


def pan_status() -> dict[str, object]:
    """Backward-compatible helper when no PanService is wired (tests / early boot)."""

    return {
        "provider": "115",
        "configured": False,
        "available": False,
        "reason": "Pan service not initialized.",
        "connected": False,
    }


def resolve_client_id(explicit: str | None = None) -> str:
    value = (explicit or os.environ.get("SHADOW_MDC_PAN_CLIENT_ID") or DEFAULT_PAN_CLIENT_ID).strip()
    return value or DEFAULT_PAN_CLIENT_ID


def resolve_client_secret() -> str | None:
    value = os.environ.get("SHADOW_MDC_PAN_CLIENT_SECRET")
    if value is None or not value.strip():
        return None
    return value.strip()
