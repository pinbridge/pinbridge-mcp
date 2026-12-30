from __future__ import annotations

import asyncio

import httpx
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from pinbridge_mcp.auth import (
    PLAN_DISPLAY,
    PLAN_RANK,
    APIKeyPassthroughMiddleware,
    PinBridgeAPIKeyVerifier,
    extract_bearer_token,
    get_current_api_key,
)
from pinbridge_mcp.config import Settings


class _FakePinterest:
    def __init__(self, *, should_fail: bool, calls: list[str]) -> None:
        self._should_fail = should_fail
        self._calls = calls

    async def list_accounts(self) -> list[dict]:
        self._calls.append("list_accounts")
        if self._should_fail:
            from pinbridge_sdk.errors import AuthenticationError

            raise AuthenticationError(status_code=401, message="bad key")
        return []


class _FakeBillingStatus:
    plan: str = "free"


class _FakeBilling:
    async def status(self) -> _FakeBillingStatus:
        return _FakeBillingStatus()


class _FakeClient:
    def __init__(self, *args, should_fail: bool = False, calls: list[str] | None = None, **kwargs):
        self.pinterest = _FakePinterest(
            should_fail=should_fail,
            calls=calls if calls is not None else [],
        )
        self.billing = _FakeBilling()

    async def aclose(self) -> None:
        return None


def test_explorer_plan_is_recognized_between_free_and_starter() -> None:
    assert "explorer" in PLAN_RANK
    assert "explorer" in PLAN_DISPLAY
    assert PLAN_RANK["playground"] == PLAN_RANK["free"]
    assert PLAN_RANK["free"] < PLAN_RANK["explorer"] < PLAN_RANK["starter"]
    assert PLAN_RANK["starter"] < PLAN_RANK["growth"] < PLAN_RANK["pro"] < PLAN_RANK["enterprise"]
    assert PLAN_DISPLAY["explorer"] == "Explorer"


def test_explorer_subscriber_passes_plan_gate_below_starter() -> None:
    class _ExplorerBillingStatus:
        plan = "explorer"

    class _ExplorerBilling:
        async def status(self) -> _ExplorerBillingStatus:
            return _ExplorerBillingStatus()

    class ExplorerClient(_FakeClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.billing = _ExplorerBilling()

    async def run() -> None:
        allowed = PinBridgeAPIKeyVerifier(Settings(min_plan="free"), client_factory=ExplorerClient)
        is_valid, reason, plan = await allowed.verify("pb_explorer")
        assert is_valid is True
        assert reason is None
        assert plan == "explorer"

        same_tier = PinBridgeAPIKeyVerifier(
            Settings(min_plan="explorer"),
            client_factory=ExplorerClient,
        )
        is_valid, reason, plan = await same_tier.verify("pb_explorer_same")
        assert is_valid is True
        assert reason is None
        assert plan == "explorer"

        starter_gate = PinBridgeAPIKeyVerifier(
            Settings(min_plan="starter"),
            client_factory=ExplorerClient,
        )
        is_valid, reason, plan = await starter_gate.verify("pb_explorer_starter")
        assert is_valid is False
        assert plan == ""
        assert reason == (
            "Your workspace is on the Explorer plan. This MCP server requires Starter or higher."
        )

    asyncio.run(run())


def test_extract_bearer_token() -> None:
    assert extract_bearer_token("Bearer abc123") == "abc123"
    assert extract_bearer_token("bearer abc123") == "abc123"
    assert extract_bearer_token("Token abc123") is None
    assert extract_bearer_token(None) is None


async def _echo_api_key(_: object) -> JSONResponse:
    return JSONResponse({"api_key": get_current_api_key()})


def test_http_middleware_binds_authorization_header() -> None:
    app = Starlette(routes=[Route("/", endpoint=_echo_api_key)])
    settings = Settings(verify_incoming_api_keys=False)
    app.add_middleware(
        APIKeyPassthroughMiddleware,
        settings=settings,
        verifier=PinBridgeAPIKeyVerifier(settings),
    )

    async def run() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/", headers={"Authorization": "Bearer pb_test_123"})
        assert response.status_code == 200
        assert response.json() == {"api_key": "pb_test_123"}

    asyncio.run(run())


def test_verifier_caches_successful_validation() -> None:
    calls: list[str] = []

    class FakeClient(_FakeClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, calls=calls, **kwargs)

    settings = Settings(auth_cache_ttl_seconds=300)
    verifier = PinBridgeAPIKeyVerifier(settings, client_factory=FakeClient)

    async def run() -> None:
        is_valid, reason, plan = await verifier.verify("pb_test_123")
        assert is_valid is True
        assert reason is None
        assert plan == "free"
        is_valid2, reason2, plan2 = await verifier.verify("pb_test_123")
        assert is_valid2 is True
        assert reason2 is None
        assert plan2 == "free"

    asyncio.run(run())

    assert calls == ["list_accounts"]


def test_quota_client_passes_when_api_returns_not_exhausted() -> None:
    """QuotaClient.check_quota returns (True, None) when API says quota is available."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from pinbridge_mcp.quota import QuotaClient

    client = QuotaClient(base_url="https://api.pinbridge.io")

    async def run() -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "quota_exhausted": False,
            "requests_used": 5,
            "requests_limit": 100,
            "resets_at": "2026-04-06T00:00:00Z",
        }
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)
        mock_client.get = AsyncMock(return_value=mock_resp)

        with patch("pinbridge_mcp.quota.httpx.AsyncClient", return_value=mock_client):
            ok, reason = await client.check_quota("pb_test_key")

        assert ok is True
        assert reason is None

    asyncio.run(run())


def test_quota_client_blocks_when_api_returns_exhausted() -> None:
    """QuotaClient.check_quota returns (False, reason) when quota_exhausted=true."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from pinbridge_mcp.quota import QuotaClient

    client = QuotaClient(base_url="https://api.pinbridge.io")

    async def run() -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "quota_exhausted": True,
            "requests_used": 100,
            "requests_limit": 100,
            "resets_at": "2026-04-06T00:00:00Z",
        }
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)
        mock_client.get = AsyncMock(return_value=mock_resp)

        with patch("pinbridge_mcp.quota.httpx.AsyncClient", return_value=mock_client):
            ok, reason = await client.check_quota("pb_test_key")

        assert ok is False
        assert reason is not None
        assert "100/100" in reason

    asyncio.run(run())


