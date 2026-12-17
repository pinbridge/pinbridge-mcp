"""PinBridge SDK adapter used by MCP tools.

Typed SDK resources are used where they exist. Endpoints that shipped with
PinBridge API 1.30 (pin update/delete-from-Pinterest, validate, analytics,
batch, board access, list filters) go through the SDK's raw ``request`` so the
MCP server does not wait on an SDK release; see the SDK roadmap for the swap.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import ipaddress
import logging
import re
import socket
import time
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote, urljoin, urlparse
from uuid import uuid4

import httpcore
import httpx
from pinbridge_sdk import AsyncPinbridgeClient
from pinbridge_sdk.errors import APIError, AuthenticationError, NotFoundError, PinbridgeError

from . import __version__
from .auth import get_current_api_key
from .config import Settings
from .links import active_workspace_id, with_workspace

# Names the workspace a call runs in, for a key that reaches several (an organization key).
WORKSPACE_HEADER = "PinBridge-Workspace"
WORKSPACE_REQUIRED = "workspace_required"
WORKSPACE_REQUIRED_FIX = (
    "This PinBridge connection reaches every workspace of the organization, and this call "
    "belongs to one of them. Call list_workspaces, pick the workspace (for media, the one "
    "of the Pinterest account you will publish to), and call again with its id as "
    "workspace_id."
)

logger = logging.getLogger(__name__)

_MAX_ASSET_BYTES = 200 * 1024 * 1024
_ASSET_FETCH_TIMEOUT_SECONDS = 60.0
_FETCH_CHUNK_BYTES = 1024 * 1024
# A client file link (ChatGPT's download_url) may hop to its storage host; each hop is
# checked like the first.
_FILE_URL_MAX_REDIRECTS = 3
# What agents put in content_base64 when they hold a file instead of its bytes.
_PATH_PREFIXES = ("/", "./", "~/", "file:", "sandbox:")
# A pin drawn from a template waits on the API's render budget (60 s, the wait for a free
# renderer included) plus photo downloads, which is longer than the SDK's 30 s default.
_TEMPLATE_DRAW_TIMEOUT_SECONDS = 90.0
# create_pins_batch draws template entries one at a time, a few seconds each. It starts no
# new entry after this long, so the whole call stays inside an AI client's tool timeout.
_BATCH_DRAW_BUDGET_SECONDS = 45.0
# A template entry answered 503 render_busy is sent again this many times, each after the
# Retry-After the API gives (1 to 60 s).
_RENDER_BUSY_RETRIES = 2
_RENDER_BUSY_MAX_WAIT_SECONDS = 60
# Indirections so tests can drive the batch's clock and waits.
_clock = time.monotonic
_sleep = asyncio.sleep
# Which workspace each API key works in, for dashboard links. A key's workspace
# never changes (a workspace moved to another organization keeps its id), so an answer is
# kept while the process runs, for this many keys. No answer (the workspace list is not
# released to the organization yet, an organization key, a failure) is asked again after
# _WORKSPACE_RETRY_SECONDS.
_WORKSPACE_CACHE_SIZE = 1024
_WORKSPACE_RETRY_SECONDS = 300.0
TEMPLATES_NOT_AVAILABLE = (
    "PinBridge API error (404) [templates_not_available]: Pin templates are not turned on "
    "for this workspace yet. Fix: make the pin from an image instead (image_url or asset_id)."
)


def _parse_iso_datetime(value: str, field: str = "timestamp") -> datetime:
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        return datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(
            f"{field} must be an ISO 8601 timestamp such as 2026-04-01T10:00:00Z (got {value!r})"
        ) from exc


def _decode_base64(value: str) -> bytes:
    """Decode base64 the way agents produce it: line-wrapped, possibly unpadded."""
    compact = "".join(value.split())
    if compact.startswith("data:") and "," in compact:
        compact = compact.split(",", 1)[1]
    compact += "=" * (-len(compact) % 4)
    try:
        return base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        if value.strip().startswith(_PATH_PREFIXES):
            raise ValueError(
                "content_base64 holds a file path, not the file's bytes; pass the file in "
                "the file parameter instead (ChatGPT fills it from an attached or "
                "generated image), or use source_url for a public link"
            ) from exc
        raise ValueError("content_base64 is not valid base64") from exc


# One path segment. UUIDs, numeric board ids and the server's own id tokens fit.
# Dots, slashes, query markers and whitespace do not, so a tool argument cannot
# retarget another API route (get_pin("../api-keys")).
_PATH_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_NAT64_PREFIXES = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
)


def _path_id(value: str, name: str) -> str:
    """Validate one URL path id and percent-encode it for the SDK URL builder.

    The SDK interpolates path params with ``str.format`` and does not quote them,
    so ``../`` is normalized by ``urljoin`` onto a different route. Reject that
    before any client is opened. The allowed alphabet has nothing for ``quote``
    to escape; quoting is a second barrier if a caller skips the pattern.
    """
    if not isinstance(value, str) or _PATH_ID.fullmatch(value) is None:
        raise ValueError(
            f"{name} must be a single id of letters, digits, '_' or '-' "
            "(a UUID or a numeric board id). Slashes, dots, spaces and query "
            "characters are not allowed."
        )
    return quote(value, safe="-_")


def _optional_path_id(value: str | None, name: str) -> str | None:
    if value is None:
        return None
    return _path_id(value, name)


def _address_is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        return _address_is_public(mapped)
    if (
        address.is_multicast
        or address.is_unspecified
        or address.is_loopback
        or address.is_link_local
        or address.is_private
        or address.is_reserved
    ):
        return False
    if address.version == 6 and any(address in network for network in _NAT64_PREFIXES):
        return False
    return bool(address.is_global)


def _resolve_public_ip(hostname: str) -> str | None:
    """Return one validated global address, or None when any answer is unsafe.

    The address comes from this lookup. Callers connect to it directly so a later
    lookup cannot rebind the name onto a private address.
    """
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror:
        return None
    if not infos:
        return None
    chosen: str | None = None
    for info in infos:
        raw = info[4][0]
        if isinstance(raw, str) and "%" in raw:
            raw = raw.split("%", 1)[0]
        try:
            address = ipaddress.ip_address(raw)
        except ValueError:
            return None
        if not _address_is_public(address):
            return None
        if chosen is None:
            chosen = str(address)
    return chosen


def _host_is_public(hostname: str) -> bool:
    """Resolve a hostname and refuse anything that is not a globally routable address."""
    return _resolve_public_ip(hostname) is not None


async def _check_public_url(url: str, field: str) -> str:
    """Return the public IP this URL's connection must be pinned to."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"{field} must be an http(s) URL")
    ip = await asyncio.to_thread(_resolve_public_ip, parsed.hostname)
    if ip is None:
        raise ValueError(
            f"{field} must point at a public host; private, loopback and link-local "
            "addresses are refused"
        )
    return ip


