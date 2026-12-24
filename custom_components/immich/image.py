"""Image device for Immich integration."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import logging

from homeassistant.components.image import ImageEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from . import ImmichConfigEntry
from .const import CONF_WATCHED_ALBUMS
from .hub import ImmichHub
from .options import refresh_interval
from .views import person_picture_url

# Random pictures asked for, and so tried, in one refresh before it gives up and the entity keeps the previous one.
_MAX_ATTEMPTS = 3
# Pictures the entity remembers to go back to; only their ids are kept, the picture is downloaded again.
_HISTORY_SIZE = 20

_LOGGER = logging.getLogger(__name__)

# Immich unreachable, refusing or answering something unexpected.
_REFRESH_ERRORS = (HomeAssistantError, KeyError, TypeError, ValueError, AttributeError)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ImmichConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Immich image platform."""

    hub = config_entry.runtime_data.hub
    albums = config_entry.runtime_data.albums
    interval = refresh_interval(config_entry.options)

    # Create entity for random favorite image
    async_add_entities([ImmichImageFavorite(hass, hub, interval)])

    # Create entities for random image from each watched album
    watched_albums = config_entry.options.get(CONF_WATCHED_ALBUMS, [])
    async_add_entities(
        [
            ImmichImageAlbum(
                hass, hub, interval, album_id=album["id"], album_name=album["albumName"]
            )
            for album in albums
            if album["id"] in watched_albums
        ]
    )


