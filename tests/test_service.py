from __future__ import annotations

import asyncio
import base64

import pytest
from pinbridge_sdk.errors import APIError, AuthenticationError, NotFoundError

from pinbridge_mcp import service as service_module
from pinbridge_mcp.auth import bind_current_api_key, reset_current_api_key
from pinbridge_mcp.config import Settings
from pinbridge_mcp.links import active_workspace_id, with_workspace
from pinbridge_mcp.quota import QuotaClient
from pinbridge_mcp.service import PIN_SUMMARY_FIELDS, PinBridgeService


class _FakeModel:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def model_dump(self, *, mode: str = "python") -> dict:
        return dict(self._payload)


class _FakeResponse:
    def __init__(self, payload, status_code: int = 200, headers: dict | None = None) -> None:
        self._payload = payload
        self.status_code = status_code
        self.content = b"" if status_code == 204 else b"{}"
        self.headers = headers or {}

    def json(self):
        return self._payload if not isinstance(self._payload, dict) else dict(self._payload)


class _FakePinterest:
    async def list_accounts(self) -> list[_FakeModel]:
        return [_FakeModel({"id": "acct_1", "username": "demo"})]

    async def list_boards(self, account_id: str) -> list[_FakeModel]:
        return [_FakeModel({"id": "board_1", "account_id": account_id, "name": "Ideas"})]

    async def list_related_terms(
        self,
        *,
        account_id: str,
        terms: list[str],
        exact_match: bool,
    ) -> _FakeModel:
        return _FakeModel(
            {
                "id": account_id,
                "related_term_count": len(terms),
                "related_terms_list": [
                    {"term": term, "related_terms": [f"{term} idea"]} for term in terms
                ],
                "exact_match": exact_match,
            }
        )


class _FakePins:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.retries: list[tuple[str, dict | None]] = []

    async def get(self, pin_id: str) -> _FakeModel:
        return _FakeModel({"id": pin_id, "title": "Demo pin"})

    async def retry(self, pin_id: str, data: dict | None = None) -> _FakeModel:
        self.retries.append((pin_id, data))
        return _FakeModel({"id": pin_id, "status": "queued"})

    async def create(self, payload: dict) -> _FakeModel:
        self.created.append(payload)
        return _FakeModel({"id": "pin_new", "status": "queued", **payload})


class _FakeAssets:
    def __init__(self) -> None:
        self.uploads: list[tuple[str, bytes, str | None, str | None]] = []
        self.deleted: list[tuple[str, bool]] = []

    async def upload_image(self, data: bytes, *, filename: str, content_type: str | None):
        self.uploads.append(("image", data, filename, content_type))
        return _FakeModel({"id": "asset_1", "asset_type": "image", "public_url": "https://cdn/x"})

    async def upload_video(self, data: bytes, *, filename: str, content_type: str | None):
        self.uploads.append(("video", data, filename, content_type))
        return _FakeModel({"id": "asset_2", "asset_type": "video"})

    async def delete(self, asset_id: str, *, confirm: bool = False):
        self.deleted.append((asset_id, confirm))
        in_use = asset_id == "asset_in_use"
        if in_use and not confirm:
            return _FakeModel(
                {
                    "deleted": False,
                    "requires_confirmation": True,
                    "referenced_pin_count": 2,
                    "freed_bytes": 0,
                }
            )
        return _FakeModel(
            {
                "deleted": True,
                "requires_confirmation": False,
                "referenced_pin_count": 2 if in_use else 0,
                "freed_bytes": 1024,
            }
        )


class _FakeWebhooks:
    def __init__(self) -> None:
        self.deleted: list[str] = []
        self.updated: list[tuple[str, dict]] = []

    async def list(self) -> list[_FakeModel]:
        return [_FakeModel({"id": "webhook_1", "url": "https://example.com/webhook"})]

    async def create(self, payload: dict) -> _FakeModel:
        return _FakeModel({"id": "webhook_new", **payload})

    async def update(self, webhook_id: str, payload: dict) -> _FakeModel:
        self.updated.append((webhook_id, payload))
        return _FakeModel({"id": webhook_id, **payload})

    async def delete(self, webhook_id: str) -> None:
        self.deleted.append(webhook_id)


class _FakeBilling:
    async def status(self) -> _FakeModel:
        return _FakeModel({"plan": "free", "quota_calls_monthly": 1000, "calls_used": 10})


class _FakeRateMeter:
    async def get(self, account_id: str) -> _FakeModel:
        return _FakeModel({"account_id": account_id, "tokens_available": 10})


class _FakeSchedules:
    def __init__(self) -> None:
        self.retried: list[str] = []
        self.deleted: list[str] = []

    async def create(self, payload: dict) -> _FakeModel:
        return _FakeModel({"id": "sched_new", "status": "scheduled", **payload})

    async def get(self, schedule_id: str) -> _FakeModel:
        return _FakeModel({"id": schedule_id})

    async def cancel(self, schedule_id: str) -> _FakeModel:
        return _FakeModel({"id": schedule_id, "status": "canceled"})

    async def retry(self, schedule_id: str) -> _FakeModel:
        self.retried.append(schedule_id)
        return _FakeModel({"id": schedule_id, "status": "scheduled"})

    async def delete(self, schedule_id: str) -> None:
        self.deleted.append(schedule_id)


WORKSPACE_A = "0b7e6c1a-5f0e-4a43-9d2c-6b1f4e8d2a11"
WORKSPACE_B = "6d2f9a40-1c3e-4b7a-8e55-2a9c0f7b3d22"


