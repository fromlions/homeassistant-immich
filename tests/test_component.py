"""The Immich hub against a local aiohttp server, and the setup and image entity logic."""
import asyncio
import io
import json
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ha_stubs  # noqa: E402  must come before the component

from custom_components.immich import (  # noqa: E402
    config_flow,
    ImmichData,
    CONFIG_SCHEMA,
    async_setup,
    async_setup_entry,
    hub as hub_module,
    image,
    options,
    views,
)
from custom_components.immich.hub import ApiError, CannotConnect, ImmichHub, normalize_host  # noqa: E402

CONFIG_ENTRY = ha_stubs.ConfigEntry
KEY = "secret"
ASSET = "11111111-1111-4111-8111-111111111111"


def encoded(kind, mode, size):
    data = io.BytesIO()
    Image.new(mode, size, 128 if mode == "L" else (200, 90, 40, 255)[: len(mode)]).save(data, kind)
    return data.getvalue()


class FakeImmich:
    """Records requests and answers like Immich v3, with a few switches for the failure cases."""

    def __init__(self, prefix=""):
        self.prefix = prefix
        self.requests = []
        self.auth_status = True
        self.random_assets = [{"id": "a", "type": "IMAGE"}, {"id": "b", "type": "IMAGE"}]
        self.original = (200, b"jpeg-bytes", "image/jpeg")
        self.delay = 0
        self.validate_status = 200

    def app(self):
        app = web.Application()
        p = self.prefix
        app.router.add_post(p + "/api/auth/validateToken", self.validate)
        app.router.add_post(p + "/api/search/random", self.search)
        app.router.add_get(p + "/api/assets/{id}/thumbnail", self.download)
        app.router.add_get(p + "/api/albums", self.albums)
        app.router.add_get(p + "/api/people/{id}/thumbnail", self.face)
        return app

    async def validate(self, request):
        self.requests.append(("validate", request.headers.get("x-api-key")))
        await asyncio.sleep(self.delay)
        if self.validate_status != 200:
            return web.Response(status=self.validate_status, text="<html>proxy</html>", content_type="text/html")
        return web.json_response({"authStatus": self.auth_status})

    async def search(self, request):
        body = await request.json()
        self.requests.append(("search", body))
        return web.json_response(self.random_assets)

    async def download(self, request):
        self.requests.append(("thumbnail", request.query.get("size")))
        status, data, content_type = self.original
        return web.Response(status=status, body=data, content_type=content_type)

    async def albums(self, request):
        if request.query.get("assetId"):
            self.requests.append(("albums of", request.query["assetId"]))
            return web.json_response([{"id": "x", "albumName": "Carnaval"}])
        return web.Response(text="<html>proxy error</html>", content_type="text/html")

    async def face(self, request):
        self.requests.append(("face", request.match_info["id"]))
        return web.Response(body=b"face", content_type="image/jpeg")


class HubTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeImmich()
        await self.start(self.fake)

    async def start(self, fake):
        self.server = TestServer(fake.app())
        await self.server.start_server()
        ha_stubs.SESSION = aiohttp.ClientSession()
        self.host = str(self.server.make_url(fake.prefix or ""))
        self.hub = ImmichHub(object(), self.host, KEY)

    async def asyncTearDown(self):
        await ha_stubs.SESSION.close()
        await self.server.close()

    async def test_authenticate_sends_the_key_and_reads_auth_status(self):
        self.assertTrue(await self.hub.authenticate())
        self.assertEqual(("validate", KEY), self.fake.requests[0])
        self.fake.auth_status = False
        self.assertFalse(await self.hub.authenticate())

    async def test_a_wrong_key_is_false_but_a_server_error_is_cannot_connect(self):
        self.fake.validate_status = 401
        self.assertFalse(await self.hub.authenticate())
        self.fake.validate_status = 403
        self.assertFalse(await self.hub.authenticate())
        for status in (500, 502, 503):  # a reverse proxy that is still starting must be retried, not reauthenticated
            self.fake.validate_status = status
            with self.assertRaises(CannotConnect):
                await self.hub.authenticate()

    async def test_a_200_that_is_not_json_is_cannot_connect(self):
        async def html(request):
            return web.Response(text="<html>welcome</html>", content_type="text/html")
        await ha_stubs.SESSION.close()
        await self.server.close()
        app = web.Application()
        app.router.add_post("/api/auth/validateToken", html)
        self.server = TestServer(app)
        await self.server.start_server()
        ha_stubs.SESSION = aiohttp.ClientSession()
        with self.assertRaises(CannotConnect):
            await ImmichHub(object(), str(self.server.make_url("")), KEY).authenticate()

    async def test_random_search_sends_typed_json_and_asks_for_few_images_without_exif(self):
        images = await self.hub.random_images({"isFavorite": True}, 3)
        self.assertEqual(["a", "b"], [i["id"] for i in images])
        self.assertEqual(1, len(self.fake.requests))  # one request: the library is never listed
        body = self.fake.requests[0][1]
        self.assertIs(True, body["isFavorite"])  # a real boolean: Immich v3 refuses the string "true"
        self.assertEqual({"size": 3, "type": "IMAGE", "withExif": False}, {k: body[k] for k in ("size", "type", "withExif")})

    async def test_random_search_sends_the_album_id_as_a_list_and_drops_other_types(self):
        self.fake.random_assets = [{"id": "a", "type": "IMAGE"}, {"id": "v", "type": "VIDEO"}]
        images = await self.hub.random_images({"albumIds": ["album-1"]}, 3)
        self.assertEqual(["album-1"], self.fake.requests[0][1]["albumIds"])
        self.assertEqual(["a"], [i["id"] for i in images])

    async def test_random_search_skips_items_that_are_not_images_with_an_id(self):
        self.fake.random_assets = [{"type": "IMAGE"}, "junk", None, {"id": 5, "type": "IMAGE"}, {"id": "ok", "type": "IMAGE"}]
        self.assertEqual(["ok"], [i["id"] for i in await self.hub.random_images({}, 3)])

    async def test_random_search_with_no_match_is_an_empty_list_and_a_non_list_is_an_api_error(self):
        self.fake.random_assets = []
        self.assertEqual([], await self.hub.random_images({}, 3))
        self.fake.random_assets = {"assets": {}}
        with self.assertRaises(ApiError):
            await self.hub.random_images({}, 3)

    async def test_a_path_prefix_of_a_reverse_proxy_is_kept(self):
        await ha_stubs.SESSION.close()
        await self.server.close()
        self.fake = FakeImmich(prefix="/immich")
        await self.start(self.fake)
        self.assertTrue(await self.hub.authenticate())
        self.hub = ImmichHub(object(), self.host + "/", KEY)  # a trailing slash does not double up
        self.assertTrue(await self.hub.authenticate())

    async def test_download_returns_the_preview_and_none_for_refusals_and_unsupported_types(self):
        # A Nest Hub showed nothing for Immich's 1440 x 3200 preview of a tall phone photo.
        for kind, mode, size, shown in (
            ("JPEG", "RGB", (1440, 3200), (864, 1920)),
            ("JPEG", "L", (3360, 1440), (1920, 823)),
            ("WEBP", "RGB", (1920, 1440), (1920, 1440)),  # Immich can be set to WebP previews
            ("PNG", "RGBA", (300, 200), (300, 200)),
        ):
            with self.subTest(kind=kind, size=size):
                self.fake.original = (200, encoded(kind, mode, size), f"image/{kind.lower()}")
                data, content_type = await self.hub.download_asset(ASSET)
                self.assertEqual("image/jpeg", content_type)
                self.assertIn(b"\xff\xc0", data)  # the marker of a baseline JPEG
                with Image.open(io.BytesIO(data)) as picture:
                    self.assertEqual(("JPEG", "RGB", shown), (picture.format, picture.mode, picture.size))
        self.assertEqual(("thumbnail", "preview"), self.fake.requests[-1])  # not the original, which can be huge
        self.fake.original = (200, encoded("JPEG", "RGB", (400, 300))[:200], "image/jpeg")  # cut off
        self.assertIsNone(await self.hub.download_asset(ASSET))
        self.fake.original = (404, b"", "application/json")
        self.assertIsNone(await self.hub.download_asset(ASSET))
        self.fake.original = (200, b"heic", "image/heic")
        self.assertIsNone(await self.hub.download_asset(ASSET))

    async def test_faces_and_the_albums_of_an_asset_come_from_immich(self):
        self.assertEqual((b"face", "image/jpeg"), await self.hub.download_person_thumbnail(ASSET))
        self.assertEqual(("face", ASSET), self.fake.requests[-1])
        self.assertEqual([{"id": "x", "albumName": "Carnaval"}], await self.hub.albums_of_asset(ASSET))
        self.assertEqual(("albums of", ASSET), self.fake.requests[-1])

    async def test_a_non_json_answer_is_an_api_error(self):
        with self.assertRaises(ApiError):
            await self.hub.list_all_albums()

    async def test_a_server_that_is_down_is_cannot_connect(self):
        down = ImmichHub(object(), "http://127.0.0.1:9", KEY)
        with self.assertRaises(CannotConnect):
            await down.authenticate()

    async def test_a_timeout_is_cannot_connect(self):
        self.fake.delay = 1
        with mock.patch.object(hub_module, "_TIMEOUT", aiohttp.ClientTimeout(total=0.1)):
            with self.assertRaises(CannotConnect):
                await self.hub.authenticate()