class BaseImmichImage(ImageEntity):
    """Base image entity for Immich. Subclasses will define where the random image comes from (e.g. favorite images, by album ID,..)."""

    _attr_has_entity_name = True

    # Home Assistant's polling interval is one per platform, set by the code and not by an entry's options, so
    # the entity runs its own timer for the interval the user chose.
    _attr_should_poll = False

    _current_image_bytes: bytes | None = None

    def __init__(self, hass: HomeAssistant, hub: ImmichHub, interval: timedelta) -> None:
        """Initialize the Immich image entity."""
        super().__init__(hass=hass, verify_ssl=True)
        self.hub = hub
        self._interval = interval
        # One refresh at a time: the timer, the service and image requests all end in the same cached bytes.
        self._refresh_lock = asyncio.Lock()
        # Asset ids in the order they were shown, and which of them is on screen.
        self._history: list[str] = []
        self._position = -1
        self.hass = hass

        self._attr_extra_state_attributes = {}

    async def async_added_to_hass(self) -> None:
        """Start the refresh timer, which stops with the entity (a changed option reloads it), and load the first
        picture, so the entity has one after a restart or reload without waiting for the interval."""
        await super().async_added_to_hass()
        self.async_on_remove(async_track_time_interval(self.hass, self._async_refresh, self._interval))
        # Tied to the entry, so unloading cancels it. Not eager: the entity must be fully added before it writes state.
        self.platform.config_entry.async_create_background_task(
            self.hass, self._refresh(wait=False), name=f"immich first picture {self.unique_id}", eager_start=False
        )

    async def async_next_image(self) -> None:
        """The next_image service: load the next picture now instead of waiting for the timer. When a refresh
        is already running, wait for it and return: it is the next picture too."""
        await self._refresh(wait=True)

    async def async_previous_image(self) -> None:
        """The previous_image service: go back one picture. A running refresh finishes first."""
        async with self._refresh_lock:
            try:
                while self._position > 0:
                    self._position -= 1
                    if await self._show(self._history[self._position]):
                        return
                    # Gone from Immich: forget it and try the one before.
                    del self._history[self._position]
            except _REFRESH_ERRORS as error:
                self._position += 1
                _LOGGER.warning("Could not go back to the previous Immich picture: %r", error)

    async def _async_refresh(self, _now: datetime) -> None:
        """The timer's action: a tick that finds a refresh still running is skipped, not queued."""
        await self._refresh(wait=False)

    async def _refresh(self, wait: bool) -> None:
        """Run one refresh; if one is running already, optionally wait until it is done, and do not start another."""
        if self._refresh_lock.locked():
            if wait:
                async with self._refresh_lock:
                    pass
            return
        async with self._refresh_lock:
            await self._load_and_cache_next_image()

    async def async_image(self) -> bytes | None:
        """Return the current image. If no image is available, load and cache the image."""
        if not self._current_image_bytes:
            await self._refresh(wait=True)

        return self._current_image_bytes

    def _search_criteria(self) -> dict:
        """What Immich's random search filters on."""
        raise NotImplementedError

    async def _random_asset_ids(self) -> list[str]:
        """A few random asset ids from Immich: one request per refresh, the picture list is never fetched."""
        images = await self.hub.random_images(self._search_criteria(), _MAX_ATTEMPTS)
        ids = [image["id"] for image in images if isinstance(image, dict) and image.get("id")]
        # Immich returns at most what was asked for; the cap is kept here too, so it holds whatever the answer.
        return ids[:_MAX_ATTEMPTS]

    async def _load_and_cache_next_image(self) -> None:
        """Show the next image: the one that followed if the user went back, else a new random one. On any
        failure the current image stays."""
        try:
            while self._position + 1 < len(self._history):
                if await self._show(self._history[self._position + 1]):
                    self._position += 1
                    return
                del self._history[self._position + 1]

            asset_ids = await self._random_asset_ids()
            if not asset_ids:
                _LOGGER.debug("No assets are available")
                return

            for asset_id in asset_ids:
                if await self._show(asset_id):
                    self._history = [*self._history, asset_id][-_HISTORY_SIZE:]
                    self._position = len(self._history) - 1
                    return

            _LOGGER.warning("No usable picture among %d random ones; keeping the current one", len(asset_ids))
        except _REFRESH_ERRORS as error:
            # Keep showing the last picture instead of failing the update, the service or the image request.
            _LOGGER.warning("Could not refresh the Immich picture: %r", error)

    async def _show(self, asset_id: str) -> bool:
        """Download a picture and put it on screen; False when it is not one Home Assistant can show."""
        downloaded = await self.hub.download_asset(asset_id)
        if not downloaded:
            return False
        asset_bytes, content_type = downloaded
        await self._set_asset_attributes(asset_id)

        self._current_image_bytes = asset_bytes
        self._attr_content_type = content_type
        self._attr_image_last_updated = dt_util.utcnow()
        self.async_write_ha_state()
        return True

    async def _set_asset_attributes(self, asset_id: str) -> None:
        """The picture's file name, date, metadata, people, albums and place as attributes; the picture shows
        without them."""
        try:
            asset_info = await self.hub.get_asset_info(asset_id) or {}
            if not isinstance(asset_info, dict):
                raise TypeError("asset info is not an object")
        except (HomeAssistantError, TypeError) as error:
            _LOGGER.debug("No metadata for %s: %s", asset_id, error)
            asset_info = {}

        attributes = self._attr_extra_state_attributes
        exif = asset_info.get("exifInfo") if isinstance(asset_info.get("exifInfo"), dict) else {}
        taken = asset_info.get("localDateTime") or ""
        attributes["media_filename"] = asset_info.get("originalFileName") or ""
        attributes["media_exif"] = exif or ""
        attributes["media_localdatetime"] = taken
        attributes["media_favorite"] = bool(asset_info.get("isFavorite"))
        attributes["media_description"] = exif.get("description") or ""
        attributes["media_people"] = self._people(asset_info.get("people"), taken)
        attributes["media_albums"] = await self._album_names(asset_id) if asset_info else []
        # Named latitude and longitude, a map card places the entity on the spot the picture was taken.
        latitude, longitude = exif.get("latitude"), exif.get("longitude")
        if isinstance(latitude, (int, float)) and isinstance(longitude, (int, float)):
            attributes["latitude"], attributes["longitude"] = latitude, longitude
        else:
            attributes.pop("latitude", None)
            attributes.pop("longitude", None)

    def _people(self, people: object, taken: str) -> list[dict]:
        """The named people in the picture, in Immich's order: name, age on the day it was taken, and a signed
        path to their face. Unnamed faces are left out, there is nothing to show for them, and so are people hidden in
        Immich."""
        if not isinstance(people, list):
            return []
        entry_id = self.platform.config_entry.entry_id
        return [
            {
                "name": person["name"],
                "age": age_on(person.get("birthDate"), taken),
                "picture": person_picture_url(self.hass, entry_id, person["id"]),
            }
            for person in people
            if isinstance(person, dict) and person.get("name") and isinstance(person.get("id"), str)
            and not person.get("isHidden")
        ]

    async def _album_names(self, asset_id: str) -> list[str]:
        """The names of the albums the picture is in; none when Immich does not say."""
        try:
            albums = await self.hub.albums_of_asset(asset_id)
        except HomeAssistantError as error:
            _LOGGER.debug("No albums for %s: %s", asset_id, error)
            return []
        return [album["albumName"] for album in albums if isinstance(album, dict) and album.get("albumName")]


def age_on(birth_date: object, taken: str) -> int | None:
    """Whole years between a birth date (YYYY-MM-DD) and the day a picture was taken; None when either is unknown
    or the picture is older than the person."""
    if not isinstance(birth_date, str) or not taken:
        return None
    try:
        born = date.fromisoformat(birth_date[:10])
        day = date.fromisoformat(taken[:10])
    except ValueError:
        return None
    years = day.year - born.year - ((day.month, day.day) < (born.month, born.day))
    return years if years >= 0 else None


class ImmichImageFavorite(BaseImmichImage):
    """Image entity for Immich that displays a random image from the user's favorites."""

    _attr_unique_id = "favorite_image"
    _attr_name = "Immich: Random favorite image"

    def _search_criteria(self) -> dict:
        return {"isFavorite": True}


class ImmichImageAlbum(BaseImmichImage):
    """Image entity for Immich that displays a random image from a specific album."""

    def __init__(
        self, hass: HomeAssistant, hub: ImmichHub, interval: timedelta, album_id: str, album_name: str
    ) -> None:
        """Initialize the Immich image entity."""
        super().__init__(hass, hub, interval)
        self._album_id = album_id
        self._attr_unique_id = album_id
        self._attr_name = f"Immich: {album_name}"

    def _search_criteria(self) -> dict:
        return {"albumIds": [self._album_id]}