class _FakeClient:
    """Records every raw request so tests can assert paths, params and bodies."""

    instances: list[_FakeClient] = []
    # What GET /v1/workspaces answers: a payload, an exception to raise, or None for 404.
    workspaces: dict | Exception | None = None

    def __init__(self, *args, **kwargs) -> None:
        self.kwargs = kwargs
        self.pinterest = _FakePinterest()
        self.pins = _FakePins()
        self.assets = _FakeAssets()
        self.webhooks = _FakeWebhooks()
        self.billing = _FakeBilling()
        self.rate_meter = _FakeRateMeter()
        self.schedules = _FakeSchedules()
        self.requests: list[dict] = []
        _FakeClient.instances.append(self)

    async def aclose(self) -> None:
        return None

    async def request(self, method: str, path: str, **kwargs) -> _FakeResponse:
        self.requests.append({"method": method, "path": path, **kwargs})
        if path == "/v1/workspaces":
            # Unset: an API without the workspace list (404), like most organizations today.
            answer = _FakeClient.workspaces
            if answer is None:
                raise NotFoundError(status_code=404, message="Not Found")
            if isinstance(answer, Exception):
                raise answer
            return _FakeResponse(answer)
        if path == "/v1/billing/status":
            return _FakeResponse(
                {
                    "plan": "growth",
                    "calls_used": 190,
                    "quota_calls_monthly": 5000,
                    "by_workspace": [
                        {"workspace_id": WORKSPACE_A, "name": "Shop", "pins_used": 150},
                        {"workspace_id": WORKSPACE_B, "name": "Blog", "pins_used": 40},
                    ],
                }
            )
        if path == "/v1/activity-logs":
            return _FakeResponse(
                {"items": [{"id": "log_1", **(kwargs.get("params") or {})}], "next_cursor": None}
            )
        if path == "/v1/pins" and method == "GET":
            return _FakeResponse(
                [{"id": "pin_1", **(kwargs.get("params") or {})}],
                headers={"X-Total-Count": "3"},
            )
        if path == "/v1/schedules" and method == "GET":
            # No X-Total-Count: behaves like an API older than 1.34.
            return _FakeResponse([{"id": "sched_1", **(kwargs.get("params") or {})}])
        if path == "/v1/dashboard/summary":
            return _FakeResponse({"granularity": "day", **(kwargs.get("params") or {})})
        if path == "/v1/pins/validate":
            return _FakeResponse(
                {"valid": True, "dry_run": True, "checks": [], "resolved": kwargs["json"]}
            )
        if path == "/v1/schedules/validate":
            return _FakeResponse({"valid": False, "dry_run": True, "checks": [{"name": "run_at"}]})
        if path == "/v1/schedules" and method == "POST":
            return _FakeResponse({"id": "sched_new", "status": "scheduled", **kwargs["json"]})
        if path == "/v1/pins" and method == "POST":
            return _FakeResponse({"id": "pin_new", "status": "queued", **kwargs["json"]})
        if path == "/v1/pins/{pin_id}" and method == "GET":
            return _FakeResponse(
                {"id": kwargs["path_params"]["pin_id"], "title": "Demo pin", "ai_disclosures": []}
            )
        if path == "/v1/pins/batch":
            return _FakeResponse({"created_count": len(kwargs["json"]["pins"]), "results": []})
        if path == "/v1/schedules/{schedule_id}" and method == "PATCH":
            return _FakeResponse(
                {
                    "id": kwargs["path_params"]["schedule_id"],
                    "status": "scheduled",
                    **kwargs["json"],
                }
            )
        if path == "/v1/pinterest/boards/{board_id}" and method == "PATCH":
            return _FakeResponse({"id": kwargs["path_params"]["board_id"], **kwargs["json"]})
        if path == "/v1/pins/{pin_id}" and method == "PATCH":
            return _FakeResponse({"id": kwargs["path_params"]["pin_id"], **kwargs["json"]})
        if path == "/v1/pins/{pin_id}" and method == "DELETE":
            if kwargs.get("params") and kwargs["path_params"]["pin_id"] != "pin_old_api":
                return _FakeResponse(
                    {"id": "pin_1", "deleted": True, "removed_from_pinterest": True}
                )
            return _FakeResponse(None, status_code=204)
        if path.endswith("/analytics"):
            return _FakeResponse(
                {"totals": {"impression": 5}, "daily": [], **(kwargs.get("params") or {})}
            )
        if path == "/v1/pinterest/boards/{board_id}/access":
            return _FakeResponse(
                {"publishable": True, "status": "ok", **(kwargs.get("params") or {})}
            )
        raise AssertionError(f"Unexpected request: {method} {path}")


@pytest.fixture(autouse=True)
def _no_workspace_list():
    _FakeClient.workspaces = None
    yield
    _FakeClient.workspaces = None


def _service() -> PinBridgeService:
    _FakeClient.instances.clear()
    return PinBridgeService(Settings(pinbridge_api_key="pb_local_key"), client_factory=_FakeClient)


def _last_request() -> dict:
    return _FakeClient.instances[-1].requests[-1]


def test_service_uses_bound_request_api_key() -> None:
    service = PinBridgeService(Settings(), client_factory=_FakeClient)
    token = bind_current_api_key("pb_test_123")

    async def run() -> None:
        accounts = await service.list_pinterest_accounts()
        assert accounts["items"] == [{"id": "acct_1", "username": "demo"}]
        assert accounts["next_step"] is None
        assert _FakeClient.instances[-1].kwargs["api_key"] == "pb_test_123"

    try:
        asyncio.run(run())
    finally:
        reset_current_api_key(token)


def test_service_related_terms_normalizes_string_input() -> None:
    service = _service()

    async def run() -> None:
        response = await service.list_related_terms(
            account_id="acct_1", terms="home decor,  kitchen", exact_match=True
        )
        assert response["related_term_count"] == 2
        assert response["exact_match"] is True

    asyncio.run(run())


def test_service_activity_logs_uses_raw_request_for_sdk_compatibility() -> None:
    service = _service()

    async def run() -> None:
        response = await service.list_activity_logs(
            limit=5, category="publishing", status="success", since="2026-03-30T12:00:00Z"
        )
        assert response["items"][0]["limit"] == 5
        assert response["items"][0]["since"] == "2026-03-30T12:00:00+00:00"

    asyncio.run(run())


def test_list_pins_and_schedules_send_filters_server_side() -> None:
    service = _service()

    async def run() -> None:
        await service.list_pins(
            limit=5, status="failed", error_code="board_access_denied", since="2026-09-01T00:00:00Z"
        )
        params = _last_request()["params"]
        assert params["status"] == "failed"
        assert params["error_code"] == "board_access_denied"
        assert params["since"] == "2026-09-01T00:00:00+00:00"
        assert "board_id" not in params and "removed" not in params
        assert "q" not in params and "sort" not in params
        schedules = await service.list_schedules(status="scheduled", account_id="acct_1")
        assert schedules["items"][0]["status"] == "scheduled"
        assert _last_request()["params"]["account_id"] == "acct_1"

    asyncio.run(run())


def test_list_pins_and_schedules_send_search_and_sort_and_report_totals() -> None:
    service = _service()

    async def run() -> None:
        pins = await service.list_pins(limit=1, offset=1, q="autumn salad", sort="title_asc")
        params = _last_request()["params"]
        assert params["q"] == "autumn salad"
        assert params["sort"] == "title_asc"
        assert pins["total"] == 3
        assert (pins["limit"], pins["offset"]) == (1, 1)
        assert pins["has_more"] is True  # 1 skipped + 1 returned < 3

        last_page = await service.list_pins(limit=1, offset=2)
        assert last_page["has_more"] is False

        schedules = await service.list_schedules(limit=1, q="soup", sort="run_at_asc")
        assert _last_request()["params"]["sort"] == "run_at_asc"
        # Without the header (API < 1.34) total is unknown; a full page may have more.
        assert schedules["total"] is None
        assert schedules["has_more"] is True
        partial = await service.list_schedules(limit=5)
        assert partial["has_more"] is False

    asyncio.run(run())


def test_list_pins_returns_summaries_unless_full_detail_is_asked() -> None:
    full_pin = {
        "id": "pin_1",
        "workspace_id": "ws_1",
        "title": "Apple crisp",
        "description": "A long description " * 20,
        "alt_text": "Apple crisp in a dish",
        "media_url": "https://cdn.example.com/a.jpg",
        "image_url": "https://cdn.example.com/a.jpg",
        "idempotency_key": "idem-1",
        "status": "published",
        "board_id": "b1",
        "pinterest_account_id": "acct_1",
        "pinterest_pin_id": "123",
        "link_url": "https://example.com/apple-crisp",
        "error_code": None,
        "error_message": None,
        "created_at": "2026-05-08T13:13:03Z",
        "published_at": "2026-09-25T15:31:11Z",
        "removed_from_pinterest_at": None,
    }

    class _FullPinClient(_FakeClient):
        async def request(self, method: str, path: str, **kwargs):  # noqa: ANN003
            return _FakeResponse([full_pin], headers={"X-Total-Count": "1"})

    service = PinBridgeService(
        Settings(pinbridge_api_key="pb_local_key"), client_factory=_FullPinClient
    )

    async def run() -> None:
        summary = await service.list_pins(limit=1)
        (pin,) = summary["items"]
        assert set(pin) == set(PIN_SUMMARY_FIELDS)
        assert pin["title"] == "Apple crisp"
        assert pin["published_at"] == "2026-09-25T15:31:11Z"
        assert "description" not in pin and "media_url" not in pin
        assert summary["total"] == 1

        full = await service.list_pins(limit=1, detail="full")
        assert full["items"] == [full_pin]

    asyncio.run(run())