def test_quota_client_fails_open_on_api_error() -> None:
    """QuotaClient.check_quota allows request through if API is unreachable."""
    from unittest.mock import AsyncMock, patch

    from pinbridge_mcp.quota import QuotaClient

    client = QuotaClient(base_url="https://api.pinbridge.io")

    async def run() -> None:
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)
        mock_client.get = AsyncMock(side_effect=Exception("connection refused"))

        with patch("pinbridge_mcp.quota.httpx.AsyncClient", return_value=mock_client):
            ok, reason = await client.check_quota("pb_test_key")

        assert ok is True  # fail open
        assert reason is None

    asyncio.run(run())


def test_quota_client_relays_the_api_upgrade_message() -> None:
    """Once used up, the block message is the API's upgrade prompt with its link."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from pinbridge_mcp.quota import QuotaClient

    client = QuotaClient(base_url="https://api.pinbridge.io")
    url = "https://app.pinbridge.io/pricing?upgrade=assistant_requests_weekly&highlight=starter"

    async def run() -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "quota_exhausted": True,
            "requests_used": 100,
            "requests_limit": 100,
            "resets_at": "2026-10-05T00:00:00Z",
            "upgrade": {
                "message": "This workspace has used all 100 assistant requests this week.",
                "remediation": f"Upgrade to Starter for 500 assistant requests a week: {url}.",
                "upgrade_url": url,
            },
        }
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)
        mock_client.get = AsyncMock(return_value=mock_resp)

        with patch("pinbridge_mcp.quota.httpx.AsyncClient", return_value=mock_client):
            ok, reason = await client.check_quota("pb_test_key")

        assert ok is False
        assert reason is not None
        assert reason.startswith("This workspace has used all 100 assistant requests")
        assert url in reason

    asyncio.run(run())


def _quota_status(status_code: int) -> tuple[bool, str | None]:
    from unittest.mock import AsyncMock, MagicMock, patch

    from pinbridge_mcp.quota import QuotaClient

    client = QuotaClient(base_url="https://api.pinbridge.io")
    mock_resp = MagicMock()
    mock_resp.status_code = status_code
    mock_resp.json.return_value = {}
    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)
    mock_client.get = AsyncMock(return_value=mock_resp)

    async def run() -> tuple[bool, str | None]:
        with patch("pinbridge_mcp.quota.httpx.AsyncClient", return_value=mock_client):
            return await client.check_quota("pb_test_key")

    return asyncio.run(run())


def test_quota_client_fails_closed_on_auth_and_rate_limit() -> None:
    for status in (401, 403, 429):
        ok, reason = _quota_status(status)
        assert ok is False
        assert reason is not None
        assert "quota" in reason


def test_quota_client_fails_open_on_server_error() -> None:
    for status in (500, 503):
        ok, reason = _quota_status(status)
        assert ok is True
        assert reason is None


def _middleware_app(settings: Settings, factory: type) -> Starlette:
    app = Starlette(routes=[Route("/", endpoint=_echo_api_key)])
    app.add_middleware(
        APIKeyPassthroughMiddleware,
        settings=settings,
        verifier=PinBridgeAPIKeyVerifier(settings, client_factory=factory),
    )
    return app


def _http_get(app: Starlette, headers: dict[str, str] | None = None) -> httpx.Response:
    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.get("/", headers=headers)

    return asyncio.run(run())


def test_http_auth_does_not_fall_back_to_the_process_key() -> None:
    built: list[str] = []

    class Factory(_FakeClient):
        def __init__(self, *args, **kwargs):
            built.append(kwargs.get("api_key", ""))
            super().__init__(*args, **kwargs)

    settings = Settings(pinbridge_api_key="pb_server", verify_incoming_api_keys=True)
    app = _middleware_app(settings, Factory)
    missing = _http_get(app)
    basic = _http_get(app, {"Authorization": "Basic c2VjcmV0"})
    blank = _http_get(app, {"Authorization": "Bearer   "})
    assert missing.status_code == 401
    assert basic.status_code == 401
    assert blank.status_code == 401
    assert built == []

    # Verification off still requires the caller's bearer. The process key stays unused.
    open_settings = Settings(pinbridge_api_key="pb_server", verify_incoming_api_keys=False)
    assert _http_get(_middleware_app(open_settings, Factory)).status_code == 401
    assert built == []


def test_verifier_rejects_an_empty_key_without_calling_upstream() -> None:
    def factory(**kwargs: object) -> None:
        raise AssertionError(kwargs)

    verifier = PinBridgeAPIKeyVerifier(Settings(), client_factory=factory)

    async def run() -> None:
        for key in ("", "   "):
            is_valid, reason, plan = await verifier.verify(key)
            assert is_valid is False
            assert reason == "Invalid PinBridge API key"
            assert plan == ""

    asyncio.run(run())


def test_verifier_user_agent_uses_the_package_version() -> None:
    from pinbridge_mcp import __version__

    seen: list[str] = []

    class Factory(_FakeClient):
        def __init__(self, *args, **kwargs):
            seen.append(kwargs["user_agent"])
            super().__init__(*args, **kwargs)

    verifier = PinBridgeAPIKeyVerifier(Settings(), client_factory=Factory)
    asyncio.run(verifier.verify("pb_test_123"))
    assert seen == [f"pinbridge-mcp/{__version__} verifier"]


def test_verifier_hashes_keys_and_evicts_expired_and_overflow(monkeypatch) -> None:
    import hashlib

    from pinbridge_mcp import auth as auth_module

    calls: list[str] = []

    class Factory(_FakeClient):
        def __init__(self, *args, **kwargs):
            calls.append(kwargs["api_key"])
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(auth_module, "_AUTH_CACHE_MAX", 2)
    settings = Settings(auth_cache_ttl_seconds=300)
    verifier = PinBridgeAPIKeyVerifier(settings, client_factory=Factory)

    async def run() -> None:
        assert (await verifier.verify("pb_one"))[0] is True
        assert (await verifier.verify("pb_two"))[0] is True
        assert (await verifier.verify("pb_three"))[0] is True
        assert "pb_one" not in verifier._cache
        assert hashlib.sha256(b"pb_three").hexdigest() in verifier._cache
        assert hashlib.sha256(b"pb_one").hexdigest() not in verifier._cache
        assert len(verifier._cache) == 2
        # The evicted key is verified again. A live key is not.
        assert (await verifier.verify("pb_one"))[0] is True
        assert (await verifier.verify("pb_three"))[0] is True
        entry = verifier._cache[hashlib.sha256(b"pb_three").hexdigest()]
        entry.expires_at = 0
        assert (await verifier.verify("pb_three"))[0] is True

    asyncio.run(run())
    assert calls == ["pb_one", "pb_two", "pb_three", "pb_one", "pb_three"]


def test_verifier_single_flight_is_per_key() -> None:
    state = {"inflight": 0, "peak": 0, "calls": {}}

    class Pinterest:
        def __init__(self, api_key: str) -> None:
            self._api_key = api_key

        async def list_accounts(self) -> list[dict]:
            state["inflight"] += 1
            state["peak"] = max(state["peak"], state["inflight"])
            state["calls"][self._api_key] = state["calls"].get(self._api_key, 0) + 1
            await asyncio.sleep(0.05)
            state["inflight"] -= 1
            return []

    class Factory:
        def __init__(self, *args, api_key: str, **kwargs) -> None:
            self.pinterest = Pinterest(api_key)
            self.billing = _FakeBilling()

        async def aclose(self) -> None:
            return None

    verifier = PinBridgeAPIKeyVerifier(Settings(), client_factory=Factory)

    async def different_keys() -> None:
        await asyncio.gather(verifier.verify("pb_a"), verifier.verify("pb_b"))

    asyncio.run(different_keys())
    assert state["peak"] == 2
    assert state["calls"] == {"pb_a": 1, "pb_b": 1}

    state["peak"] = 0
    state["inflight"] = 0
    same = PinBridgeAPIKeyVerifier(Settings(), client_factory=Factory)

    async def same_key() -> None:
        first, second = await asyncio.gather(same.verify("pb_same"), same.verify("pb_same"))
        assert first[0] is True
        assert second == first

    asyncio.run(same_key())
    assert state["calls"]["pb_same"] == 1
    assert state["peak"] == 1


def test_upstream_and_billing_failures_are_http_503() -> None:
    class BrokenAccounts(_FakeClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)

            async def list_accounts() -> list[dict]:
                raise RuntimeError("network down")

            self.pinterest.list_accounts = list_accounts

    settings = Settings(pinbridge_api_key="pb_server")
    response = _http_get(
        _middleware_app(settings, BrokenAccounts),
        {"Authorization": "Bearer pb_caller"},
    )
    assert response.status_code == 503
    assert response.json()["error"].startswith("PinBridge is temporarily unavailable")

    class BrokenBilling(_FakeClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)

            async def status() -> _FakeBillingStatus:
                raise RuntimeError("billing down")

            self.billing.status = status

    verifier = PinBridgeAPIKeyVerifier(settings, client_factory=BrokenBilling)

    async def run() -> None:
        with pytest.raises(RuntimeError, match="billing down"):
            await verifier.verify("pb_caller")

    import pytest

    asyncio.run(run())
    assert verifier._cache == {}
    billing = _http_get(
        _middleware_app(settings, BrokenBilling),
        {"Authorization": "Bearer pb_caller"},
    )
    assert billing.status_code == 503


def test_unknown_plan_is_rejected_and_min_plan_typos_fail_at_startup() -> None:
    import pytest
    from pydantic import ValidationError

    from pinbridge_mcp.auth import PLAN_RANK
    from pinbridge_mcp.config import KNOWN_PLANS

    assert set(PLAN_RANK) == set(KNOWN_PLANS)
    with pytest.raises(ValidationError, match="min_plan"):
        Settings(min_plan="proo")
    assert Settings(min_plan=" Pro ").min_plan == "pro"

    class ScaleBilling(_FakeBilling):
        async def status(self) -> _FakeBillingStatus:
            found = _FakeBillingStatus()
            found.plan = "Scale"
            return found

    class Factory(_FakeClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.billing = ScaleBilling()

    settings = Settings(min_plan="free")
    verifier = PinBridgeAPIKeyVerifier(settings, client_factory=Factory)

    async def run() -> None:
        is_valid, reason, plan = await verifier.verify("pb_scale")
        assert is_valid is False
        assert reason is not None
        assert "plan" in reason.lower()
        assert "scale" in reason.lower()
        assert plan == ""

    asyncio.run(run())
    response = _http_get(
        _middleware_app(settings, Factory),
        {"Authorization": "Bearer pb_scale"},
    )
    assert response.status_code == 403
    assert "plan" in response.json()["error"].lower()