class HostAndManifestTest(unittest.TestCase):
    def test_a_host_gets_a_scheme_and_loses_the_trailing_slash(self):
        for given, expected in (("immich.local:2283", "http://immich.local:2283"), (" http://192.168.1.5:2283/ ", "http://192.168.1.5:2283"),
                                ("https://photos.example.com/immich/", "https://photos.example.com/immich")):
            self.assertEqual(expected, normalize_host(given), given)

    def test_the_manifest_has_no_requirements_and_points_at_this_repository(self):
        manifest = json.loads((Path(__file__).resolve().parents[1] / "custom_components" / "immich" / "manifest.json").read_text())
        self.assertEqual([], manifest["requirements"])
        self.assertIn("fromlions/homeassistant-immich", manifest["documentation"])
        self.assertEqual("local_polling", manifest["iot_class"])
        self.assertRegex(manifest["version"], r"^\d+\.\d+\.\d+$")


class OptionsTest(unittest.TestCase):
    def test_nothing_set_gives_the_defaults(self):
        self.assertEqual(5, options.refresh_minutes({}))
        self.assertEqual(timedelta(minutes=5), options.refresh_interval({"watched_albums": []}))

    def test_set_values_are_used(self):
        self.assertEqual(timedelta(minutes=30), options.refresh_interval({"refresh_interval": 30}))
        self.assertEqual(30, options.refresh_minutes({"refresh_interval": 30.0}))  # a number selector gives floats

    def test_values_outside_the_allowed_range_or_kind_fall_back_or_clamp(self):
        self.assertEqual(1, options.refresh_minutes({"refresh_interval": 0}))
        self.assertEqual(1440, options.refresh_minutes({"refresh_interval": 100000}))
        self.assertEqual(5, options.refresh_minutes({"refresh_interval": "soon"}))
        self.assertEqual(5, options.refresh_minutes({"refresh_interval": None}))