def test_list_pins_sends_the_removed_filter() -> None:
    service = _service()

    async def run() -> None:
        await service.list_pins(removed=True)
        assert _last_request()["params"]["removed"] == "true"
        await service.list_pins(removed=False)
        assert _last_request()["params"]["removed"] == "false"

    asyncio.run(run())


def test_analytics_pass_the_source() -> None:
    service = _service()

    async def run() -> None:
        await service.get_pin_analytics("pin_1", source="stored")
        assert _last_request()["params"] == {"source": "stored"}
        await service.get_account_analytics("acct_1", start_date="2026-09-01", source="live")
        assert _last_request()["params"] == {"start_date": "2026-09-01", "source": "live"}
        await service.get_pin_analytics("pin_1")
        assert _last_request()["params"] == {}
        await service.get_pin_analytics("pin_1", include_daily=False)
        assert _last_request()["params"] == {"include_daily": "false"}
        await service.get_account_analytics("acct_1", include_daily=True)
        assert _last_request()["params"] == {"include_daily": "true"}

    asyncio.run(run())


def test_list_pinterest_accounts_keeps_the_health_fields() -> None:
    """The typed SDK model must carry every health field the tool description promises."""
    import httpx
    from pinbridge_sdk import AsyncPinbridgeClient

    account = {
        "id": "9ef04827-4283-41aa-8210-59f6d4926f4f",
        "workspace_id": "336a6084-27c3-4320-a9fa-3f5695ade491",
        "pinterest_user_id": "1151092123417052841",
        "display_name": "amendorg",
        "username": "amendorg",
        "scopes": "boards:read,pins:read",
        "token_expires_at": "2026-04-28T15:23:21Z",
        "health_status": "reconnect_required",
        "health_message": "Reconnect this Pinterest account.",
        "health_checked_at": "2026-09-25T20:00:00Z",
        "reconnect_required": True,
        "missing_scopes": [],
        "created_at": "2026-03-24T00:28:02Z",
        "updated_at": "2026-03-29T15:23:21Z",
        "revoked_at": None,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/pinterest/accounts"
        return httpx.Response(200, json=[account])

    def factory(**kwargs):  # noqa: ANN003, ANN202
        return AsyncPinbridgeClient(
            api_key="pb_test", base_url="https://api.test", transport=httpx.MockTransport(handler)
        )

    service = PinBridgeService(Settings(pinbridge_api_key="pb_test"), client_factory=factory)
    (result,) = asyncio.run(service.list_pinterest_accounts())["items"]
    for field in (
        "health_status",
        "health_message",
        "reconnect_required",
        "missing_scopes",
        "token_expires_at",
        "scopes",
    ):
        assert field in result, field
    assert result["reconnect_required"] is True


def test_dashboard_summary_passes_range_zone_and_account() -> None:
    service = _service()

    async def run() -> None:
        summary = await service.get_dashboard_summary(
            start="2026-09-01", end="2026-09-08T00:00:00Z", tz="Europe/Paris", account_id="acct_1"
        )
        request = _last_request()
        assert request["method"] == "GET"
        assert request["path"] == "/v1/dashboard/summary"
        # An offset-less start stays offset-less so the API reads it in tz.
        assert request["params"] == {
            "start": "2026-09-01T00:00:00",
            "end": "2026-09-08T00:00:00+00:00",
            "tz": "Europe/Paris",
            "account_id": "acct_1",
        }
        assert summary["granularity"] == "day"

        await service.get_dashboard_summary()
        assert _last_request()["params"] == {"tz": "UTC"}

        with pytest.raises(ValueError, match="start must be an ISO 8601"):
            await service.get_dashboard_summary(start="last week")

    asyncio.run(run())


def test_create_pin_dry_run_validates_instead_of_publishing() -> None:
    service = _service()

    async def run() -> None:
        result = await service.create_pin(
            account_id="acct_1", board_id="b1", title="T", image_url="https://x/y.png", dry_run=True
        )
        assert result["valid"] is True
        assert result["resolved"]["idempotency_key"]
        assert _FakeClient.instances[-1].pins.created == []

        created = await service.create_pin(
            account_id="acct_1", board_id="b1", title="T", image_url="https://x/y.png"
        )
        assert created["status"] == "queued"
        assert "description" not in created  # None fields are not sent
        assert _last_request()["method"] == "POST"
        assert _last_request()["path"] == "/v1/pins"

    asyncio.run(run())


def test_create_schedule_dry_run_and_batch() -> None:
    service = _service()

    async def run() -> None:
        result = await service.create_schedule(
            account_id="acct_1",
            board_id="b1",
            title="T",
            run_at="2026-10-01T10:00:00Z",
            image_url="https://x/y.png",
            dry_run=True,
        )
        assert result["valid"] is False
        assert _last_request()["json"]["run_at"] == "2026-10-01T10:00:00+00:00"

        batch = await service.create_pins_batch(
            [
                {
                    "account_id": "acct_1",
                    "board_id": "b1",
                    "title": "A",
                    "image_url": "https://x/a",
                },
                {
                    "account_id": "acct_1",
                    "board_id": "b1",
                    "title": "B",
                    "image_url": "https://x/b",
                    "idempotency_key": "k-b",
                },
            ]
        )
        assert batch["created_count"] == 2
        sent = _last_request()["json"]["pins"]
        assert sent[1]["idempotency_key"] == "k-b"
        assert sent[0]["idempotency_key"]

    asyncio.run(run())


def test_create_and_update_schedule_send_alt_text() -> None:
    service = _service()

    async def run() -> None:
        fields = {
            "account_id": "acct_1",
            "board_id": "b1",
            "title": "T",
            "run_at": "2030-01-01T10:00:00Z",
            "image_url": "https://x/y.png",
            "alt_text": "A bowl of soup",
        }
        await service.create_schedule(**fields, dry_run=True)
        assert _last_request()["json"]["alt_text"] == "A bowl of soup"

        created = await service.create_schedule(**fields)
        assert created["alt_text"] == "A bowl of soup"

        await service.update_schedule("sched_1", alt_text="A red bicycle")
        assert _last_request()["json"] == {"alt_text": "A red bicycle"}

    asyncio.run(run())


def test_batch_rejects_incomplete_entries() -> None:
    service = _service()
    with pytest.raises(ValueError, match="pins\\[0\\] is missing required field 'board_id'"):
        asyncio.run(service.create_pins_batch([{"account_id": "a", "title": "x"}]))


def test_update_delete_retry_and_analytics_hit_new_endpoints() -> None:
    service = _service()

    async def run() -> None:
        updated = await service.update_pin("pin_1", title="Fixed", description="d")
        assert updated == {"id": "pin_1", "title": "Fixed", "description": "d"}

        with pytest.raises(ValueError):
            await service.update_pin("pin_1")

        removed = await service.delete_pin("pin_1")
        assert removed["removed_from_pinterest"] is True
        assert _last_request()["params"] == {"delete_from_pinterest": "true"}

        record_only = await service.delete_pin("pin_1", delete_from_pinterest=False)
        assert record_only == {
            "id": "pin_1",
            "deleted": True,
            "removed_from_pinterest": False,
            "pinterest_pin_id": None,
            "reason": "record_only",
        }

        old_api = await service.delete_pin("pin_old_api")
        assert old_api["reason"] == "api_version_too_old"
        assert "still live on Pinterest" in old_api["warning"]

        retried = await service.retry_pin("pin_1", board_id="b2")
        assert retried["status"] == "queued"
        assert _FakeClient.instances[-1].pins.retries == [("pin_1", {"board_id": "b2"})]
        await service.retry_pin("pin_1")
        assert _FakeClient.instances[-1].pins.retries[-1] == ("pin_1", None)

        analytics = await service.get_pin_analytics(
            "pin_1", start_date="2026-09-01", metrics="IMPRESSION"
        )
        assert analytics["totals"] == {"impression": 5}
        assert analytics["start_date"] == "2026-09-01"
        account = await service.get_account_analytics("acct_1", end_date="2026-09-20")
        assert account["end_date"] == "2026-09-20"

        access = await service.check_board_access(account_id="acct_1", board_id="b1", fresh=True)
        assert access["publishable"] is True
        assert access["fresh"] == "true"

    asyncio.run(run())


def test_upload_asset_from_base64_and_validation() -> None:
    service = _service()

    async def run() -> None:
        payload = base64.b64encode(b"\x89PNG...").decode()
        asset = await service.upload_asset(
            filename="hero.png", content_base64=payload, content_type="image/png"
        )
        assert asset["id"] == "asset_1"
        kind, data, filename, content_type = _FakeClient.instances[-1].assets.uploads[0]
        assert (kind, data, filename, content_type) == (
            "image",
            b"\x89PNG...",
            "hero.png",
            "image/png",
        )

        video = await service.upload_asset(
            filename="clip.mp4", content_base64=payload, asset_type="video"
        )
        assert video["id"] == "asset_2"

    asyncio.run(run())

    with pytest.raises(ValueError, match="exactly one of file, content_base64 or source_url"):
        asyncio.run(service.upload_asset(filename="x.png"))
    with pytest.raises(ValueError, match="exactly one"):
        asyncio.run(
            service.upload_asset(
                filename="x.png", content_base64="aGk=", file_url="https://files.example.com/f"
            )
        )
    with pytest.raises(ValueError, match="valid base64"):
        asyncio.run(service.upload_asset(filename="x.png", content_base64="not base64!!"))


def test_upload_asset_explains_a_file_path_sent_as_base64() -> None:
    """ChatGPT once sent its sandbox path as content_base64; point it at the file param."""
    service = _service()
    for path in (
        "/mnt/data/A simple homeschool folder system (1)(2).png",
        "sandbox:/mnt/data/pin.png",
        "file:///tmp/pin.png",
    ):
        with pytest.raises(ValueError, match="file path.*file parameter"):
            asyncio.run(service.upload_asset(filename="x.png", content_base64=path))
    # A JPEG's base64 starts with "/9j/", so a leading slash alone is not a path.
    jpeg = base64.b64encode(b"\xff\xd8\xff\xe0 jpeg bytes").decode()
    assert jpeg.startswith("/9j/")
    asyncio.run(service.upload_asset(filename="x.jpg", content_base64=jpeg))
    assert _FakeClient.instances[-1].assets.uploads[-1][1] == b"\xff\xd8\xff\xe0 jpeg bytes"
    with pytest.raises(ValueError, match="asset_type"):
        asyncio.run(service.upload_asset(filename="x.gif", content_base64="aGk=", asset_type="gif"))


def test_upload_asset_accepts_wrapped_unpadded_and_data_uri_base64() -> None:
    service = _service()
    raw = base64.b64encode(b"hello world").decode()  # aGVsbG8gd29ybGQ=
    variants = [
        raw[:8] + "\n" + raw[8:],
        raw.rstrip("="),
        f"data:image/png;base64,{raw}",
    ]
    for variant in variants:
        asyncio.run(service.upload_asset(filename="x.png", content_base64=variant))
        assert _FakeClient.instances[-1].assets.uploads[-1][1] == b"hello world"


class _StreamedResponse:
    def __init__(self, status_code=200, headers=None, chunks=(b"bytes-from-url",)):
        self.status_code = status_code
        self.headers = headers or {"content-type": "image/jpeg; charset=binary"}
        self._chunks = chunks

    async def aiter_bytes(self, size):
        for chunk in self._chunks:
            yield chunk


class _StreamContext:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, *args):
        return None


