"""Weekly assistant-request quota, enforced per tool call via the PinBridge API."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from .links import with_workspace

logger = logging.getLogger(__name__)


class QuotaClient:
    """Calls /v1/mcp/quota and /v1/mcp/track on the PinBridge API.

    Only tool calls count. Before a tool runs, ``check_quota`` asks the API
    whether the workspace has requests left this week; once they are used up the
    tool fails with the API's upgrade message, so the assistant can show the
    person why and where to upgrade. After the tool runs, ``track_background``
    adds one to the count. The handshake, tool listing and resource reads are
    never counted or blocked.

    If the API is unreachable or returns a server error, quota checks are skipped
    (fail open) and tracking is best-effort, so a hiccup does not take the MCP
    down. HTTP 401, 403 and 429 are refused: those are an answer about this key,
    not an outage.
    """

    def __init__(
        self,
        base_url: str,
        timeout: float = 5.0,
        *,
        app_base_url: str = "https://app.pinbridge.io",
        workspace_of: Callable[[str], Awaitable[str | None]] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._app_base_url = app_base_url.rstrip("/")
        self._timeout = timeout
        # The key's workspace, for the link this client builds itself.
        self._workspace_of = workspace_of
        # Hold background track tasks until they finish so a failing tool cannot
        # leave an unreferenced task, and a successful one is not collected early.
        self._background: set[asyncio.Task[None]] = set()

    def _headers(self, api_key: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {api_key}",
            "X-Pinbridge-Source": "mcp",
            "Content-Type": "application/json",
        }

    async def _exhausted_message(self, api_key: str, data: dict[str, Any]) -> str:
        upgrade = data.get("upgrade")
        if isinstance(upgrade, dict) and upgrade.get("message"):
            text = str(upgrade["message"])
            if upgrade.get("remediation"):
                text += f" {upgrade['remediation']}"
            return text
        # API older than 1.46: build the prompt from the counts.
        used = data.get("requests_used", "?")
        limit = data.get("requests_limit", "?")
        resets_at = data.get("resets_at", "?")
        workspace_id = await self._workspace_of(api_key) if self._workspace_of else None
        link = with_workspace(
            f"{self._app_base_url}/pricing?upgrade=assistant_requests_weekly", workspace_id
        )
        return (
            f"This workspace has used all {used}/{limit} assistant requests in its plan "
            f"this week. Upgrade for more: {link}. Or wait until the count resets on "
            f"Monday {resets_at}."
        )

    async def check_quota(self, api_key: str) -> tuple[bool, str | None]:
        """Check whether the workspace has quota remaining.

        Returns (True, None) if quota is available, or the quota API is unreachable
        or returns a server error (fail open).
        Returns (False, message) when the quota is used up, or the quota API
        answers 401, 403 or 429.
        """
        try:
            async with httpx.AsyncClient(timeout=self._timeout, trust_env=False) as client:
                resp = await client.get(
                    f"{self._base_url}/v1/mcp/quota",
                    headers=self._headers(api_key),
                )
        except Exception as exc:
            logger.warning("mcp_quota_check_failed_open error=%s", type(exc).__name__)
            return True, None

        if resp.status_code == 200:
            data: dict[str, Any] = resp.json()
            if data.get("quota_exhausted"):
                return False, await self._exhausted_message(api_key, data)
            return True, None
        if resp.status_code in {401, 403, 429}:
            logger.warning("mcp_quota_check_rejected status=%s", resp.status_code)
            return False, (
                "PinBridge refused the weekly quota check for this API key. "
                "Confirm the key is valid, or retry after the limit resets."
            )
        logger.warning("mcp_quota_check_failed_open status=%s", resp.status_code)
        return True, None

    async def track(self, api_key: str) -> None:
        """Increment MCP request counter. Fire-and-forget, errors are logged only."""
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.post(
                    f"{self._base_url}/v1/mcp/track",
                    headers=self._headers(api_key),
                )
            if resp.status_code != 200:
                logger.warning("mcp_track_unexpected_status status=%s", resp.status_code)
        except Exception as exc:
            logger.warning("mcp_track_failed error=%s", exc)

    def track_background(self, api_key: str) -> None:
        """Schedule track() as a background task (non-blocking)."""
        task = asyncio.ensure_future(self.track(api_key))
        self._background.add(task)
        task.add_done_callback(self._background.discard)