class OptionsFlowTest(unittest.IsolatedAsyncioTestCase):
    ALBUMS = [{"id": "x", "albumName": "Holidays"}, {"id": "y", "albumName": "Work"}]

    async def form(self, options, albums=None):
        flow = config_flow.OptionsFlowHandler()
        flow.hass = object()
        flow.config_entry = CONFIG_ENTRY(data={"host": "http://immich", "api_key": KEY}, options=options)
        with mock.patch("custom_components.immich.ImmichHub.authenticate", return_value=True),                 mock.patch("custom_components.immich.ImmichHub.list_all_albums", return_value=albums or self.ALBUMS):
            return flow, await flow.async_step_init()

    async def test_an_entry_with_only_watched_albums_gets_the_defaults(self):
        _flow, result = await self.form({"watched_albums": ["y"]})
        self.assertEqual("form", result["type"])
        saved = result["data_schema"]({})
        self.assertEqual({"watched_albums": ["y"], "refresh_interval": 5}, saved)
        self.assertIsInstance(saved["refresh_interval"], int)

    async def test_an_entry_without_options_gets_no_albums_and_five_minutes(self):
        _flow, result = await self.form({})
        self.assertEqual({"watched_albums": [], "refresh_interval": 5}, result["data_schema"]({}))

    async def test_stored_values_are_the_defaults_and_albums_that_are_gone_are_dropped(self):
        _flow, result = await self.form({"watched_albums": ["x", "gone"], "refresh_interval": 30})
        self.assertEqual({"watched_albums": ["x"], "refresh_interval": 30}, result["data_schema"]({}))

    async def test_a_stored_interval_outside_the_range_is_shown_clamped(self):
        _flow, result = await self.form({"refresh_interval": 100000})
        self.assertEqual(1440, result["data_schema"]({})["refresh_interval"])
        _flow, result = await self.form({"refresh_interval": 0})
        self.assertEqual(1, result["data_schema"]({})["refresh_interval"])

    async def test_the_form_accepts_one_to_1440_minutes_as_whole_numbers_and_refuses_the_rest(self):
        import voluptuous
        _flow, result = await self.form({})
        schema = result["data_schema"]
        for accepted in (1, 5.0, 1440):
            saved = schema({"watched_albums": [], "refresh_interval": accepted})
            self.assertEqual(int(accepted), saved["refresh_interval"])
            self.assertIsInstance(saved["refresh_interval"], int)
        for refused in (0, 1441, -3, "soon"):
            with self.assertRaises(voluptuous.Invalid):
                schema({"watched_albums": [], "refresh_interval": refused})
        with self.assertRaises(voluptuous.Invalid):
            schema({"watched_albums": ["unknown"]})

    async def test_submitting_stores_the_input_as_the_options(self):
        flow, _result = await self.form({})
        result = await flow.async_step_init({"watched_albums": ["x"], "refresh_interval": 20})
        self.assertEqual({"watched_albums": ["x"], "refresh_interval": 20}, result["data"])

    async def test_a_refused_key_or_unreachable_immich_aborts_the_form(self):
        flow = config_flow.OptionsFlowHandler()
        flow.hass = object()
        flow.config_entry = CONFIG_ENTRY(data={"host": "http://immich", "api_key": KEY})
        with mock.patch("custom_components.immich.ImmichHub.authenticate", return_value=False):
            self.assertEqual("invalid_auth", (await flow.async_step_init())["reason"])
        with mock.patch("custom_components.immich.ImmichHub.authenticate", side_effect=CannotConnect("down")):
            self.assertEqual("cannot_connect", (await flow.async_step_init())["reason"])


class StringsTest(unittest.TestCase):
    root = Path(__file__).resolve().parents[1] / "custom_components" / "immich"

    def test_strings_and_english_translation_agree_on_options_and_services(self):
        strings = json.loads((self.root / "strings.json").read_text(encoding="utf8"))
        english = json.loads((self.root / "translations" / "en.json").read_text(encoding="utf8"))
        for key in ("watched_albums", "refresh_interval"):
            self.assertIn(key, strings["options"]["step"]["init"]["data"])
        self.assertEqual(strings["options"]["step"]["init"], english["options"]["step"]["init"])
        self.assertEqual(strings["services"], english["services"])

    def test_the_service_is_described_in_services_yaml(self):
        self.assertRegex((self.root / "services.yaml").read_text(encoding="utf8"), r"(?m)^next_image:")


