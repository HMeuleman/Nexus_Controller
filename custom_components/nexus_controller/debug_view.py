"""Token-gated download view for the debug snapshot tgz (§10.25).

HA serves files under ``/config/www`` at ``/local/...``, but depending on the install that
path may require an authenticated session (and the frontend does not always make markdown
links in notifications absolute/clickable). This view serves the snapshot tgz without HA
auth, gated by a per-snapshot random token in the query string (rotated on every snapshot,
so old links stop working). Registered once per config entry in ``__init__.py``.
"""

from __future__ import annotations

import hmac
from pathlib import Path

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .const import DOMAIN

SNAPSHOT_TGZ_PARTS = ("www", "nexus_controller_debug", "nexus_controller_debug.tgz")


class NexusDebugSnapshotView(HomeAssistantView):
    """GET /api/nexus_controller/debug_snapshot?token=<per-snapshot token> -> the tgz."""

    url = "/api/nexus_controller/debug_snapshot"
    name = f"api:{DOMAIN}:debug_snapshot"
    requires_auth = False

    def __init__(self, hass: HomeAssistant, coordinator) -> None:
        self.hass = hass
        self.coordinator = coordinator

    async def get(self, request: web.Request) -> web.StreamResponse:
        token = request.query.get("token", "")
        expected = getattr(self.coordinator, "_debug_snapshot_token", None)
        if not expected or not hmac.compare_digest(token, expected):
            return web.Response(status=404, text="not found")
        path = Path(self.hass.config.path(*SNAPSHOT_TGZ_PARTS))
        if not path.is_file():
            return web.Response(status=404, text="no snapshot yet")
        return web.FileResponse(
            path,
            headers={
                "Content-Disposition": 'attachment; filename="nexus_controller_debug.tgz"',
            },
        )