def _install_fetcher(monkeypatch, response, seen: list[str]):
    class _Fetcher:
        def __init__(self, *args, **kwargs) -> None:
            assert kwargs.get("follow_redirects") is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        def stream(self, method: str, url: str):
            seen.append(url)
            return _StreamContext(response)

    monkeypatch.setattr("pinbridge_mcp.service.httpx.AsyncClient", _Fetcher)


def test_upload_asset_from_public_source_url(monkeypatch) -> None:
    service = _service()
    monkeypatch.setattr("pinbridge_mcp.service._resolve_public_ip", lambda host: "1.1.1.1")
    seen: list[str] = []
    _install_fetcher(monkeypatch, _StreamedResponse(), seen)

    asset = asyncio.run(
        service.upload_asset(filename="hero.jpg", source_url="https://cdn.example.com/hero.jpg")
    )
    assert asset["id"] == "asset_1"
    assert seen == ["https://cdn.example.com/hero.jpg"]
    kind, data, filename, content_type = _FakeClient.instances[-1].assets.uploads[0]
    assert (data, content_type) == (b"bytes-from-url", "image/jpeg")


def test_upload_asset_refuses_private_hosts_schemes_and_redirects(monkeypatch) -> None:
    service = _service()
    seen: list[str] = []

    for url in (
        "http://127.0.0.1:8000/x.png",
        "http://169.254.169.254/latest",
        "http://api:8000/x",
    ):
        with pytest.raises(ValueError, match="public host"):
            asyncio.run(service.upload_asset(filename="x.png", source_url=url))
    with pytest.raises(ValueError, match="http\\(s\\)"):
        asyncio.run(service.upload_asset(filename="x.png", source_url="file:///etc/passwd"))

    monkeypatch.setattr("pinbridge_mcp.service._resolve_public_ip", lambda host: "1.1.1.1")
    _install_fetcher(
        monkeypatch, _StreamedResponse(status_code=302, headers={"location": "https://z"}), seen
    )
    with pytest.raises(ValueError, match="redirects"):
        asyncio.run(service.upload_asset(filename="x.png", source_url="https://cdn.example.com/a"))


def _install_fetcher_sequence(monkeypatch, responses, seen: list[str]):
    queue = list(responses)

    class _Fetcher:
        def __init__(self, *args, **kwargs) -> None:
            assert kwargs.get("follow_redirects") is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        def stream(self, method: str, url: str):
            seen.append(url)
            return _StreamContext(queue.pop(0))

    monkeypatch.setattr("pinbridge_mcp.service.httpx.AsyncClient", _Fetcher)


def test_upload_asset_from_a_client_file_link_follows_checked_redirects(monkeypatch) -> None:
    service = _service()
    checked: list[str] = []

    def fake_is_public(host: str) -> str | None:
        checked.append(host)
        if host == "metadata.internal":
            return None
        return "1.1.1.1"

    monkeypatch.setattr("pinbridge_mcp.service._resolve_public_ip", fake_is_public)
    seen: list[str] = []
    _install_fetcher_sequence(
        monkeypatch,
        [
            _StreamedResponse(status_code=302, headers={"location": "https://store.example/f1"}),
            _StreamedResponse(headers={"content-type": "image/png"}, chunks=(b"png-bytes",)),
        ],
        seen,
    )
    asset = asyncio.run(
        service.upload_asset(filename="pin.png", file_url="https://files.example.com/f?sig=1")
    )
    assert asset["id"] == "asset_1"
    assert seen == ["https://files.example.com/f?sig=1", "https://store.example/f1"]
    assert checked == ["files.example.com", "store.example"]
    kind, data, filename, content_type = _FakeClient.instances[-1].assets.uploads[0]
    assert (kind, data, filename, content_type) == ("image", b"png-bytes", "pin.png", "image/png")

    # A hop to a private host is refused, and the signed link is never echoed back.
    _install_fetcher_sequence(
        monkeypatch,
        [_StreamedResponse(status_code=302, headers={"location": "http://metadata.internal/"})],
        seen,
    )
    with pytest.raises(ValueError, match="file.download_url must point at a public host") as err:
        asyncio.run(service.upload_asset(filename="x.png", file_url="https://files.example.com/g"))
    assert "metadata.internal" not in str(err.value)

    _install_fetcher_sequence(
        monkeypatch,
        [_StreamedResponse(status_code=302, headers={"location": "/again"}) for _ in range(4)],
        seen,
    )
    with pytest.raises(ValueError, match="redirects more than 3 times"):
        asyncio.run(service.upload_asset(filename="x.png", file_url="https://files.example.com/h"))

    _install_fetcher_sequence(monkeypatch, [_StreamedResponse(status_code=403)], seen)
    with pytest.raises(ValueError, match="Could not fetch file.download_url \\(HTTP 403\\)"):
        asyncio.run(service.upload_asset(filename="x.png", file_url="https://files.example.com/i"))