def _pin_url(url: str, ip: str, pins: dict[str, str]) -> None:
    """Map every host form httpx/httpcore may dial onto the validated IP."""
    parsed = urlparse(url)
    if parsed.hostname:
        pins[parsed.hostname] = ip
    try:
        as_url = httpx.URL(url)
    except httpx.InvalidURL:
        return
    if as_url.host:
        pins[as_url.host] = ip
    raw_host = as_url.raw_host.decode("ascii", "replace")
    if raw_host:
        pins[raw_host] = ip


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    """Dial a pre-resolved IP while the request keeps the original host.

    httpcore uses the URL host for the Host header and TLS SNI, and passes that
    same host to ``connect_tcp``. Substituting the pinned IP here is the only
    dial, so a second DNS answer cannot move the connection.
    """

    def __init__(self, pins: dict[str, str], inner: httpcore.AsyncNetworkBackend) -> None:
        self._pins = pins
        self._inner = inner

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        pinned = self._pins.get(host)
        if pinned is None:
            raise httpcore.ConnectError("Refusing a connection that was not pinned to a public IP")
        return await self._inner.connect_tcp(
            pinned,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("Public asset fetches do not use unix sockets")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _public_client(pins: dict[str, str]) -> httpx.AsyncClient:
    """HTTP client for public asset fetches.

    ``trust_env=False`` ignores HTTP(S)_PROXY so a proxy cannot see signed file
    URLs or retarget the connection. Redirects stay off; each hop is checked.
    """
    transport = httpx.AsyncHTTPTransport(trust_env=False, retries=0)
    transport._pool._network_backend = _PinnedBackend(pins, transport._pool._network_backend)
    return httpx.AsyncClient(
        transport=transport,
        timeout=_ASSET_FETCH_TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
    )


async def _redirect_target_message(current: str, location: str | None, field: str) -> str:
    """Describe a redirect without echoing a non-public Location."""
    if not location:
        return f"{field} redirects without a usable location"
    absolute = urljoin(current, location)
    parsed = urlparse(absolute)
    host = parsed.hostname
    if (
        parsed.scheme in {"http", "https"}
        and host
        and await asyncio.to_thread(_resolve_public_ip, host)
    ):
        return f"{field} redirects; pass the final URL it redirects to ({absolute})"
    return f"{field} redirects to a non-public host"


async def _fetch_public_url(
    url: str, content_type: str | None, *, field: str = "source_url", max_redirects: int = 0
) -> tuple[bytes, str | None]:
    """Download a public URL with SSRF and size guards.

    Only http(s) and only globally routable hosts. The TCP connection is pinned to
    the address that passed that check, with the original host kept for Host and
    TLS SNI. Every redirect hop is resolved and pinned again. ``source_url`` allows
    no redirects. A non-public Location is never copied into the error.
    """
    pins: dict[str, str] = {}
    async with _public_client(pins) as fetcher:
        for _hop in range(max_redirects + 1):
            ip = await _check_public_url(url, field)
            pins.clear()
            _pin_url(url, ip, pins)
            async with fetcher.stream("GET", url) as fetched:
                if 300 <= fetched.status_code < 400:
                    location = fetched.headers.get("location")
                    if max_redirects == 0:
                        raise ValueError(await _redirect_target_message(url, location, field))
                    if not location:
                        raise ValueError(f"{field} redirects without a location")
                    url = urljoin(url, location)
                    continue
                if fetched.status_code >= 400:
                    raise ValueError(
                        f"Could not fetch {field} (HTTP {fetched.status_code}); the URL must "
                        "be publicly readable."
                    )
                declared = fetched.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > _MAX_ASSET_BYTES:
                    raise ValueError("The asset exceeds the 200 MB upload ceiling")
                chunks: list[bytes] = []
                total = 0
                async for chunk in fetched.aiter_bytes(_FETCH_CHUNK_BYTES):
                    total += len(chunk)
                    if total > _MAX_ASSET_BYTES:
                        raise ValueError("The asset exceeds the 200 MB upload ceiling")
                    chunks.append(chunk)
                if not content_type:
                    header = fetched.headers.get("content-type", "")
                    content_type = header.split(";", 1)[0].strip() or None
                return b"".join(chunks), content_type
    raise ValueError(f"{field} redirects more than {max_redirects} times")


def _normalize_terms(terms: str | list[str]) -> list[str]:
    if isinstance(terms, str):
        raw_terms = [segment.strip() for segment in terms.split(",")]
    else:
        raw_terms = [segment.strip() for segment in terms]
    return [term for term in raw_terms if term]


def _clean(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Drop ``None`` values so optional tool arguments are not sent as nulls."""
    return {key: value for key, value in payload.items() if value is not None}


def _dump(value: Any) -> Any:
    """Serialize an SDK model (or pass a plain dict/list through)."""
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return value


async def _aclose_client(client: Any) -> None:
    close = getattr(client, "aclose", None)
    if close is not None:
        await close()


# The fields list_pins returns by default. A full pin also carries the
# description, alt text, media URLs (twice) and bookkeeping ids, about three times
# the size, which floods an AI client's context on a 200-row page.
PIN_SUMMARY_FIELDS: tuple[str, ...] = (
    "id",
    "title",
    "status",
    "board_id",
    "pinterest_account_id",
    "pinterest_pin_id",
    "link_url",
    "error_code",
    "error_message",
    "created_at",
    "published_at",
    "removed_from_pinterest_at",
)


def _summarize_pin(pin: Any) -> Any:
    if not isinstance(pin, Mapping):
        return pin
    return {field: pin.get(field) for field in PIN_SUMMARY_FIELDS}


# The fields list_templates returns. The API's list also carries the deprecated niche,
# the template's own key and bookkeeping the assistant does not need.
TEMPLATE_SUMMARY_FIELDS: tuple[str, ...] = (
    "id",
    "name",
    "description",
    "niches",
    "tags",
    "source",
    "version",
    "visibility",
    "maker",
    "review",
    "pins_count",
    "copies_count",
    "uses_uploads",
    "updated_at",
)
# What an input of a template's definition may say about the values it takes.
_INPUT_FIELDS: tuple[str, ...] = (
    "type",
    "label",
    "required",
    "min_length",
    "max_length",
    "min",
    "max",
    "default",
)


def _summarize_template(template: Any) -> Any:
    if not isinstance(template, Mapping):
        return template
    return {field: template.get(field) for field in TEMPLATE_SUMMARY_FIELDS}


def _template_view(template: Any, *, detail: str) -> Any:
    """One template as an assistant needs it: its size and the inputs a pin takes."""
    if not isinstance(template, Mapping):
        return template
    definition = template.get("definition")
    definition = definition if isinstance(definition, Mapping) else {}
    canvas = definition.get("canvas")
    canvas = canvas if isinstance(canvas, Mapping) else {}
    raw_inputs = definition.get("inputs")
    inputs = {
        name: {key: spec[key] for key in _INPUT_FIELDS if key in spec}
        for name, spec in (raw_inputs.items() if isinstance(raw_inputs, Mapping) else ())
        if isinstance(spec, Mapping)
    }
    view = {
        **_summarize_template(template),
        "size": {"width": canvas.get("width"), "height": canvas.get("height")},
        "inputs": inputs,
        "sample_inputs": template.get("sample_inputs") or {},
    }
    if detail == "full":
        view["definition"] = dict(definition)
    return view


def _templates_not_available(exc: NotFoundError) -> bool:
    """A template route answering a bare 404 means the workspace has no pin templates.

    The API answers 404 "Not Found" from its feature gate, and "Template not found" for
    an id the workspace cannot see.
    """
    return exc.message.strip().lower() == "not found"


def _retry_after_seconds(exc: APIError) -> int:
    response = getattr(exc, "response", None)
    raw = response.headers.get("retry-after", "") if response is not None else ""
    try:
        seconds = int(raw)
    except (TypeError, ValueError):
        seconds = 5
    return min(_RENDER_BUSY_MAX_WAIT_SECONDS, max(1, seconds))


def _entry_error(exc: Exception) -> dict[str, Any]:
    """A per-entry error in the shape the API's batch uses: the error envelope."""
    if isinstance(exc, APIError):
        envelope = _error_envelope(exc.details)
        return {
            **envelope,
            "code": envelope.get("code") or exc.code,
            "message": envelope.get("message") or exc.message,
            "status_code": exc.status_code,
        }
    return {"code": "error", "message": str(exc)}


def _sent_at(response: Any, elapsed: float) -> datetime:
    """When the request reached the API, by the API's clock: its Date header minus the wait.

    Using the API's clock keeps a client whose clock is off from misreading pin ages.
    Without a Date header the local clock stands in.
    """
    answered: datetime | None = None
    raw = getattr(response, "headers", {}).get("date")
    if raw:
        try:
            answered = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            answered = None
    if answered is None or answered.tzinfo is None:
        answered = datetime.now().astimezone()
    return answered - timedelta(seconds=elapsed)


def _created_before(pin: Any, sent_at: datetime) -> bool:
    """True when the API returned a pin made before the request: an idempotency-key hit.

    POST /v1/pins answers 201 with the existing pin on a replay, so the pin's age is the
    only sign. A new pin is saved while the request runs, so it is never older than
    ``sent_at``: the Date header is rounded down and can lag, which only moves ``sent_at``
    earlier. A replay of a pin made in the last second or two reads as created.
    """
    if not isinstance(pin, Mapping) or not isinstance(pin.get("created_at"), str):
        return False
    try:
        created = _parse_iso_datetime(pin["created_at"])
    except ValueError:
        return False
    if created.tzinfo is None:
        return False
    return created < sent_at - timedelta(seconds=0.5)


def _page(response: Any, *, limit: int, offset: int) -> dict[str, Any]:
    """Wrap a list response with the API's ``X-Total-Count`` so callers can page.

    ``total`` is None against an API older than 1.34, which does not send the
    header; ``has_more`` then falls back to "this page was full".
    """
    items = response.json()
    raw_total = response.headers.get("X-Total-Count")
    total = int(raw_total) if raw_total is not None and raw_total.isdigit() else None
    has_more = offset + len(items) < total if total is not None else len(items) == limit
    return {"items": items, "total": total, "limit": limit, "offset": offset, "has_more": has_more}


def _error_envelope(details: Any) -> dict[str, Any]:
    """Pull the documented ``error`` envelope out of an API error body, if present."""
    if not isinstance(details, Mapping):
        return {}
    envelope = details.get("error")
    if isinstance(envelope, Mapping):
        return dict(envelope)
    detail = details.get("detail")
    if isinstance(detail, Mapping) and isinstance(detail.get("error"), Mapping):
        return dict(detail["error"])
    return {}


class PinBridgeService:
    """Thin async wrapper around the PinBridge SDK."""

    def __init__(
        self,
        settings: Settings,
        *,
        client_factory: type[AsyncPinbridgeClient] | Any = AsyncPinbridgeClient,
    ) -> None:
        self.settings = settings
        self._client_factory = client_factory
        # sha256 of the key -> (workspace id or None, when a None may be asked again).
        self._workspace_ids: OrderedDict[str, tuple[str | None, float]] = OrderedDict()

    def resolve_api_key(self) -> str:
        api_key = get_current_api_key() or self.settings.pinbridge_api_key
        if api_key is None:
            raise RuntimeError(
                "No PinBridge API key available. Send Authorization: Bearer <PinBridge API key> "
                "or set PINBRIDGE_MCP_PINBRIDGE_API_KEY."
            )
        return api_key

    @asynccontextmanager
    async def client(
        self,
        *,
        timeout: float | None = None,
        api_key: str | None = None,
        workspace_id: str | None = None,
    ) -> Any:
        """An SDK client for the caller's key. ``workspace_id`` runs the calls in that
        workspace (the ``PinBridge-Workspace`` header): an organization key needs it for
        calls that name no Pinterest account, pin or schedule."""
        options: dict[str, Any] = {"timeout": timeout} if timeout is not None else {}
        if workspace_id:
            options["headers"] = {WORKSPACE_HEADER: workspace_id}
        client = self._client_factory(
            base_url=self.settings.pinbridge_base_url,
            api_key=api_key or self.resolve_api_key(),
            user_agent=f"pinbridge-mcp/{__version__}",
            **options,
        )
        try:
            yield client
        finally:
            await _aclose_client(client)

    # ------------------------------------------------------------------ info

    async def server_info(self) -> dict[str, Any]:
        return {
            "server": "pinbridge-mcp",
            "version": __version__,
            "pinbridge_base_url": self.settings.pinbridge_base_url,
            "public_base_url": self.settings.normalized_public_base_url,
            "auth_mode": "bearer_api_key_passthrough",
            "workspace_scope": "api_key",
            "streamable_http_path": self.settings.streamable_http_path,
            "write_tools_enabled": self.settings.enable_write_tools,
            "requires_pinbridge_api": ">=1.34",
        }

    async def workspace_id(self, api_key: str | None = None) -> str | None:
        """The workspace the API key works in, or None when the API does not say.

        Read once from ``GET /v1/workspaces`` and kept per key. A 404 (the list is not
        released to the organization), a key that reaches several workspaces, or any
        failure gives None, and links then open the dashboard as before. Never raises.
        """
        try:
            key = api_key or self.resolve_api_key()
        except RuntimeError:
            return None
        cache_key = hashlib.sha256(key.encode()).hexdigest()
        now = _clock()
        cached = self._workspace_ids.get(cache_key)
        if cached is not None and (cached[0] is not None or now < cached[1]):
            self._workspace_ids.move_to_end(cache_key)
            return cached[0]
        found: str | None = None
        try:
            async with self.client(api_key=key) as client:
                response = await client.request("GET", "/v1/workspaces")
            found = active_workspace_id(response.json())
        except Exception as exc:  # noqa: BLE001 - a link without a workspace still works
            logger.info("workspace_lookup_skipped error=%s", type(exc).__name__)
        self._workspace_ids[cache_key] = (found, now + _WORKSPACE_RETRY_SECONDS)
        self._workspace_ids.move_to_end(cache_key)
        while len(self._workspace_ids) > _WORKSPACE_CACHE_SIZE:
            self._workspace_ids.popitem(last=False)
        return found

    # ------------------------------------------------------------------ accounts / boards

    async def list_workspaces(self) -> dict[str, Any]:
        """The workspaces this key reaches: one for a workspace key, every open workspace
        of the organization for an organization key (``scope`` ``organization``)."""
        try:
            async with self.client() as client:
                response = await client.request("GET", "/v1/workspaces")
        except NotFoundError:
            # The list is not released to this organization: it has one workspace.
            return {
                "scope": "workspace",
                "organization": None,
                "active_workspace_id": None,
                "workspaces": [],
                "note": "This connection works in one workspace; no workspace_id is needed.",
            }
        payload = response.json()
        workspaces = [
            {
                "id": item.get("id"),
                "name": item.get("name"),
                "environment": item.get("environment"),
                "is_active": item.get("is_active"),
                "pinterest_accounts": item.get("pinterest_accounts"),
                "pins_this_month": item.get("pins_this_month"),
            }
            for item in payload.get("workspaces") or []
            if isinstance(item, Mapping)
        ]
        return {
            "scope": payload.get("scope"),
            "organization": payload.get("organization"),
            "active_workspace_id": payload.get("active_workspace_id"),
            "workspaces": workspaces,
        }

    async def connect_pinterest_url(self) -> str:
        """The dashboard's Get started page, which opens on the Connect Pinterest step, in
        the key's workspace."""
        url = f"{self.settings.normalized_app_base_url}/app?section=get-started&from=assistant"
        return with_workspace(url, await self.workspace_id())

    async def list_pinterest_accounts(self) -> dict[str, Any]:
        async with self.client() as client:
            accounts = await client.pinterest.list_accounts()
        items = [_dump(account) for account in accounts]
        connect_url = await self.connect_pinterest_url()
        return {
            "items": items,
            "connect_url": connect_url,
            "next_step": (
                None
                if items
                else (
                    "No Pinterest account is connected to this workspace yet, so nothing "
                    "can be published. Give the user this link to connect one in the "
                    f"PinBridge dashboard (about a minute): {connect_url}. When they say "
                    "it's done, call list_pinterest_accounts again."
                )
            ),
        }

    async def list_boards(self, account_id: str) -> list[dict[str, Any]]:
        account_id = _path_id(account_id, "account_id")
        async with self.client() as client:
            boards = await client.pinterest.list_boards(account_id)
        return [_dump(board) for board in boards]

    async def check_board_access(
        self, *, account_id: str, board_id: str, fresh: bool = False
    ) -> dict[str, Any]:
        account_id = _path_id(account_id, "account_id")
        board_id = _path_id(board_id, "board_id")
        params: dict[str, Any] = {"account_id": account_id}
        if fresh:
            params["fresh"] = "true"
        async with self.client() as client:
            response = await client.request(
                "GET",
                "/v1/pinterest/boards/{board_id}/access",
                path_params={"board_id": board_id},
                params=params,
            )
        return response.json()

    async def list_related_terms(
        self,
        *,
        account_id: str,
        terms: str | list[str],
        exact_match: bool = False,
    ) -> dict[str, Any]:
        account_id = _path_id(account_id, "account_id")
        normalized_terms = _normalize_terms(terms)
        if not normalized_terms:
            raise ValueError("At least one non-empty term is required")

        async with self.client() as client:
            response = await client.pinterest.list_related_terms(
                account_id=account_id,
                terms=normalized_terms,
                exact_match=exact_match,
            )
        return _dump(response)

    # ------------------------------------------------------------------ assets

    async def upload_asset(
        self,
        *,
        filename: str,
        content_base64: str | None = None,
        source_url: str | None = None,
        file_url: str | None = None,
        content_type: str | None = None,
        asset_type: str = "image",
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Upload an image or video and return the asset (``id`` feeds ``asset_id``).

        ``file_url`` is the download link of a file the client handed over (ChatGPT's
        file params); it is fetched like ``source_url`` but may redirect.
        """
        if asset_type not in {"image", "video"}:
            raise ValueError("asset_type must be 'image' or 'video'")
        if sum(bool(source) for source in (content_base64, source_url, file_url)) != 1:
            raise ValueError("Provide exactly one of file, content_base64 or source_url")

        if content_base64:
            data = _decode_base64(content_base64)
        elif source_url:
            data, content_type = await _fetch_public_url(source_url, content_type)
        else:
            assert file_url is not None
            data, content_type = await _fetch_public_url(
                file_url,
                content_type,
                field="file.download_url",
                max_redirects=_FILE_URL_MAX_REDIRECTS,
            )
        if not data:
            raise ValueError("The asset is empty")
        if len(data) > _MAX_ASSET_BYTES:
            raise ValueError("The asset exceeds the 200 MB upload ceiling")

        async with self.client(workspace_id=workspace_id) as client:
            uploader = (
                client.assets.upload_image if asset_type == "image" else client.assets.upload_video
            )
            asset = await uploader(data, filename=filename, content_type=content_type)
        return _dump(asset)

    async def delete_asset(
        self, asset_id: str, *, confirm: bool = False, workspace_id: str | None = None
    ) -> dict[str, Any]:
        """Delete an uploaded asset; without ``confirm`` the API refuses one pins still use."""
        asset_id = _path_id(asset_id, "asset_id")
        async with self.client(workspace_id=workspace_id) as client:
            outcome = await client.assets.delete(asset_id, confirm=confirm)
        return {"asset_id": asset_id, **_dump(outcome)}

    # ------------------------------------------------------------------ templates

    async def list_templates(
        self,
        *,
        source: str | None = None,
        niche: list[str] | None = None,
        q: str | None = None,
        sort: str = "updated",
        limit: int = 20,
        offset: int = 0,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        params = _clean(
            {
                "source": source,
                "niche": [slug for slug in niche or [] if slug.strip()] or None,
                "q": q,
                "sort": sort,
                "limit": limit,
                "offset": offset,
            }
        )
        try:
            async with self.client(workspace_id=workspace_id) as client:
                response = await client.request("GET", "/v1/templates", params=params)
        except NotFoundError as exc:
            if _templates_not_available(exc):
                raise ValueError(TEMPLATES_NOT_AVAILABLE) from exc
            raise
        page = _page(response, limit=limit, offset=offset)
        page["items"] = [_summarize_template(item) for item in page["items"]]
        return page

    async def get_template(
        self,
        template_id: str,
        *,
        gallery: bool = False,
        detail: str = "inputs",
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        template_id = _path_id(template_id, "template_id")
        params = {"gallery": "true"} if gallery else None
        try:
            async with self.client(workspace_id=workspace_id) as client:
                response = await client.request(
                    "GET",
                    "/v1/templates/{template_id}",
                    path_params={"template_id": template_id},
                    params=params,
                )
        except NotFoundError as exc:
            if _templates_not_available(exc):
                raise ValueError(TEMPLATES_NOT_AVAILABLE) from exc
            raise
        return _template_view(response.json(), detail=detail)

    # ------------------------------------------------------------------ pins

    async def list_pins(
        self,
        *,
        limit: int = 20,
        offset: int = 0,
        account_id: str | None = None,
        board_id: str | None = None,
        status: str | None = None,
        error_code: str | None = None,
        since: str | None = None,
        until: str | None = None,
        q: str | None = None,
        sort: str | None = None,
        removed: bool | None = None,
        detail: str = "summary",
    ) -> dict[str, Any]:
        account_id = _optional_path_id(account_id, "account_id")
        board_id = _optional_path_id(board_id, "board_id")
        params = _clean(
            {
                "limit": limit,
                "offset": offset,
                "account_id": account_id,
                "board_id": board_id,
                "status": status,
                "error_code": error_code,
                "since": _parse_iso_datetime(since, "since").isoformat() if since else None,
                "until": _parse_iso_datetime(until, "until").isoformat() if until else None,
                "q": q,
                "sort": sort,
                "removed": None if removed is None else ("true" if removed else "false"),
            }
        )
        async with self.client() as client:
            response = await client.request("GET", "/v1/pins", params=params)
        page = _page(response, limit=limit, offset=offset)
        if detail != "full":
            page["items"] = [_summarize_pin(pin) for pin in page["items"]]
        return page

    async def get_pin(self, pin_id: str) -> dict[str, Any]:
        pin_id = _path_id(pin_id, "pin_id")
        async with self.client() as client:
            response = await client.request(
                "GET", "/v1/pins/{pin_id}", path_params={"pin_id": pin_id}
            )
        return response.json()

    def _pin_payload(
        self,
        *,
        account_id: str,
        board_id: str,
        title: str,
        image_url: str | None,
        asset_id: str | None,
        description: str | None,
        alt_text: str | None,
        dominant_color: str | None,
        cover_image_url: str | None,
        cover_image_asset_id: str | None,
        link_url: str | None,
        idempotency_key: str | None,
        ai_disclosures: list[str] | None = None,
        template_id: str | None = None,
        template_version: int | None = None,
        template_inputs: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return _clean(
            {
                "account_id": account_id,
                "board_id": board_id,
                "title": title,
                "description": description,
                "alt_text": alt_text,
                "ai_disclosures": ai_disclosures,
                "dominant_color": dominant_color,
                "cover_image_url": cover_image_url,
                "cover_image_asset_id": cover_image_asset_id,
                "link_url": link_url,
                "image_url": image_url,
                "asset_id": asset_id,
                "template_id": template_id,
                "template_version": template_version,
                "template_inputs": dict(template_inputs) if template_inputs is not None else None,
                "idempotency_key": idempotency_key or uuid4().hex,
            }
        )

    @staticmethod
    def _draw_timeout(payload: Mapping[str, Any]) -> float | None:
        """A longer HTTP timeout when the API draws the image from a template."""
        if payload.get("template_inputs") is None:
            return None
        return _TEMPLATE_DRAW_TIMEOUT_SECONDS

    async def validate_pin(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        async with self.client(timeout=self._draw_timeout(payload)) as client:
            response = await client.request("POST", "/v1/pins/validate", json=dict(payload))
        return response.json()

    async def create_pin(
        self,
        *,
        account_id: str,
        board_id: str,
        title: str,
        image_url: str | None = None,
        asset_id: str | None = None,
        description: str | None = None,
        alt_text: str | None = None,
        dominant_color: str | None = None,
        cover_image_url: str | None = None,
        cover_image_asset_id: str | None = None,
        link_url: str | None = None,
        idempotency_key: str | None = None,
        dry_run: bool = False,
        ai_disclosures: list[str] | None = None,
        template_id: str | None = None,
        template_version: int | None = None,
        template_inputs: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        account_id = _path_id(account_id, "account_id")
        board_id = _path_id(board_id, "board_id")
        asset_id = _optional_path_id(asset_id, "asset_id")
        cover_image_asset_id = _optional_path_id(cover_image_asset_id, "cover_image_asset_id")
        template_id = _optional_path_id(template_id, "template_id")
        payload = self._pin_payload(
            account_id=account_id,
            board_id=board_id,
            title=title,
            image_url=image_url,
            asset_id=asset_id,
            description=description,
            alt_text=alt_text,
            dominant_color=dominant_color,
            cover_image_url=cover_image_url,
            cover_image_asset_id=cover_image_asset_id,
            link_url=link_url,
            idempotency_key=idempotency_key,
            ai_disclosures=ai_disclosures,
            template_id=template_id,
            template_version=template_version,
            template_inputs=template_inputs,
        )
        if dry_run:
            return await self.validate_pin(payload)
        # Raw JSON rather than the SDK model, which drops fields newer than the SDK
        # (ai_disclosures, DEV-913; template_id and template_version, DEV-718).
        async with self.client(timeout=self._draw_timeout(payload)) as client:
            response = await client.request("POST", "/v1/pins", json=payload)
        return response.json()

    async def create_pins_batch(self, pins: list[Mapping[str, Any]]) -> dict[str, Any]:
        """Publish several pins; entries drawn from a template go one at a time.

        The API's batch endpoint refuses ``template_inputs`` (a draw takes seconds), so
        those entries are sent to ``POST /v1/pins`` one after the other, waiting out
        ``render_busy``, and folded back into the batch's answer in their original order.
        Entries not reached within the time budget come back as ``not_sent``.
        """
        if not pins:
            raise ValueError("pins must contain at least one entry")
        entries: list[dict[str, Any]] = []
        for index, item in enumerate(pins):
            entry = _clean(dict(item))
            for required in ("account_id", "board_id", "title"):
                if not entry.get(required):
                    raise ValueError(f"pins[{index}] is missing required field '{required}'")
            for id_field in (
                "account_id",
                "board_id",
                "asset_id",
                "cover_image_asset_id",
                "template_id",
            ):
                if entry.get(id_field) is not None:
                    entry[id_field] = _path_id(entry[id_field], f"pins[{index}].{id_field}")
            entry.setdefault("idempotency_key", uuid4().hex)
            entries.append(entry)
        drawn = [index for index, entry in enumerate(entries) if "template_inputs" in entry]
        plain = [index for index, entry in enumerate(entries) if "template_inputs" not in entry]

        results: dict[int, dict[str, Any]] = {}
        headroom: Any = None
        if plain:
            async with self.client() as client:
                response = await client.request(
                    "POST", "/v1/pins/batch", json={"pins": [entries[i] for i in plain]}
                )
            answer = response.json()
            if not drawn:
                return answer
            headroom = answer.get("headroom")
            for result in answer.get("results") or []:
                original = plain[result["index"]]
                results[original] = {**result, "index": original}

        # No entry starts once the slowest draw so far would no longer fit in the budget,
        # so one call stays well under the minute MCP clients tend to wait for a tool.
        # While the renderers are busy (render_busy), nothing is sent before the API's
        # Retry-After has passed; when that wait does not fit, the rest is left unsent.
        deadline = _clock() + _BATCH_DRAW_BUDGET_SECONDS
        slowest = 0.0
        busy_for: int | None = None
        for index in drawn:
            begun = _clock()
            if busy_for is not None or begun + slowest >= deadline:
                results[index] = self._not_sent(index, entries[index], busy_for=busy_for)
                continue
            result, busy_for = await self._create_drawn_pin(index, entries[index], deadline)
            if result is None:
                results[index] = self._not_sent(index, entries[index], busy_for=busy_for)
                continue
            results[index] = result
            slowest = max(slowest, _clock() - begun)

        ordered = [results[index] for index in range(len(entries)) if index in results]
        counts = {status: 0 for status in ("created", "existing", "failed", "not_sent")}
        for result in ordered:
            counts[result["status"]] = counts.get(result["status"], 0) + 1
        return {
            "created_count": counts["created"],
            "existing_count": counts["existing"],
            "failed_count": counts["failed"],
            "not_sent_count": counts["not_sent"],
            "results": ordered,
            "headroom": headroom,
        }

    async def _create_drawn_pin(
        self, index: int, entry: dict[str, Any], deadline: float
    ) -> tuple[dict[str, Any] | None, int | None]:
        """Create one template-drawn pin of a batch, waiting out render_busy.

        Returns the entry's result, or ``(None, seconds)`` when the renderers stayed busy
        and the next try may come only after ``seconds``: the caller leaves it unsent.
        """
        key = entry["idempotency_key"]
        for attempt in range(_RENDER_BUSY_RETRIES + 1):
            started = time.monotonic()
            try:
                async with self.client(timeout=_TEMPLATE_DRAW_TIMEOUT_SECONDS) as client:
                    response = await client.request("POST", "/v1/pins", json=entry)
            except APIError as exc:
                error = _entry_error(exc)
                if error.get("code") != "render_busy":
                    return {
                        "index": index,
                        "idempotency_key": key,
                        "status": "failed",
                        "pin": None,
                        "error": error,
                    }, None
                wait = _retry_after_seconds(exc)
                if attempt == _RENDER_BUSY_RETRIES or _clock() + wait >= deadline:
                    return None, wait
                await _sleep(wait)
                continue
            pin = response.json()
            sent_at = _sent_at(response, time.monotonic() - started)
            return {
                "index": index,
                "idempotency_key": key,
                "status": "existing" if _created_before(pin, sent_at) else "created",
                "pin": pin,
                "error": None,
            }, None
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    def _not_sent(index: int, entry: dict[str, Any], *, busy_for: int | None) -> dict[str, Any]:
        if busy_for is None:
            error = {
                "code": "not_sent",
                "message": (
                    "Not sent: pins drawn from a template take a few seconds each, and this "
                    "call ran out of time before reaching this one."
                ),
                "remediation": (
                    "Send the not_sent entries again in a new create_pins_batch call with "
                    "the same idempotency keys."
                ),
            }
        else:
            error = {
                "code": "not_sent",
                "message": "Not sent: every renderer is busy drawing other pins.",
                "remediation": (
                    f"Wait {busy_for} seconds, then send the not_sent entries again in a new "
                    "create_pins_batch call with the same idempotency keys."
                ),
                "retry_after_seconds": busy_for,
            }
        return {
            "index": index,
            "idempotency_key": entry["idempotency_key"],
            "status": "not_sent",
            "pin": None,
            "error": error,
        }

    async def update_pin(
        self,
        pin_id: str,
        *,
        title: str | None = None,
        description: str | None = None,
        link_url: str | None = None,
        alt_text: str | None = None,
        board_id: str | None = None,
        ai_disclosures: list[str] | None = None,
    ) -> dict[str, Any]:
        pin_id = _path_id(pin_id, "pin_id")
        board_id = _optional_path_id(board_id, "board_id")
        payload = _clean(
            {
                "title": title,
                "description": description,
                "link_url": link_url,
                "alt_text": alt_text,
                "ai_disclosures": ai_disclosures,
                "board_id": board_id,
            }
        )
        if not payload:
            raise ValueError("Provide at least one field to update")
        async with self.client() as client:
            response = await client.request(
                "PATCH", "/v1/pins/{pin_id}", path_params={"pin_id": pin_id}, json=payload
            )
        return response.json()

    async def delete_pin(
        self, pin_id: str, *, delete_from_pinterest: bool = True
    ) -> dict[str, Any]:
        pin_id = _path_id(pin_id, "pin_id")
        params = {"delete_from_pinterest": "true"} if delete_from_pinterest else None
        async with self.client() as client:
            response = await client.request(
                "DELETE", "/v1/pins/{pin_id}", path_params={"pin_id": pin_id}, params=params
            )
        if response.status_code == 204 or not response.content:
            # API >= 1.30 answers the flagged variant with a 200 body; a bare 204
            # means an older API ignored the flag and only dropped the record.
            return {
                "id": pin_id,
                "deleted": True,
                "removed_from_pinterest": False,
                "pinterest_pin_id": None,
                "reason": "api_version_too_old" if delete_from_pinterest else "record_only",
                **(
                    {
                        "warning": (
                            "The PinBridge API behind this server predates 1.30: the record "
                            "was deleted but the pin is still live on Pinterest."
                        )
                    }
                    if delete_from_pinterest
                    else {}
                ),
            }
        return response.json()

    async def retry_pin(
        self, pin_id: str, *, board_id: str | None = None, account_id: str | None = None
    ) -> dict[str, Any]:
        pin_id = _path_id(pin_id, "pin_id")
        board_id = _optional_path_id(board_id, "board_id")
        account_id = _optional_path_id(account_id, "account_id")
        overrides = _clean({"board_id": board_id, "account_id": account_id})
        async with self.client() as client:
            pin = await client.pins.retry(pin_id, overrides or None)
        return _dump(pin)

    async def get_pin_analytics(
        self,
        pin_id: str,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        metrics: str | None = None,
        source: str | None = None,
        include_daily: bool | None = None,
    ) -> dict[str, Any]:
        pin_id = _path_id(pin_id, "pin_id")
        daily = None if include_daily is None else ("true" if include_daily else "false")
        params = _clean(
            {
                "start_date": start_date,
                "end_date": end_date,
                "metrics": metrics,
                "source": source,
                "include_daily": daily,
            }
        )
        async with self.client() as client:
            response = await client.request(
                "GET", "/v1/pins/{pin_id}/analytics", path_params={"pin_id": pin_id}, params=params
            )
        return response.json()

    async def get_account_analytics(
        self,
        account_id: str,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        metrics: str | None = None,
        source: str | None = None,
        include_daily: bool | None = None,
    ) -> dict[str, Any]:
        account_id = _path_id(account_id, "account_id")
        daily = None if include_daily is None else ("true" if include_daily else "false")
        params = _clean(
            {
                "start_date": start_date,
                "end_date": end_date,
                "metrics": metrics,
                "source": source,
                "include_daily": daily,
            }
        )
        async with self.client() as client:
            response = await client.request(
                "GET",
                "/v1/pinterest/accounts/{account_id}/analytics",
                path_params={"account_id": account_id},
                params=params,
            )
        return response.json()

    # ------------------------------------------------ dashboard

    async def get_dashboard_summary(
        self,
        *,
        start: str | None = None,
        end: str | None = None,
        tz: str = "UTC",
        account_id: str | None = None,
    ) -> dict[str, Any]:
        account_id = _optional_path_id(account_id, "account_id")
        # Offset-less timestamps are sent as-is: the API reads them in ``tz``.
        params = _clean(
            {
                "start": _parse_iso_datetime(start, "start").isoformat() if start else None,
                "end": _parse_iso_datetime(end, "end").isoformat() if end else None,
                "tz": tz,
                "account_id": account_id,
            }
        )
        async with self.client() as client:
            response = await client.request("GET", "/v1/dashboard/summary", params=params)
        return response.json()

    # ------------------------------------------------ activity / webhooks / billing

    async def list_activity_logs(
        self,
        *,
        limit: int = 20,
        cursor: str | None = None,
        category: str | None = None,
        action: str | None = None,
        status: str | None = None,
        resource_type: str | None = None,
        since: str | None = None,
    ) -> dict[str, Any]:
        params = _clean(
            {
                "limit": limit,
                "cursor": cursor,
                "category": category,
                "action": action,
                "status": status,
                "resource_type": resource_type,
                "since": _parse_iso_datetime(since, "since").isoformat() if since else None,
            }
        )
        async with self.client() as client:
            response = await client.request("GET", "/v1/activity-logs", params=params)
        return response.json()

    async def list_webhooks(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        async with self.client(workspace_id=workspace_id) as client:
            webhooks = await client.webhooks.list()
        return [_dump(webhook) for webhook in webhooks]

    async def create_webhook(
        self,
        *,
        url: str,
        secret: str,
        events: list[str] | None = None,
        is_enabled: bool = True,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        payload = _clean({"url": url, "secret": secret, "events": events, "is_enabled": is_enabled})
        async with self.client(workspace_id=workspace_id) as client:
            webhook = await client.webhooks.create(payload)
        return _dump(webhook)

    async def update_webhook(
        self,
        webhook_id: str,
        *,
        url: str | None = None,
        secret: str | None = None,
        events: list[str] | None = None,
        is_enabled: bool | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        webhook_id = _path_id(webhook_id, "webhook_id")
        payload = _clean({"url": url, "secret": secret, "events": events, "is_enabled": is_enabled})
        if not payload:
            raise ValueError(
                "update_webhook needs at least one of url, secret, events or is_enabled."
            )
        async with self.client(workspace_id=workspace_id) as client:
            webhook = await client.webhooks.update(webhook_id, payload)
        return _dump(webhook)

    async def delete_webhook(
        self, webhook_id: str, *, workspace_id: str | None = None
    ) -> dict[str, Any]:
        webhook_id = _path_id(webhook_id, "webhook_id")
        async with self.client(workspace_id=workspace_id) as client:
            await client.webhooks.delete(webhook_id)
        return {"deleted": True, "webhook_id": webhook_id}

    async def get_billing_status(self) -> dict[str, Any]:
        # Raw rather than client.billing.status(): the SDK model drops fields it does not
        # know, such as by_workspace, the per-workspace share of the organization's figures.
        async with self.client() as client:
            response = await client.request("GET", "/v1/billing/status")
        return response.json()

    async def get_rate_meter(self, account_id: str) -> dict[str, Any]:
        account_id = _path_id(account_id, "account_id")
        async with self.client() as client:
            rate_meter = await client.rate_meter.get(account_id)
        return _dump(rate_meter)

    # ------------------------------------------------------------------ schedules

    def _schedule_payload(
        self,
        *,
        account_id: str,
        board_id: str,
        title: str,
        run_at: str,
        image_url: str | None,
        asset_id: str | None,
        description: str | None,
        alt_text: str | None,
        link_url: str | None,
        cover_image_url: str | None,
        cover_image_asset_id: str | None,
        ai_disclosures: list[str] | None = None,
        template_id: str | None = None,
        template_version: int | None = None,
        template_inputs: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        account_id = _path_id(account_id, "account_id")
        board_id = _path_id(board_id, "board_id")
        asset_id = _optional_path_id(asset_id, "asset_id")
        cover_image_asset_id = _optional_path_id(cover_image_asset_id, "cover_image_asset_id")
        template_id = _optional_path_id(template_id, "template_id")
        return _clean(
            {
                "account_id": account_id,
                "board_id": board_id,
                "title": title,
                "run_at": _parse_iso_datetime(run_at, "run_at").isoformat(),
                "image_url": image_url,
                "asset_id": asset_id,
                "description": description,
                "alt_text": alt_text,
                "ai_disclosures": ai_disclosures,
                "link_url": link_url,
                "cover_image_url": cover_image_url,
                "cover_image_asset_id": cover_image_asset_id,
                "template_id": template_id,
                "template_version": template_version,
                "template_inputs": dict(template_inputs) if template_inputs is not None else None,
            }
        )

    async def validate_schedule(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        async with self.client(timeout=self._draw_timeout(payload)) as client:
            response = await client.request("POST", "/v1/schedules/validate", json=dict(payload))
        return response.json()

    async def create_schedule(
        self,
        *,
        account_id: str,
        board_id: str,
        title: str,
        run_at: str,
        image_url: str | None = None,
        asset_id: str | None = None,
        description: str | None = None,
        alt_text: str | None = None,
        link_url: str | None = None,
        cover_image_url: str | None = None,
        cover_image_asset_id: str | None = None,
        dry_run: bool = False,
        ai_disclosures: list[str] | None = None,
        template_id: str | None = None,
        template_version: int | None = None,
        template_inputs: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = self._schedule_payload(
            account_id=account_id,
            board_id=board_id,
            title=title,
            run_at=run_at,
            image_url=image_url,
            asset_id=asset_id,
            description=description,
            alt_text=alt_text,
            link_url=link_url,
            cover_image_url=cover_image_url,
            cover_image_asset_id=cover_image_asset_id,
            ai_disclosures=ai_disclosures,
            template_id=template_id,
            template_version=template_version,
            template_inputs=template_inputs,
        )
        if dry_run:
            return await self.validate_schedule(payload)
        # Raw JSON rather than the SDK model, which drops template_id and template_version.
        async with self.client(timeout=self._draw_timeout(payload)) as client:
            response = await client.request("POST", "/v1/schedules", json=payload)
        return response.json()

    async def list_schedules(
        self,
        *,
        limit: int = 20,
        offset: int = 0,
        status: str | None = None,
        account_id: str | None = None,
        board_id: str | None = None,
        since: str | None = None,
        until: str | None = None,
        q: str | None = None,
        sort: str | None = None,
    ) -> dict[str, Any]:
        account_id = _optional_path_id(account_id, "account_id")
        board_id = _optional_path_id(board_id, "board_id")
        params = _clean(
            {
                "limit": limit,
                "offset": offset,
                "status": status,
                "account_id": account_id,
                "board_id": board_id,
                "since": _parse_iso_datetime(since, "since").isoformat() if since else None,
                "until": _parse_iso_datetime(until, "until").isoformat() if until else None,
                "q": q,
                "sort": sort,
            }
        )
        async with self.client() as client:
            response = await client.request("GET", "/v1/schedules", params=params)
        return _page(response, limit=limit, offset=offset)

    async def get_schedule(self, schedule_id: str) -> dict[str, Any]:
        schedule_id = _path_id(schedule_id, "schedule_id")
        async with self.client() as client:
            schedule = await client.schedules.get(schedule_id)
        return _dump(schedule)

    async def cancel_schedule(self, schedule_id: str) -> dict[str, Any]:
        schedule_id = _path_id(schedule_id, "schedule_id")
        async with self.client() as client:
            schedule = await client.schedules.cancel(schedule_id)
        return _dump(schedule)

    async def update_schedule(
        self,
        schedule_id: str,
        *,
        run_at: str | None = None,
        board_id: str | None = None,
        title: str | None = None,
        description: str | None = None,
        alt_text: str | None = None,
        link_url: str | None = None,
        image_url: str | None = None,
        asset_id: str | None = None,
        cover_image_url: str | None = None,
        cover_image_asset_id: str | None = None,
        ai_disclosures: list[str] | None = None,
    ) -> dict[str, Any]:
        schedule_id = _path_id(schedule_id, "schedule_id")
        board_id = _optional_path_id(board_id, "board_id")
        asset_id = _optional_path_id(asset_id, "asset_id")
        cover_image_asset_id = _optional_path_id(cover_image_asset_id, "cover_image_asset_id")
        payload = _clean(
            {
                "run_at": _parse_iso_datetime(run_at, "run_at").isoformat() if run_at else None,
                "board_id": board_id,
                "title": title,
                "description": description,
                "alt_text": alt_text,
                "ai_disclosures": ai_disclosures,
                "link_url": link_url,
                "image_url": image_url,
                "asset_id": asset_id,
                "cover_image_url": cover_image_url,
                "cover_image_asset_id": cover_image_asset_id,
            }
        )
        if not payload:
            raise ValueError("Provide at least one field to update")
        if image_url and asset_id:
            raise ValueError("Provide either image_url or asset_id, not both")
        async with self.client() as client:
            response = await client.request(
                "PATCH",
                "/v1/schedules/{schedule_id}",
                path_params={"schedule_id": schedule_id},
                json=payload,
            )
        return response.json()

    async def retry_schedule(self, schedule_id: str) -> dict[str, Any]:
        schedule_id = _path_id(schedule_id, "schedule_id")
        async with self.client() as client:
            schedule = await client.schedules.retry(schedule_id)
        return _dump(schedule)

    async def delete_schedule(self, schedule_id: str) -> dict[str, Any]:
        schedule_id = _path_id(schedule_id, "schedule_id")
        async with self.client() as client:
            await client.schedules.delete(schedule_id)
        return {"deleted": True, "schedule_id": schedule_id}

    # ------------------------------------------------------------------ boards

    async def create_board(
        self,
        *,
        account_id: str,
        name: str,
        description: str | None = None,
        privacy: str | None = None,
    ) -> dict[str, Any]:
        account_id = _path_id(account_id, "account_id")
        payload = _clean(
            {"account_id": account_id, "name": name, "description": description, "privacy": privacy}
        )
        async with self.client() as client:
            board = await client.pinterest.create_board(payload)
        return _dump(board)

    async def update_board(
        self,
        board_id: str,
        *,
        account_id: str,
        name: str | None = None,
        description: str | None = None,
        privacy: str | None = None,
    ) -> dict[str, Any]:
        board_id = _path_id(board_id, "board_id")
        account_id = _path_id(account_id, "account_id")
        payload = _clean(
            {
                "account_id": account_id,
                "name": name,
                "description": description,
                "privacy": privacy,
            }
        )
        if len(payload) == 1:
            raise ValueError("Provide at least one of name, description or privacy")
        async with self.client() as client:
            response = await client.request(
                "PATCH",
                "/v1/pinterest/boards/{board_id}",
                path_params={"board_id": board_id},
                json=payload,
            )
        return response.json()

    async def delete_board(self, board_id: str, *, account_id: str) -> dict[str, Any]:
        board_id = _path_id(board_id, "board_id")
        account_id = _path_id(account_id, "account_id")
        async with self.client() as client:
            await client.pinterest.delete_board(board_id, account_id=account_id)
        return {"deleted": True, "board_id": board_id}

    # ------------------------------------------------------------------ errors

    @staticmethod
    def format_error(exc: Exception) -> str:
        """Render an exception as the text an MCP client shows the user.

        API errors carry the documented envelope: a stable ``code`` the agent can
        branch on and a ``remediation`` sentence it can act on. 401/403 go through
        the same path so ``insufficient_scope`` / ``account_not_permitted`` keep
        their code instead of collapsing into "authentication failed".
        """
        if isinstance(exc, APIError):
            envelope = _error_envelope(exc.details)
            code = envelope.get("code") or exc.code
            message = envelope.get("message") or exc.message
            remediation = envelope.get("remediation")
            if isinstance(exc, AuthenticationError) and exc.status_code == 401 and not code:
                return f"PinBridge authentication failed: {message}"
            text = f"PinBridge API error ({exc.status_code})"
            if code:
                text += f" [{code}]"
            text += f": {message}"
            field_errors = envelope.get("errors")
            if isinstance(field_errors, list) and field_errors:
                rendered = []
                for entry in field_errors[:3]:
                    if not isinstance(entry, Mapping):
                        continue
                    loc = ".".join(str(part) for part in (entry.get("loc") or ()) if part != "body")
                    rendered.append(f"{loc or 'request'}: {entry.get('msg', '')}".strip())
                if rendered:
                    text += " (" + "; ".join(rendered) + ")"
            retry_after = envelope.get("retry_after_seconds")
            if retry_after is not None:
                text += f" Retry after {retry_after}s."
            if code == WORKSPACE_REQUIRED:
                # The API's fix speaks of headers; the assistant has a tool argument.
                remediation = WORKSPACE_REQUIRED_FIX
            if remediation:
                text += f" Fix: {remediation}"
            # Upgrade and connect links are for the person: make sure the text the
            # assistant reads carries them even if the remediation does not.
            for key, label in (("upgrade_url", "Upgrade"), ("connect_url", "Connect")):
                url = envelope.get(key)
                if isinstance(url, str) and url.startswith("http") and url not in text:
                    text += f" {label}: {url}"
            return text
        if isinstance(exc, PinbridgeError):
            return str(exc)
        return str(exc)