class SetupTest(unittest.IsolatedAsyncioTestCase):
    def entry(self):
        return CONFIG_ENTRY(data={"host": "http://immich", "api_key": KEY})

    def hass(self):
        hass = mock.Mock()
        hass.config_entries.async_forward_entry_setups = mock.AsyncMock()
        return hass

    async def test_immich_down_at_startup_is_retried_not_failed(self):
        with mock.patch("custom_components.immich.ImmichHub.authenticate", side_effect=CannotConnect("down")):
            with self.assertRaises(ha_stubs.ConfigEntryNotReady):
                await async_setup_entry(self.hass(), self.entry())

    async def test_an_album_list_that_fails_is_retried_by_setup_not_by_the_platform(self):
        # Home Assistant retries a ConfigEntryNotReady from async_setup_entry; from a forwarded platform it does not.
        for error in (CannotConnect("down"), ApiError()):
            with mock.patch("custom_components.immich.ImmichHub.authenticate", return_value=True),                     mock.patch("custom_components.immich.ImmichHub.list_all_albums", side_effect=error):
                with self.assertRaises(ha_stubs.ConfigEntryNotReady):
                    await async_setup_entry(self.hass(), self.entry())

    async def test_a_refused_key_starts_reauthentication(self):
        with mock.patch("custom_components.immich.ImmichHub.authenticate", return_value=False):
            with self.assertRaises(ha_stubs.ConfigEntryAuthFailed):
                await async_setup_entry(self.hass(), self.entry())

    async def test_a_good_key_stores_the_hub_and_albums_and_sets_up_the_platform(self):
        hass, entry = self.hass(), self.entry()
        albums = [{"id": "x", "albumName": "Holidays"}]
        with mock.patch("custom_components.immich.ImmichHub.authenticate", return_value=True),                 mock.patch("custom_components.immich.ImmichHub.list_all_albums", return_value=albums):
            self.assertTrue(await async_setup_entry(hass, entry))
        self.assertIsInstance(entry.runtime_data, ImmichData)
        self.assertIsInstance(entry.runtime_data.hub, ImmichHub)
        self.assertEqual(albums, entry.runtime_data.albums)
        self.assertEqual(1, len(entry.listeners))  # options changes reload the entry
        hass.config_entries.async_forward_entry_setups.assert_awaited_once()

    async def test_the_service_is_registered_by_async_setup_not_by_the_entry(self):
        ha_stubs.SERVICES.clear()
        self.assertTrue(await async_setup(self.hass(), {}))
        services = [
            ("immich", "next_image", "image", None, "async_next_image"),
            ("immich", "previous_image", "image", None, "async_previous_image"),
        ]
        self.assertEqual(services, ha_stubs.SERVICES)
        self.assertEqual(("schema", "immich"), CONFIG_SCHEMA)
        # Setting an entry up, or failing to, registers nothing more or less.
        with mock.patch("custom_components.immich.ImmichHub.authenticate", side_effect=CannotConnect("down")):
            with self.assertRaises(ha_stubs.ConfigEntryNotReady):
                await async_setup_entry(self.hass(), self.entry())
        self.assertEqual(services, ha_stubs.SERVICES)

    async def test_the_platform_hands_the_chosen_interval_to_every_entity(self):
        albums = [{"id": "x", "albumName": "Holidays"}]
        entry = CONFIG_ENTRY(options={"watched_albums": ["x"], "refresh_interval": 15})
        entry.runtime_data = ImmichData(FakeHub(), albums)
        added = []
        await image.async_setup_entry(object(), entry, added.extend)
        self.assertEqual([timedelta(minutes=15)] * 2, [e._interval for e in added])
        self.assertTrue(callable(image.BaseImmichImage.async_next_image))

    async def test_names_and_unique_ids_stay_what_dashboards_are_bound_to(self):
        favorite = image.ImmichImageFavorite(object(), FakeHub(), timedelta(minutes=5))
        album = image.ImmichImageAlbum(object(), FakeHub(), timedelta(minutes=5), "album-id", "Screen saver")
        self.assertEqual(("favorite_image", "Immich: Random favorite image"), (favorite._attr_unique_id, favorite._attr_name))
        self.assertEqual(("album-id", "Immich: Screen saver"), (album._attr_unique_id, album._attr_name))
        self.assertFalse(hasattr(favorite, "_attr_device_info"))

    async def test_the_image_platform_creates_the_favorite_and_the_watched_albums(self):
        albums = [{"id": "x", "albumName": "Holidays"}, {"id": "y", "albumName": "Work"}]
        entry = CONFIG_ENTRY(options={"watched_albums": ["y"]})
        entry.runtime_data = ImmichData(FakeHub(), albums)
        added = []
        await image.async_setup_entry(object(), entry, added.extend)
        self.assertEqual(["Immich: Random favorite image", "Immich: Work"], [e._attr_name for e in added])


class FakeHub:
    def __init__(self, ids=("a",), downloads=((b"img", "image/jpeg"),), info=None, error=None):
        self.ids, self.downloads, self.info, self.error = list(ids), list(downloads), info, error
        self.download_calls = 0
        self.random_calls = []

    async def random_images(self, criteria, count):
        self.random_calls.append((criteria, count))
        if self.error:
            raise self.error
        return [{"id": i} for i in self.ids]  # no slicing: the entity itself must cap the attempts

    async def download_asset(self, asset_id):
        if self.error:
            raise self.error
        self.download_calls += 1
        return self.downloads[min(self.download_calls, len(self.downloads)) - 1]

    async def get_asset_info(self, asset_id):
        if self.info is None:
            raise ApiError()
        return self.info

    albums = ({"id": "x", "albumName": "Carnaval"}, {"id": "y"})

    async def albums_of_asset(self, asset_id):
        if self.albums is None:
            raise ApiError()
        return list(self.albums)