def test_upload_asset_enforces_size_ceiling_while_streaming(monkeypatch) -> None:
    from pinbridge_mcp import service as service_module

    service = _service()
    monkeypatch.setattr("pinbridge_mcp.service._resolve_public_ip", lambda host: "1.1.1.1")
    monkeypatch.setattr(service_module, "_MAX_ASSET_BYTES", 10)
    seen: list[str] = []
    _install_fetcher(monkeypatch, _StreamedResponse(headers={"content-length": "11"}), seen)
    with pytest.raises(ValueError, match="200 MB"):
        asyncio.run(service.upload_asset(filename="x.png", source_url="https://cdn.example.com/a"))

    _install_fetcher(
        monkeypatch, _StreamedResponse(headers={}, chunks=(b"123456", b"7890123")), seen
    )
    with pytest.raises(ValueError, match="200 MB"):
        asyncio.run(service.upload_asset(filename="x.png", source_url="https://cdn.example.com/b"))


def test_host_is_public_rejects_private_and_accepts_global(monkeypatch) -> None:
    from pinbridge_mcp.service import _host_is_public

    def fake_getaddrinfo(host, port):
        table = {"private.internal": "10.0.0.5", "public.example": "93.184.216.34"}
        return [(None, None, None, None, (table[host], 0))]

    monkeypatch.setattr("pinbridge_mcp.service.socket.getaddrinfo", fake_getaddrinfo)
    assert _host_is_public("private.internal") is False
    assert _host_is_public("public.example") is True


def test_delete_asset_refuses_in_use_asset_until_confirmed() -> None:
    service = _service()

    async def run() -> None:
        unused = await service.delete_asset("asset_1")
        assert unused == {
            "asset_id": "asset_1",
            "deleted": True,
            "requires_confirmation": False,
            "referenced_pin_count": 0,
            "freed_bytes": 1024,
        }
        refused = await service.delete_asset("asset_in_use")
        assert refused["deleted"] is False
        assert refused["requires_confirmation"] is True
        assert refused["referenced_pin_count"] == 2
        forced = await service.delete_asset("asset_in_use", confirm=True)
        assert forced["deleted"] is True
        assert [client.assets.deleted for client in _FakeClient.instances] == [
            [("asset_1", False)],
            [("asset_in_use", False)],
            [("asset_in_use", True)],
        ]

    asyncio.run(run())


def test_webhook_create_and_delete() -> None:
    service = _service()

    async def run() -> None:
        created = await service.create_webhook(
            url="https://example.com/hook", secret="0123456789abcdef", events=["pin.published"]
        )
        assert created["id"] == "webhook_new"
        deleted = await service.delete_webhook("webhook_1")
        assert deleted == {"deleted": True, "webhook_id": "webhook_1"}
        assert _FakeClient.instances[-1].webhooks.deleted == ["webhook_1"]

    asyncio.run(run())


def test_webhook_update_sends_only_given_fields() -> None:
    service = _service()

    async def run() -> None:
        updated = await service.update_webhook("webhook_1", is_enabled=False)
        assert updated == {"id": "webhook_1", "is_enabled": False}
        assert _FakeClient.instances[-1].webhooks.updated == [("webhook_1", {"is_enabled": False})]

    asyncio.run(run())


def test_webhook_update_rejects_empty_change() -> None:
    service = _service()
    with pytest.raises(ValueError, match="at least one"):
        asyncio.run(service.update_webhook("webhook_1"))


def test_update_schedule_sends_only_given_fields_and_normalizes_run_at() -> None:
    service = _service()

    async def run() -> None:
        updated = await service.update_schedule(
            "sched_1", run_at="2030-01-01T10:00:00+02:00", title="Moved"
        )
        assert updated["id"] == "sched_1"
        sent = _FakeClient.instances[-1].requests[-1]
        assert sent["method"] == "PATCH"
        assert sent["json"] == {"run_at": "2030-01-01T10:00:00+02:00", "title": "Moved"}

    asyncio.run(run())
    with pytest.raises(ValueError, match="at least one"):
        asyncio.run(service.update_schedule("sched_1"))
    with pytest.raises(ValueError, match="not both"):
        asyncio.run(service.update_schedule("sched_1", image_url="https://x/a.png", asset_id="a"))
    with pytest.raises(ValueError, match="run_at"):
        asyncio.run(service.update_schedule("sched_1", run_at="tomorrow"))


def test_update_board_requires_a_change() -> None:
    service = _service()

    async def run() -> None:
        updated = await service.update_board("board_1", account_id="acct_1", name="Renamed")
        assert updated == {"id": "board_1", "account_id": "acct_1", "name": "Renamed"}

    asyncio.run(run())
    with pytest.raises(ValueError, match="at least one"):
        asyncio.run(service.update_board("board_1", account_id="acct_1"))


def test_schedule_retry_and_delete() -> None:
    service = _service()

    async def run() -> None:
        retried = await service.retry_schedule("sched_1")
        assert retried == {"id": "sched_1", "status": "scheduled"}
        assert _FakeClient.instances[-1].schedules.retried == ["sched_1"]
        deleted = await service.delete_schedule("sched_2")
        assert deleted == {"deleted": True, "schedule_id": "sched_2"}
        assert _FakeClient.instances[-1].schedules.deleted == ["sched_2"]

    asyncio.run(run())


def test_format_error_surfaces_code_and_remediation() -> None:
    error = APIError(
        status_code=422,
        message="Pinterest has no board with this ID visible to the connected account.",
        code=None,
        details={
            "detail": {"error": {"code": "board_not_found"}},
            "error": {
                "code": "board_not_found",
                "message": (
                    "Pinterest has no board with this ID visible to the connected account."
                ),
                "remediation": (
                    "Refresh the board list and use a board ID that belongs to this account."
                ),
            },
        },
    )
    text = PinBridgeService.format_error(error)
    assert text == (
        "PinBridge API error (422) [board_not_found]: Pinterest has no board with this ID "
        "visible to the connected account. Fix: Refresh the board list and use a board ID "
        "that belongs to this account."
    )
    scope = AuthenticationError(
        status_code=403,
        message="This API key does not have the 'write' scope.",
        details={
            "error": {
                "code": "insufficient_scope",
                "message": "This API key does not have the 'write' scope.",
                "remediation": "Ask a workspace admin for a key with the write scope.",
            }
        },
    )
    assert PinBridgeService.format_error(scope) == (
        "PinBridge API error (403) [insufficient_scope]: This API key does not have the "
        "'write' scope. Fix: Ask a workspace admin for a key with the write scope."
    )
    login = AuthenticationError(
        status_code=401, message="Invalid API key", details="Invalid API key"
    )
    assert (
        PinBridgeService.format_error(login) == "PinBridge authentication failed: Invalid API key"
    )

    validation = APIError(
        status_code=422,
        message="Request validation failed for: title.",
        details={
            "error": {
                "code": "validation_error",
                "message": "Request validation failed for: title.",
                "errors": [
                    {"loc": ["body", "title"], "msg": "String should have at most 100 characters"}
                ],
            }
        },
    )
    assert PinBridgeService.format_error(validation) == (
        "PinBridge API error (422) [validation_error]: Request validation failed for: title. "
        "(title: String should have at most 100 characters)"
    )
    limited = APIError(
        status_code=429,
        message="Too many Pinterest read requests",
        details={
            "error": {
                "code": "rate_limited",
                "message": "Too many Pinterest read requests",
                "retry_after_seconds": 42,
                "remediation": "Retry after the Retry-After window.",
            }
        },
    )
    assert "Retry after 42s." in PinBridgeService.format_error(limited)
    plain = APIError(status_code=500, message="Internal server error", details="boom")
    assert (
        PinBridgeService.format_error(plain) == "PinBridge API error (500): Internal server error"
    )


