"""Faces of the people in a picture, served by Home Assistant.

Immich serves a person's face only with the API key, which must not reach a dashboard. Home Assistant fetches the
face with the key and serves it under a path it signs, the same way it hands out its own image entities' pictures.
"""
from __future__ import annotations

from datetime import timedelta
import re

from aiohttp import web

from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.http import HomeAssistantView

from .const import DOMAIN

# A signed path keeps working this long. It is signed when a picture loads, and a picture can stay up for the
# longest refresh interval (a day) or longer when refreshes fail, so it outlives both by a wide margin.
_SIGNATURE_LIFETIME = timedelta(days=7)
# Immich's ids are UUIDs; anything else never reaches Immich.
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_PATH = "/api/immich/{entry_id}/person/{person_id}/thumbnail"


def person_picture_url(hass: HomeAssistant, entry_id: str, person_id: str) -> str:
    """A signed path to a person's face, valid without logging in until the signature expires."""
    return async_sign_path(
        hass, _PATH.format(entry_id=entry_id, person_id=person_id), _SIGNATURE_LIFETIME, use_content_user=True
    )


class PersonThumbnailView(HomeAssistantView):
    """A person's face from the Immich of one config entry."""

    url = _PATH
    name = "api:immich:person_thumbnail"
    # Only a signed path or a logged-in user gets the face.
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, entry_id: str, person_id: str) -> web.Response:
        """The face, or 404 when the entry or person is unknown, 502 when Immich does not answer."""
        if not _UUID.fullmatch(person_id):
            return web.Response(status=404)
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN or getattr(entry, "runtime_data", None) is None:
            return web.Response(status=404)
        try:
            picture = await entry.runtime_data.hub.download_person_thumbnail(person_id)
        except HomeAssistantError:
            return web.Response(status=502)
        if picture is None:
            return web.Response(status=404)
        data, content_type = picture
        # A face rarely changes; the signature already limits who can ask.
        return web.Response(body=data, content_type=content_type, headers={"Cache-Control": "private, max-age=86400"})