class ImageEntityTest(unittest.IsolatedAsyncioTestCase):
    def entity(self, hub):
        return image.ImmichImageFavorite(object(), hub, timedelta(minutes=5))

    async def test_a_picture_is_shown_with_its_metadata(self):
        entity = self.entity(FakeHub(info={"originalFileName": "cat.jpg", "localDateTime": "2026-01-01"},
                                     downloads=((b"img", "image/webp"),)))
        self.assertEqual(b"img", await entity.async_image())
        self.assertEqual("image/webp", entity._attr_content_type)  # served as what Immich sent
        self.assertEqual("cat.jpg", entity._attr_extra_state_attributes["media_filename"])
        self.assertIsNotNone(entity._attr_image_last_updated.tzinfo)

    async def test_missing_metadata_does_not_lose_the_picture(self):
        entity = self.entity(FakeHub(info=None))
        self.assertEqual(b"img", await entity.async_image())
        self.assertEqual("", entity._attr_extra_state_attributes["media_filename"])

    async def test_unusable_pictures_stop_after_the_attempt_cap_and_keep_the_previous_one(self):
        hub = FakeHub(ids=tuple("abcdefgh"), downloads=((b"first", "image/jpeg"), None), info={})
        entity = self.entity(hub)
        await entity._async_refresh(None)
        self.assertEqual(b"first", entity._current_image_bytes)
        hub.download_calls = 1
        await entity._async_refresh(None)
        self.assertEqual(b"first", entity._current_image_bytes)
        self.assertEqual(1 + image._MAX_ATTEMPTS, hub.download_calls)  # eight ids on offer, three tried

    async def test_an_unreachable_immich_keeps_the_previous_picture(self):
        hub = FakeHub(info={})
        entity = self.entity(hub)
        await entity._async_refresh(None)
        hub.error = CannotConnect("down")
        await entity._async_refresh(None)  # no exception
        self.assertEqual(b"img", entity._current_image_bytes)

    async def test_nothing_matching_keeps_the_entity_empty_and_asks_again_next_time(self):
        hub = FakeHub(ids=())
        entity = self.entity(hub)
        await entity._async_refresh(None)
        await entity._async_refresh(None)
        self.assertEqual(2, len(hub.random_calls))
        self.assertIsNone(entity._current_image_bytes)
        self.assertEqual(0, hub.download_calls)

    async def test_every_refresh_asks_immich_for_new_random_pictures(self):
        hub = FakeHub(ids=("a", "b", "c", "d"), info={})
        entity = self.entity(hub)
        await entity._async_refresh(None)
        await entity._async_refresh(None)
        self.assertEqual([({"isFavorite": True}, image._MAX_ATTEMPTS)] * 2, hub.random_calls)

    async def test_the_timer_runs_at_the_interval_loads_a_picture_and_stops_with_the_entity(self):
        hub = FakeHub(info={})
        entity = image.ImmichImageFavorite(object(), hub, timedelta(minutes=7))
        ha_stubs.TIMERS.clear()
        await entity.async_added_to_hass()
        ha_stubs.TASKS.pop()[0].close()
        (timer,) = ha_stubs.TIMERS
        self.assertEqual(timedelta(minutes=7), timer["interval"])
        self.assertFalse(entity._attr_should_poll)  # Home Assistant's own polling would add a second schedule
        await timer["action"](None)
        self.assertEqual(b"img", entity._current_image_bytes)
        for remove in entity.on_remove:
            remove()
        self.assertTrue(timer["cancelled"])

    async def test_next_image_loads_a_new_picture_now_and_a_failure_keeps_the_old_one(self):
        hub = FakeHub(downloads=((b"one", "image/jpeg"), (b"two", "image/jpeg")), info={})
        entity = self.entity(hub)
        await entity.async_next_image()
        self.assertEqual(b"one", entity._current_image_bytes)
        await entity.async_next_image()
        self.assertEqual(b"two", entity._current_image_bytes)
        hub.error = CannotConnect("down")
        await entity.async_next_image()  # no exception
        self.assertEqual(b"two", entity._current_image_bytes)

    async def test_previous_image_goes_back_and_next_image_forward_again_before_a_new_one(self):
        hub = FakeHub(info={})
        gone = set()

        async def download(asset_id):
            if hub.error:
                raise hub.error
            return None if asset_id in gone else (asset_id.encode(), "image/jpeg")

        hub.download_asset = download
        entity = self.entity(hub)
        await entity.async_previous_image()  # nothing shown yet
        self.assertIsNone(entity._current_image_bytes)

        async def step(action, expected):
            await action()
            self.assertEqual(expected, entity._current_image_bytes)

        for name in ("a", "b", "c", "d"):
            hub.ids = [name]
            await step(entity.async_next_image, name.encode())
        hub.ids = ["e"]
        await step(entity.async_previous_image, b"c")
        hub.error = CannotConnect("down")
        await step(entity.async_previous_image, b"c")
        hub.error = None
        gone.add("b")
        await step(entity.async_previous_image, b"a")
        await step(entity.async_previous_image, b"a")  # the oldest one stays
        for expected in (b"c", b"d", b"e"):
            await step(entity.async_next_image, expected)

    async def test_the_first_picture_loads_in_the_background_when_the_entity_is_added(self):
        hub = FakeHub(info={})
        entity = self.entity(hub)
        ha_stubs.TASKS.clear()
        await entity.async_added_to_hass()
        ((target, name, eager_start),) = ha_stubs.TASKS
        self.assertFalse(eager_start)  # the entity must be added before it writes state
        self.assertIsNone(entity._current_image_bytes)
        await target
        self.assertEqual(b"img", entity._current_image_bytes)

    async def test_a_tick_during_a_running_refresh_is_skipped_and_the_service_waits_for_it(self):
        release = asyncio.Event()
        hub = FakeHub(info={})
        real = hub.random_images

        async def blocked(criteria, count):
            await release.wait()
            return await real(criteria, count)

        hub.random_images = blocked
        entity = self.entity(hub)
        ha_stubs.TIMERS.clear()
        await entity.async_added_to_hass()
        ha_stubs.TASKS.pop()[0].close()
        (timer,) = ha_stubs.TIMERS
        running = asyncio.create_task(ha_stubs.fire(timer))
        await asyncio.sleep(0)
        await ha_stubs.fire(timer)  # returns at once: skipped, not queued
        self.assertFalse(running.done())
        service = asyncio.create_task(entity.async_next_image())
        image_request = asyncio.create_task(entity.async_image())
        await asyncio.sleep(0)
        self.assertFalse(service.done())
        self.assertFalse(image_request.done())
        release.set()
        await asyncio.gather(running, service)
        self.assertEqual(b"img", await image_request)
        self.assertEqual(1, hub.download_calls)  # one refresh served all four callers

    async def test_the_next_tick_after_a_finished_refresh_runs_again(self):
        hub = FakeHub(info={})
        entity = self.entity(hub)
        ha_stubs.TIMERS.clear()
        await entity.async_added_to_hass()
        ha_stubs.TASKS.pop()[0].close()
        (timer,) = ha_stubs.TIMERS
        await ha_stubs.fire(timer)
        await ha_stubs.fire(timer)
        self.assertEqual(2, hub.download_calls)

    async def test_malformed_search_results_are_skipped_and_do_not_escape(self):
        entity = self.entity(FakeHub(info=[1, 2]))
        entity.hub.random_images = mock.AsyncMock(return_value=[{"type": "IMAGE"}, "junk", None, {"id": "a"}])
        await entity.async_next_image()
        self.assertEqual(b"img", entity._current_image_bytes)
        self.assertEqual("", entity._attr_extra_state_attributes["media_filename"])  # metadata that is no object
        broken = self.entity(FakeHub())
        broken.hub.random_images = mock.AsyncMock(return_value=[{"type": "IMAGE"}, 5])
        self.assertIsNone(await broken.async_image())  # no exception
        broken.hub.random_images = mock.AsyncMock(return_value=7)
        await broken.async_next_image()  # a non-iterable answer is caught too
        self.assertIsNone(broken._current_image_bytes)

    async def test_an_album_entity_filters_on_its_album(self):
        hub = FakeHub(info={})
        await image.ImmichImageAlbum(object(), hub, timedelta(minutes=5), "album-1", "Holidays")._async_refresh(None)
        self.assertEqual([({"albumIds": ["album-1"]}, image._MAX_ATTEMPTS)], hub.random_calls)