def test_empty_account_list_tells_the_assistant_to_share_the_connect_link() -> None:
    import httpx
    from pinbridge_sdk import AsyncPinbridgeClient

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    def factory(**kwargs):  # noqa: ANN003, ANN202
        return AsyncPinbridgeClient(
            api_key="pb_test", base_url="https://api.test", transport=httpx.MockTransport(handler)
        )

    service = PinBridgeService(
        Settings(pinbridge_api_key="pb_test", app_base_url="https://app.example/"),
        client_factory=factory,
    )
    result = asyncio.run(service.list_pinterest_accounts())

    assert result["items"] == []
    assert result["connect_url"] == "https://app.example/app?section=get-started&from=assistant"
    assert result["connect_url"] in result["next_step"]


def test_format_error_keeps_the_upgrade_link_for_the_user() -> None:
    url = "https://app.pinbridge.io/pricing?upgrade=pins_monthly&highlight=starter"
    error = APIError(
        status_code=402,
        message="You've used all 50 pins included in the Playground plan this month.",
        code=None,
        details={
            "error": {
                "code": "quota_exceeded",
                "message": "You've used all 50 pins included in the Playground plan this month.",
                "remediation": f"Upgrade to Starter for 300 pins a month: {url}.",
                "upgrade_url": url,
            }
        },
    )
    text = PinBridgeService.format_error(error)
    assert "[quota_exceeded]" in text
    assert text.count(url) == 1


def test_format_error_adds_a_link_the_remediation_lacks() -> None:
    url = "https://app.pinbridge.io/app?section=get-started"
    error = APIError(
        status_code=404,
        message="No Pinterest account is connected to this workspace yet.",
        code=None,
        details={
            "error": {
                "code": "pinterest_not_connected",
                "message": "No Pinterest account is connected to this workspace yet.",
                "connect_url": url,
            }
        },
    )
    text = PinBridgeService.format_error(error)
    assert text.endswith(f"Connect: {url}")


def test_schedule_answer_keeps_the_api_warnings() -> None:
    """create_schedule returns the API's JSON, so its warnings reach the client (DEV-853)."""
    warning = {
        "code": "media_link_may_expire",
        "message": "image_url is a Dropbox temporary link.",
        "remediation": "Upload the file and set asset_id on the schedule.",
        "field": "image_url",
        "expires_at": "2030-01-01T09:00:00Z",
    }

    class _WarningClient(_FakeClient):
        async def request(self, method: str, path: str, **kwargs) -> _FakeResponse:
            if path == "/v1/schedules" and method == "POST":
                self.requests.append({"method": method, "path": path, **kwargs})
                return _FakeResponse(
                    {"id": "sched_1", "status": "scheduled", "warnings": [warning]}
                )
            return await super().request(method, path, **kwargs)

    service = PinBridgeService(
        Settings(pinbridge_api_key="pb_local_key"), client_factory=_WarningClient
    )
    answer = asyncio.run(
        service.create_schedule(
            account_id="acct_1",
            board_id="b1",
            title="T",
            run_at="2030-01-01T10:00:00Z",
            image_url="https://www.dropbox.com/scl/fi/x/pin.png",
        )
    )
    assert answer["warnings"] == [warning]


def test_ai_disclosures_reach_the_api_on_every_write() -> None:
    """DEV-913: the labels go to the API on create, dry run, schedule and both edits."""
    service = _service()
    labels = ["AI_MODIFIED", "SYNTHETIC_PERFORMER"]

    async def run() -> None:
        pin_fields = {
            "account_id": "acct_1",
            "board_id": "b1",
            "title": "T",
            "image_url": "https://x/y.png",
            "ai_disclosures": labels,
        }
        await service.create_pin(**pin_fields, dry_run=True)
        assert _last_request()["json"]["ai_disclosures"] == labels

        created = await service.create_pin(**pin_fields)
        assert _last_request()["json"]["ai_disclosures"] == labels
        # The raw API answer is returned, so the labels show in the result.
        assert created["ai_disclosures"] == labels

        await service.update_pin("pin_1", ai_disclosures=[])
        assert _last_request()["json"] == {"ai_disclosures": []}

        schedule_fields = {
            "account_id": "acct_1",
            "board_id": "b1",
            "title": "T",
            "run_at": "2030-01-01T10:00:00Z",
            "image_url": "https://x/y.png",
            "ai_disclosures": ["AI_MODIFIED"],
        }
        await service.create_schedule(**schedule_fields, dry_run=True)
        assert _last_request()["json"]["ai_disclosures"] == ["AI_MODIFIED"]
        created_schedule = await service.create_schedule(**schedule_fields)
        assert created_schedule["ai_disclosures"] == ["AI_MODIFIED"]

        await service.update_schedule("sched_1", ai_disclosures=["SYNTHETIC_PERFORMER"])
        assert _last_request()["json"] == {"ai_disclosures": ["SYNTHETIC_PERFORMER"]}

        plain = await service.create_pin(
            account_id="acct_1", board_id="b1", title="T", image_url="https://x/y.png"
        )
        assert "ai_disclosures" not in _last_request()["json"]
        assert plain["status"] == "queued"

    asyncio.run(run())


def test_get_pin_returns_the_api_json() -> None:
    service = _service()

    async def run() -> None:
        pin = await service.get_pin("pin_9")
        assert pin == {"id": "pin_9", "title": "Demo pin", "ai_disclosures": []}
        assert _last_request()["path_params"] == {"pin_id": "pin_9"}

    asyncio.run(run())


# ------------------------------------------------------------------ workspace links


def _workspace_list(active: str | None, *ids: str) -> dict:
    return {
        "organization": {"id": "org_1", "name": "Acme"},
        "active_workspace_id": active,
        "workspaces": [
            {"id": workspace, "name": workspace[:4], "is_active": workspace == active}
            for workspace in ids
        ],
    }


def _workspace_lookups() -> int:
    return sum(
        1
        for client in _FakeClient.instances
        for request in client.requests
        if request["path"] == "/v1/workspaces"
    )


def test_with_workspace_keeps_the_query_and_replaces_an_old_workspace() -> None:
    base = "https://app.example/app?section=get-started&from=assistant"
    assert with_workspace(base, None) == base
    assert with_workspace(base, WORKSPACE_A) == f"{base}&workspace={WORKSPACE_A}"
    assert (
        with_workspace(f"{base}&workspace={WORKSPACE_B}", WORKSPACE_A)
        == f"{base}&workspace={WORKSPACE_A}"
    )
    assert with_workspace("https://app.example/pricing", WORKSPACE_A) == (
        f"https://app.example/pricing?workspace={WORKSPACE_A}"
    )


