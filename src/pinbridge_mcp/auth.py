"""HTTP auth helpers for bearer API-key passthrough."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections import OrderedDict
from contextvars import ContextVar, Token
from dataclasses import dataclass
from time import monotonic
from typing import Any

from pinbridge_sdk import AsyncPinbridgeClient
from pinbridge_sdk.errors import AuthenticationError
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from . import __version__
from .config import Settings

logger = logging.getLogger(__name__)

# Successful verifications only. Keys are sha256 digests, never the raw secret,
# and the map drops expired entries and the oldest entry past this size.
_AUTH_CACHE_MAX = 1024

_current_api_key: ContextVar[str | None] = ContextVar("pinbridge_mcp_api_key", default=None)


def extract_bearer_token(authorization: str | None) -> str | None:
    """Extract a bearer token from an Authorization header value."""
    if not isinstance(authorization, str):
        return None

    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None

    cleaned = token.strip()
    return cleaned or None


def get_current_api_key() -> str | None:
    """Return the API key bound to the current HTTP request context."""
    return _current_api_key.get()


def bind_current_api_key(api_key: str) -> Token[str | None]:
    """Bind an API key to the current async context."""
    return _current_api_key.set(api_key)


def reset_current_api_key(token: Token[str | None]) -> None:
    """Reset the current async-context API key binding."""
    _current_api_key.reset(token)


async def _aclose_client(client: Any) -> None:
    close = getattr(client, "aclose", None)
    if close is not None:
        await close()


PLAN_RANK: dict[str, int] = {
    "playground": 0,
    "free": 0,
    "explorer": 1,
    "starter": 2,
    "growth": 3,
    "pro": 4,
    "enterprise": 5,
}

PLAN_DISPLAY: dict[str, str] = {
    "free": "Playground",
    "playground": "Playground",
    "explorer": "Explorer",
    "starter": "Starter",
    "growth": "Growth",
    "pro": "Pro",
    "enterprise": "Enterprise",
}


@dataclass(slots=True)
class _CacheEntry:
    expires_at: float
    plan: str = "free"


def _cache_id(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def _settle_exception(
    flight: asyncio.Future[tuple[bool, str | None, str]], error: BaseException
) -> None:
    if not flight.done():
        flight.set_exception(error)
    if flight.done() and not flight.cancelled():
        flight.exception()


class PinBridgeAPIKeyVerifier:
    """Validate incoming bearer tokens against the PinBridge API."""

    def __init__(
        self,
        settings: Settings,
        *,
        client_factory: type[AsyncPinbridgeClient] | Any = AsyncPinbridgeClient,
    ) -> None:
        self._settings = settings
        self._client_factory = client_factory
        self._cache: OrderedDict[str, _CacheEntry] = OrderedDict()
        # Guards the cache and the in-flight map only. Upstream I/O stays outside it,
        # and each key hash has its own flight so one slow login does not queue the rest.
        self._coord = asyncio.Lock()
        self._inflight: dict[str, asyncio.Future[tuple[bool, str | None, str]]] = {}

    async def verify(self, api_key: str) -> tuple[bool, str | None, str]:
        """Return (is_valid, rejection_reason, plan).

        Returns (True, None, plan_slug) on success.
        Returns (False, reason, "") on auth failure or insufficient plan.
        Network and billing failures propagate so HTTP mode can answer 503.
        """
        if not isinstance(api_key, str) or not api_key.strip():
            return False, "Invalid PinBridge API key", ""

        cache_id = _cache_id(api_key)
        async with self._coord:
            cached = self._fresh(cache_id)
            if cached is not None:
                return self._decide(cached.plan)
            flight = self._inflight.get(cache_id)
            if flight is None:
                flight = asyncio.get_running_loop().create_future()
                self._inflight[cache_id] = flight
                leader = True
            else:
                leader = False

        if not leader:
            return await flight

        outcome: tuple[bool, str | None, str] | None = None
        error: BaseException | None = None
        try:
            plan = await self._fetch_plan(api_key)
        except AuthenticationError:
            outcome = (False, "Invalid PinBridge API key", "")
        except Exception as exc:
            error = exc
        else:
            try:
                async with self._coord:
                    self._remember(cache_id, plan)
                outcome = self._decide(plan)
            except Exception as exc:
                error = exc
        finally:
            async with self._coord:
                if self._inflight.get(cache_id) is flight:
                    self._inflight.pop(cache_id, None)
            if error is not None:
                _settle_exception(flight, error)
            elif outcome is not None and not flight.done():
                flight.set_result(outcome)
            elif not flight.done():
                _settle_exception(
                    flight, RuntimeError("PinBridge auth verification did not finish")
                )

        if error is not None:
            raise error
        assert outcome is not None
        return outcome

    async def _fetch_plan(self, api_key: str) -> str:
        client = self._client_factory(
            base_url=self._settings.pinbridge_base_url,
            api_key=api_key,
            user_agent=f"pinbridge-mcp/{__version__} verifier",
        )
        try:
            await client.pinterest.list_accounts()
            billing = await client.billing.status()
        finally:
            await _aclose_client(client)
        raw_plan = getattr(billing, "plan", None)
        if raw_plan is None:
            return ""
        plan = raw_plan.value if hasattr(raw_plan, "value") else str(raw_plan)
        return plan.strip().lower()

    def _fresh(self, cache_id: str) -> _CacheEntry | None:
        entry = self._cache.get(cache_id)
        if entry is None:
            return None
        if entry.expires_at <= monotonic():
            self._cache.pop(cache_id, None)
            return None
        self._cache.move_to_end(cache_id)
        return entry

    def _remember(self, cache_id: str, plan: str) -> None:
        now = monotonic()
        expired = [key for key, entry in self._cache.items() if entry.expires_at <= now]
        for key in expired:
            del self._cache[key]
        self._cache[cache_id] = _CacheEntry(
            expires_at=now + self._settings.auth_cache_ttl_seconds,
            plan=plan,
        )
        self._cache.move_to_end(cache_id)
        while len(self._cache) > _AUTH_CACHE_MAX:
            self._cache.popitem(last=False)

    def _decide(self, plan: str) -> tuple[bool, str | None, str]:
        normalized = plan.strip().lower()
        if normalized not in PLAN_RANK:
            shown = plan.strip() or "unknown"
            return (
                False,
                (
                    f"Your workspace is on an unrecognized plan ({shown}). "
                    "This MCP server cannot authorize it."
                ),
                "",
            )
        min_plan = self._settings.min_plan
        if PLAN_RANK[normalized] < PLAN_RANK[min_plan]:
            plan_display = PLAN_DISPLAY.get(normalized, normalized.capitalize())
            min_plan_display = PLAN_DISPLAY.get(min_plan, min_plan.capitalize())
            return (
                False,
                (
                    f"Your workspace is on the {plan_display} plan. "
                    f"This MCP server requires {min_plan_display} or higher."
                ),
                "",
            )
        return True, None, normalized


class APIKeyPassthroughMiddleware:
    """Require a bearer token, enforce plan gate and weekly quota, expose key to handlers."""

    def __init__(
        self,
        app: Any,
        *,
        settings: Settings,
        verifier: PinBridgeAPIKeyVerifier,
    ) -> None:
        self.app = app
        self.settings = settings
        self.verifier = verifier

    def _challenge_header(self) -> str:
        """WWW-Authenticate value pointing clients at protected-resource metadata.

        This is what makes an MCP client (e.g. Claude) discover the OAuth flow
        (RFC 9728) rather than silently prompt for a pasted API key.
        """
        base = self.settings.normalized_public_base_url
        return (
            'Bearer realm="pinbridge-mcp", '
            f'resource_metadata="{base}/.well-known/oauth-protected-resource"'
        )

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "GET").upper()
        if (
            path == "/healthz"
            or path == "/.well-known/oauth-protected-resource"
            or path == "/.well-known/google-connected-apps"
            or method == "OPTIONS"
        ):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        # HTTP mode never falls back to PINBRIDGE_MCP_PINBRIDGE_API_KEY, including
        # when docker-compose passes that unset fallback as "". The env value is
        # the stdio process key; using it here would authorize anonymous callers.
        api_key = extract_bearer_token(headers.get("authorization"))
        if api_key is None:
            response = JSONResponse(
                {"error": "Missing Authorization: Bearer <PinBridge API key>"},
                status_code=401,
                headers={"www-authenticate": self._challenge_header()},
            )
            await response(scope, receive, send)
            return

        if self.settings.verify_incoming_api_keys:
            try:
                is_valid, reason, _plan = await self.verifier.verify(api_key)
            except Exception as exc:
                logger.warning("pinbridge_auth_upstream_unavailable error=%s", type(exc).__name__)
                response = JSONResponse(
                    {"error": "PinBridge is temporarily unavailable. Retry this request."},
                    status_code=503,
                )
                await response(scope, receive, send)
                return
            if not is_valid:
                plan_gate = reason is not None and "plan" in reason.lower()
                response = JSONResponse(
                    {"error": reason or "Invalid PinBridge API key"},
                    status_code=403 if plan_gate else 401,
                    headers=({} if plan_gate else {"www-authenticate": self._challenge_header()}),
                )
                await response(scope, receive, send)
                return

        # The weekly quota is checked and counted per tool call (see server.py),
        # so the handshake and tool listing always go through.
        token = bind_current_api_key(api_key)
        try:
            await self.app(scope, receive, send)
        finally:
            reset_current_api_key(token)