PERSON = "22222222-2222-4222-8222-222222222222"


class PeopleAndPlaceTest(unittest.IsolatedAsyncioTestCase):
    async def test_named_people_albums_and_place_become_attributes(self):
        info = {
            "originalFileName": "carnaval.jpg", "localDateTime": "2026-02-14T22:25:37.451Z", "isFavorite": True,
            "exifInfo": {"description": "Optocht", "latitude": 51.19, "longitude": 5.98},
            "people": [
                {"id": PERSON, "name": "Ramon", "birthDate": "1994-11-23"},
                {"id": ASSET, "name": "", "birthDate": None},  # an unnamed face
                {"id": ASSET, "name": "Gijs", "birthDate": None},
                {"id": ASSET, "name": "Hidden", "birthDate": None, "isHidden": True},
            ],
        }
        entity = image.ImmichImageFavorite(object(), FakeHub(info=info), timedelta(minutes=5))
        await entity.async_image()
        attributes = entity._attr_extra_state_attributes
        self.assertEqual(
            [{"name": "Ramon", "age": 31, "picture": f"/api/immich/entry/person/{PERSON}/thumbnail?authSig=signed"},
             {"name": "Gijs", "age": None, "picture": f"/api/immich/entry/person/{ASSET}/thumbnail?authSig=signed"}],
            attributes["media_people"])
        self.assertEqual(["Carnaval"], attributes["media_albums"])
        self.assertEqual((True, "Optocht", 51.19, 5.98), (attributes["media_favorite"], attributes["media_description"],
                                                         attributes["latitude"], attributes["longitude"]))
        # A signed path, not the API key: the content user signs it, and it expires.
        self.assertEqual(True, ha_stubs.SIGNED[-1][2])

    async def test_a_picture_without_place_or_albums_drops_the_old_ones(self):
        hub = FakeHub(info={"exifInfo": {"latitude": 1.0, "longitude": 2.0}})
        entity = image.ImmichImageFavorite(object(), hub, timedelta(minutes=5))
        await entity.async_image()
        hub.info, hub.albums = {"exifInfo": {}}, None
        await entity.async_next_image()
        attributes = entity._attr_extra_state_attributes
        self.assertNotIn("latitude", attributes)
        self.assertEqual(([], []), (attributes["media_people"], attributes["media_albums"]))

    def test_age_on_the_day_the_picture_was_taken(self):
        for born, taken, age in [
            ("1994-11-23", "2026-02-14T22:25:37.451Z", 31),
            ("1994-02-14", "2026-02-14T00:00:00Z", 32),   # the birthday itself counts
            ("1994-02-15", "2026-02-14T00:00:00Z", 31),
            ("2030-01-01", "2026-02-14T00:00:00Z", None),  # picture older than the person
            (None, "2026-02-14T00:00:00Z", None),
            ("1994-11-23", "", None),
            ("not a date", "2026-02-14", None),
        ]:
            self.assertEqual(age, image.age_on(born, taken), (born, taken))