def test_active_workspace_id_reads_the_key_workspace_only() -> None:
    assert active_workspace_id(_workspace_list(WORKSPACE_A, WORKSPACE_A)) == WORKSPACE_A
    # Older answers without active_workspace_id: the item marked active.
    listed = _workspace_list(WORKSPACE_B, WORKSPACE_A, WORKSPACE_B)
    del listed["active_workspace_id"]
    assert active_workspace_id(listed) == WORKSPACE_B
    # An organization key reaches every workspace and none is active.
    assert active_workspace_id(_workspace_list(None, WORKSPACE_A, WORKSPACE_B)) is None
    assert active_workspace_id({"active_workspace_id": "not-a-uuid"}) is None
    assert active_workspace_id(["unexpected"]) is None


def test_connect_url_opens_the_key_workspace() -> None:
    service = PinBridgeService(
        Settings(pinbridge_api_key="pb_local_key", app_base_url="https://app.example"),
        client_factory=_FakeClient,
    )
    _FakeClient.instances.clear()
    _FakeClient.workspaces = _workspace_list(WORKSPACE_A, WORKSPACE_A, WORKSPACE_B)

    result = asyncio.run(service.list_pinterest_accounts())

    assert result["connect_url"] == (
        f"https://app.example/app?section=get-started&from=assistant&workspace={WORKSPACE_A}"
    )
    _FakeClient.workspaces = None


def test_connect_url_without_a_workspace_list_stays_as_before() -> None:
    service = PinBridgeService(
        Settings(pinbridge_api_key="pb_local_key", app_base_url="https://app.example"),
        client_factory=_FakeClient,
    )
    _FakeClient.instances.clear()
    for answer in (None, AuthenticationError(status_code=401, message="Invalid API key")):
        _FakeClient.workspaces = answer
        service._workspace_ids.clear()
        result = asyncio.run(service.list_pinterest_accounts())
        assert result["connect_url"] == (
            "https://app.example/app?section=get-started&from=assistant"
        )
    # An organization key: no single workspace to name.
    _FakeClient.workspaces = _workspace_list(None, WORKSPACE_A, WORKSPACE_B)
    service._workspace_ids.clear()
    assert asyncio.run(service.connect_pinterest_url()).endswith("from=assistant")


def test_the_workspace_is_looked_up_once_per_key(monkeypatch) -> None:
    service = _service()
    _FakeClient.workspaces = _workspace_list(WORKSPACE_A, WORKSPACE_A)

    async def run() -> None:
        assert await service.workspace_id() == WORKSPACE_A
        assert await service.workspace_id() == WORKSPACE_A
        await service.list_pinterest_accounts()
        assert _workspace_lookups() == 1
        # Another key asks for its own.
        _FakeClient.workspaces = _workspace_list(WORKSPACE_B, WORKSPACE_B)
        token = bind_current_api_key("pb_other_key")
        try:
            assert await service.workspace_id() == WORKSPACE_B
        finally:
            reset_current_api_key(token)
        assert _workspace_lookups() == 2
        assert await service.workspace_id() == WORKSPACE_A

    asyncio.run(run())
    # The plaintext key is never a cache key.
    assert all("pb_" not in key for key in service._workspace_ids)


def test_a_missing_workspace_is_asked_again_later(monkeypatch) -> None:
    service = _service()
    now = [1000.0]
    monkeypatch.setattr(service_module, "_clock", lambda: now[0])

    async def run() -> None:
        assert await service.workspace_id() is None
        assert await service.workspace_id() is None
        assert _workspace_lookups() == 1
        # The organization gets the workspace list released; the next ask after the
        # retry window finds the workspace.
        _FakeClient.workspaces = _workspace_list(WORKSPACE_A, WORKSPACE_A)
        now[0] += service_module._WORKSPACE_RETRY_SECONDS + 1
        assert await service.workspace_id() == WORKSPACE_A
        assert _workspace_lookups() == 2

    asyncio.run(run())


def test_the_workspace_cache_holds_a_bounded_number_of_keys(monkeypatch) -> None:
    service = _service()
    monkeypatch.setattr(service_module, "_WORKSPACE_CACHE_SIZE", 2)
    _FakeClient.workspaces = _workspace_list(WORKSPACE_A, WORKSPACE_A)

    async def run() -> None:
        for key in ("pb_one", "pb_two", "pb_three"):
            assert await service.workspace_id(key) == WORKSPACE_A

    asyncio.run(run())
    assert len(service._workspace_ids) == 2


def test_billing_status_keeps_the_per_workspace_breakdown() -> None:
    service = _service()

    result = asyncio.run(service.get_billing_status())

    assert _last_request() == {"method": "GET", "path": "/v1/billing/status"}
    assert result["calls_used"] == 190
    assert [row["workspace_id"] for row in result["by_workspace"]] == [WORKSPACE_A, WORKSPACE_B]


def test_the_quota_fallback_link_names_the_workspace() -> None:
    async def workspace_of(api_key: str) -> str | None:
        return WORKSPACE_A if api_key == "pb_key" else None

    quota = QuotaClient(
        "https://api.example", app_base_url="https://app.example", workspace_of=workspace_of
    )
    counts = {"requests_used": 100, "requests_limit": 100, "resets_at": "2026-12-07"}

    named = asyncio.run(quota._exhausted_message("pb_key", counts))
    plain = asyncio.run(quota._exhausted_message("pb_other", counts))
    from_api = asyncio.run(
        quota._exhausted_message("pb_key", {"upgrade": {"message": "From the API."}})
    )

    assert (
        f"https://app.example/pricing?upgrade=assistant_requests_weekly&workspace={WORKSPACE_A}."
        in named
    )
    assert "https://app.example/pricing?upgrade=assistant_requests_weekly." in plain
    assert from_api == "From the API."


# ------------------------------------------------------------------ organization keys (DEV-1072)


def _headers_sent() -> list[dict | None]:
    return [client.kwargs.get("headers") for client in _FakeClient.instances]


def test_workspace_id_runs_the_call_in_that_workspace() -> None:
    service = _service()
    _FakeClient.instances.clear()

    async def run() -> None:
        await service.list_webhooks(workspace_id=WORKSPACE_B)
        await service.upload_asset(
            filename="a.png",
            content_base64=base64.b64encode(b"png").decode(),
            workspace_id=WORKSPACE_A,
        )
        await service.delete_asset("asset_1", workspace_id=WORKSPACE_A)
        await service.create_webhook(
            url="https://example.com/h", secret="s" * 16, workspace_id=WORKSPACE_B
        )
        await service.delete_webhook("webhook_1", workspace_id=WORKSPACE_B)
        # Without it nothing changes: a workspace key never sends the header.
        await service.list_webhooks()

    asyncio.run(run())
    assert _headers_sent() == [
        {"PinBridge-Workspace": WORKSPACE_B},
        {"PinBridge-Workspace": WORKSPACE_A},
        {"PinBridge-Workspace": WORKSPACE_A},
        {"PinBridge-Workspace": WORKSPACE_B},
        {"PinBridge-Workspace": WORKSPACE_B},
        None,
    ]


def test_list_workspaces_for_an_organization_key_and_a_workspace_key() -> None:
    service = _service()
    _FakeClient.instances.clear()
    _FakeClient.workspaces = {
        **_workspace_list(None, WORKSPACE_A, WORKSPACE_B),
        "scope": "organization",
        "production": {"used": 2, "limit": 5, "remaining": 3},
    }
    try:
        listed = asyncio.run(service.list_workspaces())
    finally:
        _FakeClient.workspaces = None
    assert listed["scope"] == "organization"
    assert listed["organization"] == {"id": "org_1", "name": "Acme"}
    assert listed["active_workspace_id"] is None
    assert [item["id"] for item in listed["workspaces"]] == [WORKSPACE_A, WORKSPACE_B]
    assert "production" not in listed

    # The list not released to the organization (404): one workspace, nothing to pass.
    single = asyncio.run(service.list_workspaces())
    assert single["workspaces"] == []
    assert "no workspace_id is needed" in single["note"]


