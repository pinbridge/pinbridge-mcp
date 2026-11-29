"""Links into the PinBridge dashboard that open the right workspace.

An organization can have several workspaces, and the web app opens the one picked last
unless a link names one with ``?workspace=<id>``. The server learns its key's workspace
from ``GET /v1/workspaces`` (see ``PinBridgeService.workspace_id``) and adds it to the
links it builds itself. Links that arrive in API error envelopes already carry it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID


def with_workspace(url: str, workspace_id: str | None) -> str:
    """Add ``workspace=<id>`` to a dashboard link, keeping the rest of its query."""
    if not workspace_id:
        return url
    parts = urlsplit(url)
    query = [
        (name, value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
        if name != "workspace"
    ]
    query.append(("workspace", workspace_id))
    return urlunsplit(parts._replace(query=urlencode(query)))


def _workspace_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


def active_workspace_id(payload: Any) -> str | None:
    """The workspace a key works in, read from a ``GET /v1/workspaces`` answer.

    A workspace key has one, marked active. An organization key reaches every workspace of
    its organization and none is active, so links stay without one.
    """
    if not isinstance(payload, Mapping):
        return None
    active = _workspace_id(payload.get("active_workspace_id"))
    if active is not None:
        return active
    workspaces = payload.get("workspaces")
    if not isinstance(workspaces, list):
        return None
    for item in workspaces:
        if isinstance(item, Mapping) and item.get("is_active") is True:
            return _workspace_id(item.get("id"))
    return None