class PersonThumbnailViewTest(unittest.IsolatedAsyncioTestCase):
    def view(self, entry):
        hass = mock.Mock()
        hass.config_entries.async_get_entry = lambda entry_id: entry if entry_id == "entry" else None
        return views.PersonThumbnailView(hass)

    def entry(self, hub):
        entry = mock.Mock(domain="immich")
        entry.runtime_data = ImmichData(hub, [])
        return entry

    async def test_a_face_is_served_only_for_a_known_entry_and_a_real_person_id(self):
        hub = mock.Mock()
        hub.download_person_thumbnail = mock.AsyncMock(return_value=(b"face", "image/jpeg"))
        view = self.view(self.entry(hub))
        self.assertTrue(view.requires_auth)  # a signed path or a logged-in user only
        response = await view.get(None, "entry", PERSON)
        self.assertEqual((200, b"face", "image/jpeg"), (response.status, response.body, response.content_type))
        self.assertEqual(404, (await view.get(None, "other", PERSON)).status)
        self.assertEqual(404, (await view.get(None, "entry", "../../api/users/me")).status)
        hub.download_person_thumbnail.assert_awaited_once_with(PERSON)  # nothing else reached Immich

    async def test_immich_refusing_or_unreachable_is_404_or_502(self):
        hub = mock.Mock()
        hub.download_person_thumbnail = mock.AsyncMock(return_value=None)
        self.assertEqual(404, (await self.view(self.entry(hub)).get(None, "entry", PERSON)).status)
        hub.download_person_thumbnail = mock.AsyncMock(side_effect=CannotConnect("down"))
        self.assertEqual(502, (await self.view(self.entry(hub)).get(None, "entry", PERSON)).status)

if __name__ == "__main__":
    unittest.main()