def test_workspace_required_tells_the_assistant_which_argument_to_pass() -> None:
    error = APIError(
        status_code=400,
        message="This organization API key needs a workspace for this request.",
        code=None,
        details={
            "error": {
                "code": "workspace_required",
                "message": "This organization API key needs a workspace for this request.",
                "remediation": "Send the PinBridge-Workspace header with the id of one of ...",
            }
        },
    )
    text = PinBridgeService.format_error(error)
    assert text.startswith("PinBridge API error (400) [workspace_required]:")
    assert "Call list_workspaces" in text
    assert "workspace_id" in text
    assert "header" not in text


def test_path_ids_cannot_retarget_other_routes() -> None:
    """The audit repros must fail before any SDK client is opened."""
    service = _service()
    opened = len(_FakeClient.instances)
    attacks: list[tuple[str, tuple, dict]] = [
        ("get_pin", ("../api-keys",), {}),
        ("delete_pin", ("../pinterest/accounts/acct_123",), {}),
        ("delete_webhook", ("../pins/pin_9",), {}),
        ("get_pin", ("..%2Fapi-keys",), {}),
        ("get_pin", ("",), {}),
        ("get_pin", (" ",), {}),
        ("get_pin", ("pin id",), {}),
        ("get_pin", ("pin?x=1",), {}),
        ("get_pin", ("pin#frag",), {}),
        ("get_template", ("../templates",), {}),
        ("delete_asset", ("../pins/pin_9",), {}),
        ("check_board_access", (), {"account_id": "acct_1", "board_id": "123/../x"}),
        ("update_board", ("../x",), {"account_id": "acct_1", "name": "Renamed"}),
        ("get_account_analytics", ("../api-keys",), {}),
    ]
    for name, args, kwargs in attacks:
        with pytest.raises(ValueError, match="single id"):
            asyncio.run(getattr(service, name)(*args, **kwargs))
    assert len(_FakeClient.instances) == opened

    pin_id = "11111111-1111-4111-8111-111111111111"

    async def allowed() -> None:
        pin = await service.get_pin("pin_1")
        assert pin["id"] == "pin_1"
        await service.get_pin(pin_id)
        await service.delete_pin(pin_id)
        await service.check_board_access(account_id="acct_1", board_id="12345")

    start = len(_FakeClient.instances)
    asyncio.run(allowed())
    assert _FakeClient.instances[start].requests[-1]["path_params"] == {"pin_id": "pin_1"}
    assert _FakeClient.instances[start + 1].requests[-1]["path_params"] == {"pin_id": pin_id}
    deleted = _FakeClient.instances[start + 2].requests[0]
    assert deleted["path"] == "/v1/pins/{pin_id}"
    assert deleted["path_params"] == {"pin_id": pin_id}
    board = _FakeClient.instances[start + 3].requests[0]
    assert board["path_params"] == {"board_id": "12345"}


def test_host_is_public_rejects_nat64_multicast_and_mapped_loopback(monkeypatch) -> None:
    from pinbridge_mcp.service import _host_is_public

    table = {
        "nat64.example": "64:ff9b::a9fe:a9fe",
        "nat64-local.example": "64:ff9b:1::a9fe:a9fe",
        "multicast.example": "224.0.0.1",
        "mapped.example": "::ffff:127.0.0.1",
        "public.example": "93.184.216.34",
    }

    def fake_getaddrinfo(host, port):
        return [(None, None, None, None, (table[host], 0))]

    monkeypatch.setattr("pinbridge_mcp.service.socket.getaddrinfo", fake_getaddrinfo)
    assert _host_is_public("nat64.example") is False
    assert _host_is_public("nat64-local.example") is False
    assert _host_is_public("multicast.example") is False
    assert _host_is_public("mapped.example") is False
    assert _host_is_public("public.example") is True


def test_asset_fetch_pins_the_validated_ip_and_hides_private_redirects(monkeypatch) -> None:
    """A name that rebinds to loopback on the second lookup must still dial the first IP."""
    import httpcore
    import httpx
    from httpcore._backends.anyio import AnyIOBackend

    from pinbridge_mcp import service as service_module

    service = _service()
    monkeypatch.setattr(service_module, "_ASSET_FETCH_TIMEOUT_SECONDS", 2.0)
    seen: dict[str, object] = {}
    lookups: list[str] = []

    def fake_getaddrinfo(host, port):
        lookups.append(host)
        if host != "rebind.test":
            raise AssertionError(host)
        ip = "1.1.1.1" if lookups.count("rebind.test") == 1 else "127.0.0.1"
        return [(None, None, None, None, (ip, 0))]

    class _CaptureStream(httpcore.AsyncNetworkStream):
        def __init__(self) -> None:
            self._sent = bytearray()
            self._read = False

        async def write(self, buffer: bytes, timeout: float | None = None) -> None:
            self._sent.extend(buffer)
            seen["request"] = bytes(self._sent)

        async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            if self._read:
                return b""
            self._read = True
            return b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK"

        async def aclose(self) -> None:
            return None

        async def start_tls(
            self,
            ssl_context: object,
            server_hostname: str | None = None,
            timeout: float | None = None,
        ) -> httpcore.AsyncNetworkStream:
            seen["sni"] = server_hostname
            return self

    async def spy_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
        seen.setdefault("connects", []).append(host)
        return _CaptureStream()

    real_client_init = httpx.AsyncClient.__init__
    real_transport_init = httpx.AsyncHTTPTransport.__init__

    def spy_client_init(self, *args, **kwargs):
        seen["client_trust_env"] = kwargs.get("trust_env", "missing")
        return real_client_init(self, *args, **kwargs)

    def spy_transport_init(self, *args, **kwargs):
        seen["transport_trust_env"] = kwargs.get("trust_env", "missing")
        return real_transport_init(self, *args, **kwargs)

    monkeypatch.setattr(service_module.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(AnyIOBackend, "connect_tcp", spy_connect)
    monkeypatch.setattr(httpx.AsyncClient, "__init__", spy_client_init)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "__init__", spy_transport_init)

    asset = asyncio.run(
        service.upload_asset(filename="hero.jpg", source_url="https://rebind.test/secret")
    )
    assert asset["id"] == "asset_1"
    assert seen["connects"] == ["1.1.1.1"]
    assert seen["sni"] == "rebind.test"
    assert b"host: rebind.test" in bytes(seen["request"]).lower()
    assert lookups == ["rebind.test"]
    assert seen["client_trust_env"] is False
    assert seen["transport_trust_env"] is False
    uploaded = _FakeClient.instances[-1].assets.uploads[0]
    assert uploaded[1] == b"OK"

    def resolve_cdn_only(host: str) -> str | None:
        if host == "cdn.example.com":
            return "1.1.1.1"
        return None

    monkeypatch.setattr(service_module, "_resolve_public_ip", resolve_cdn_only)
    private = "http://127.0.0.1/latest/meta-data"
    _install_fetcher(
        monkeypatch,
        _StreamedResponse(status_code=302, headers={"location": private}),
        [],
    )
    with pytest.raises(ValueError, match="non-public host") as err:
        asyncio.run(service.upload_asset(filename="x.png", source_url="https://cdn.example.com/a"))
    assert "127.0.0.1" not in str(err.value)
    assert "meta-data" not in str(err.value)
