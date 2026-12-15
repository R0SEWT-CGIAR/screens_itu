import asyncio
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from quiosco.cast_manager import (
    BACKDROP_APP_ID,
    CastManager,
    DASHCAST_APP_ID,
    DEFAULT_MEDIA_RECEIVER_APP_ID,
    DASHCAST_LAUNCH_GRACE_SECONDS,
    DISPLAY_HEARTBEAT_TIMEOUT_SECONDS,
    FALLBACK_AFTER_FAILURES,
    FALLBACK_DASHCAST_RETRY_SECONDS,
)


class FakeMediaController:
    def __init__(self):
        self.played = []

    def play_media(self, url, content_type):
        self.played.append((url, content_type))

    def block_until_active(self, timeout=None):
        return None


class FakeChromecast:
    def __init__(self, app_id=DASHCAST_APP_ID, is_connected=True):
        self._app_id = app_id
        self.socket_client = SimpleNamespace(is_connected=is_connected)
        self.media_controller = FakeMediaController()
        self.disconnected = False
        self.disconnect_calls = 0
        self.quit_calls = 0
        self.status = SimpleNamespace(
            display_name=None, status_text=None, session_id=None
        )

    @property
    def app_id(self):
        return self._app_id

    def quit_app(self):
        self.quit_calls += 1
        self._app_id = BACKDROP_APP_ID

    def wait(self, timeout=None):
        return None

    def disconnect(self, timeout=None):
        self.disconnected = True
        self.disconnect_calls += 1


class FailingWaitChromecast(FakeChromecast):
    def wait(self, timeout=None):
        raise TimeoutError("wait expired")


class FakeDiscoveryBrowser:
    def __init__(self):
        self.stop_calls = 0

    def stop_discovery(self):
        self.stop_calls += 1


def write_config(config_path: Path) -> None:
    config_path.write_text(
        json.dumps(
            {
                "chromecasts": [
                    {
                        "id": "cc1",
                        "name": "Test Chromecast",
                        "host": "127.0.0.1",
                        "port": 8009,
                        "uuid": "00000000-0000-0000-0000-000000000001",
                    }
                ],
                "links": [
                    {"url": "https://example.com/a", "label": "A"},
                    {"url": "https://example.com/b", "label": "B"},
                ],
                "default_interval_seconds": 30,
            }
        ),
        encoding="utf-8",
    )


class CastManagerRuntimeStateTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.config_path = Path(self.tmpdir.name) / "config.json"
        write_config(self.config_path)
        self.state_path = Path(self.tmpdir.name) / "data" / "runtime-state.json"

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_runtime_state_overrides_config_host(self):
        self.state_path.parent.mkdir(parents=True)
        self.state_path.write_text(
            json.dumps({"chromecasts": {"cc1": {"host": "10.0.0.9", "port": 8010}}}),
            encoding="utf-8",
        )

        manager = CastManager(config_path=str(self.config_path), proxy_base="http://testserver")

        self.assertEqual(manager.states["cc1"].host, "10.0.0.9")
        self.assertEqual(manager.states["cc1"].port, 8010)

    def test_persist_host_update_writes_runtime_state_not_config(self):
        manager = CastManager(config_path=str(self.config_path), proxy_base="http://testserver")
        config_before = self.config_path.read_text(encoding="utf-8")

        state = manager.states["cc1"]
        state.host = "10.0.0.7"
        state.port = 8009
        manager._persist_host_update(state)

        self.assertEqual(self.config_path.read_text(encoding="utf-8"), config_before)
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["chromecasts"]["cc1"], {"host": "10.0.0.7", "port": 8009})

    def test_corrupt_runtime_state_is_ignored(self):
        self.state_path.parent.mkdir(parents=True)
        self.state_path.write_text("{not json", encoding="utf-8")

        manager = CastManager(config_path=str(self.config_path), proxy_base="http://testserver")

        self.assertEqual(manager.states["cc1"].host, "127.0.0.1")


class CastManagerConnectionTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        config_path = Path(self.tmpdir.name) / "config.json"
        write_config(config_path)
        self.manager = CastManager(config_path=str(config_path), proxy_base="http://testserver")
        self.state = self.manager.states["cc1"]

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_connect_timeout_disconnects_partial_client(self):
        failed_client = FailingWaitChromecast()

        with patch(
            "quiosco.cast_manager.pychromecast.Chromecast",
            return_value=failed_client,
        ):
            result = self.manager._connect_state(self.state)

        self.assertFalse(result)
        self.assertEqual(failed_client.disconnect_calls, 1)
        self.assertIsNone(self.state._chromecast)
        self.assertIsNone(self.state._dashcast)
        self.assertFalse(self.state.connected)
        self.assertEqual(self.state.last_error, "wait expired")


class CastManagerOptionalLinksTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        config_path = Path(self.tmpdir.name) / "config.json"
        write_config(config_path)
        self.manager = CastManager(config_path=str(config_path), proxy_base="http://testserver")
        self.state = self.manager.states["cc1"]

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_non_optional_links_never_probe(self):
        def explode(url):
            raise AssertionError("un link no-optional no debe probarse")

        self.manager._probe_link = explode

        self.assertTrue(self.manager._link_available({"url": "https://a", "label": "A"}))
        self.assertTrue(self.manager._link_available(None))

    def test_advance_skips_unavailable_optional_link(self):
        self.manager.links = [
            {"url": "https://a", "label": "A"},
            {"url": "http://suite:3456/", "label": "Suite", "optional": True},
            {"url": "https://b", "label": "B"},
        ]
        self.manager._probe_link = lambda url: False
        self.state.current_index = 0

        self.manager._advance_index(self.state)

        self.assertEqual(self.state.current_index, 2)

    def test_advance_includes_optional_link_when_available(self):
        self.manager.links = [
            {"url": "https://a", "label": "A"},
            {"url": "http://suite:3456/", "label": "Suite", "optional": True},
            {"url": "https://b", "label": "B"},
        ]
        self.manager._probe_link = lambda url: True
        self.state.current_index = 0

        self.manager._advance_index(self.state)

        self.assertEqual(self.state.current_index, 1)

    def test_probe_result_is_cached_within_ttl(self):
        calls = []
        self.manager._probe_link = lambda url: calls.append(url) or False
        link = {"url": "http://suite:3456/", "label": "Suite", "optional": True}

        first = self.manager._link_available(link)
        second = self.manager._link_available(link)

        self.assertFalse(first)
        self.assertFalse(second)
        self.assertEqual(len(calls), 1)

    def test_advance_falls_back_when_all_links_unavailable(self):
        self.manager.links = [
            {"url": "http://a", "label": "A", "optional": True},
            {"url": "http://b", "label": "B", "optional": True},
        ]
        self.manager._probe_link = lambda url: False
        self.state.current_index = 0

        self.manager._advance_index(self.state)

        self.assertEqual(self.state.current_index, 1)


class CastManagerSubnetScanTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.config_path = Path(self.tmpdir.name) / "config.json"
        write_config(self.config_path)
        self.state_path = Path(self.tmpdir.name) / "data" / "runtime-state.json"
        self.manager = CastManager(config_path=str(self.config_path), proxy_base="http://testserver")
        self.state = self.manager.states["cc1"]

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_mdns_discovery_uses_metadata_and_stops_browser(self):
        browser = FakeDiscoveryBrowser()
        cast_info = SimpleNamespace(
            friendly_name="Test Chromecast",
            host="10.0.0.54",
            port=8009,
        )

        with patch(
            "quiosco.cast_manager.pychromecast.discovery.discover_listed_chromecasts",
            return_value=([cast_info], browser),
        ) as discover:
            result = self.manager._discover_by_name("Test Chromecast")

        self.assertEqual(result, ("10.0.0.54", 8009))
        self.assertEqual(browser.stop_calls, 1)
        discover.assert_called_once_with(
            friendly_names=["Test Chromecast"],
            discovery_timeout=8,
        )

    def test_mdns_discovery_failure_enters_cooldown(self):
        with patch(
            "quiosco.cast_manager.pychromecast.discovery.discover_listed_chromecasts",
            side_effect=RuntimeError("mDNS unavailable"),
        ) as discover:
            first = self.manager._discover_by_name("Test Chromecast")
            second = self.manager._discover_by_name("Test Chromecast")

        self.assertIsNone(first)
        self.assertIsNone(second)
        self.assertEqual(discover.call_count, 1)

    def test_scan_finds_device_by_name_on_new_ip(self):
        self.manager._probe_cast_port = lambda host, port: host == "10.0.0.54"
        self.manager._device_name = lambda host: "Test Chromecast"

        result = self.manager._scan_subnet_for_device("Test Chromecast", "10.0.0.160", 8009)

        self.assertEqual(result, ("10.0.0.54", 8009))

    def test_scan_matches_name_case_insensitively(self):
        self.manager._probe_cast_port = lambda host, port: host == "10.0.0.54"
        self.manager._device_name = lambda host: "TEST chromecast"

        result = self.manager._scan_subnet_for_device("Test Chromecast", "10.0.0.160", 8009)

        self.assertEqual(result, ("10.0.0.54", 8009))

    def test_scan_ignores_devices_with_other_name(self):
        self.manager._probe_cast_port = lambda host, port: host == "10.0.0.54"
        self.manager._device_name = lambda host: "Otro Chromecast"

        result = self.manager._scan_subnet_for_device("Test Chromecast", "10.0.0.160", 8009)

        self.assertIsNone(result)

    def test_scan_respects_cooldown(self):
        probes = []
        self.manager._probe_cast_port = lambda host, port: probes.append(host) or False
        self.manager._device_name = lambda host: None

        self.manager._scan_subnet_for_device("Test Chromecast", "10.0.0.160", 8009)
        first_count = len(probes)
        result = self.manager._scan_subnet_for_device("Test Chromecast", "10.0.0.160", 8009)

        self.assertEqual(first_count, 254)
        self.assertIsNone(result)
        self.assertEqual(len(probes), first_count)

    def test_maquina_recien_arrancada_no_cae_en_el_cooldown(self):
        """En Linux time.monotonic() cuenta desde el arranque, asi que un manager
        nuevo en una maquina con poco uptime no debe leerse como 'ya busque hace
        un rato'. Con el centinela en 0.0 esto se saltaba el barrido y el discovery
        durante los primeros 120 y 60 segundos del arranque de exodia."""
        probes = []
        self.manager._probe_cast_port = lambda host, port: probes.append(host) or False
        self.manager._device_name = lambda host: None

        # monotonic apenas por encima de cero = maquina recien encendida.
        with patch("quiosco.cast_manager.time.monotonic", return_value=0.5):
            self.manager._scan_subnet_for_device("Test Chromecast", "10.0.0.160", 8009)
            self.assertEqual(len(probes), 254)

            with patch(
                "quiosco.cast_manager.pychromecast.discovery.discover_listed_chromecasts",
                side_effect=RuntimeError("mDNS unavailable"),
            ) as discover:
                self.manager._discover_by_name("Test Chromecast")
            self.assertEqual(discover.call_count, 1)

    def test_scan_rejects_invalid_or_ipv6_host(self):
        self.manager._probe_cast_port = lambda host, port: True
        self.manager._device_name = lambda host: "Test Chromecast"

        self.assertIsNone(self.manager._scan_subnet_for_device("Test Chromecast", "no-es-ip", 8009))
        self.manager._last_subnet_scan_time = 0.0
        self.assertIsNone(self.manager._scan_subnet_for_device("Test Chromecast", "fe80::1", 8009))

    async def test_recover_uses_subnet_scan_when_mdns_fails(self):
        connect_hosts = []

        def fake_connect(state):
            connect_hosts.append(state.host)
            ok = state.host == "10.0.0.54"
            state.connected = ok
            return ok

        self.manager._connect_state = fake_connect
        self.manager._discover_by_name = lambda name: None
        self.manager._scan_subnet_for_device = lambda name, host, port: ("10.0.0.54", 8009)

        await self.manager._recover_state(self.state, "Socket desconectado")

        self.assertEqual(self.state.host, "10.0.0.54")
        self.assertTrue(self.state.connected)
        self.assertEqual(connect_hosts, ["127.0.0.1", "10.0.0.54"])
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["chromecasts"]["cc1"], {"host": "10.0.0.54", "port": 8009})

    async def test_recover_retries_connection_when_mdns_finds_same_endpoint(self):
        connect_results = iter((False, True))
        connect_hosts = []

        def fake_connect(state):
            connect_hosts.append((state.host, state.port))
            state.connected = next(connect_results)
            return state.connected

        self.manager._connect_state = fake_connect
        self.manager._discover_by_name = lambda name: ("127.0.0.1", 8009)
        self.manager._scan_subnet_for_device = lambda *args: self.fail(
            "No debe escanear la subred si mDNS encontro el dispositivo"
        )

        await self.manager._recover_state(self.state, "Socket desconectado")

        self.assertTrue(self.state.connected)
        self.assertEqual(
            connect_hosts,
            [("127.0.0.1", 8009), ("127.0.0.1", 8009)],
        )


class CastManagerWatchdogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        config_path = Path(self.tmpdir.name) / "config.json"
        write_config(config_path)
        self.manager = CastManager(config_path=str(config_path), proxy_base="http://testserver")
        self.state = self.manager.states["cc1"]

    def tearDown(self):
        self.tmpdir.cleanup()

    async def test_watchdog_reconnects_when_socket_is_down(self):
        self.state.connected = True
        self.state.display_launched = True
        self.state.current_url = self.manager.links[0]["url"]
        self.state._chromecast = FakeChromecast(is_connected=False)
        self.state._dashcast = object()

        launch_calls = []

        def fake_connect(state):
            state._chromecast = FakeChromecast()
            state._dashcast = object()
            state.connected = True
            state.display_launched = False
            state.display_ready = False
            state.last_error = None
            state.reconnect_attempts = 0
            return True

        def fake_launch(cc_id):
            launch_calls.append(cc_id)
            self.state.display_launched = True
            return True

        self.manager._connect_state = fake_connect
        self.manager.launch_display = fake_launch

        await self.manager.ensure_device("cc1")

        self.assertTrue(self.state.connected)
        self.assertEqual(launch_calls, ["cc1"])

    async def test_watchdog_relaunches_when_dashcast_is_not_active(self):
        self.state.connected = True
        self.state.rotating = True
        self.state.display_launched = True
        self.state.last_display_launch_monotonic = (
            time.monotonic() - DASHCAST_LAUNCH_GRACE_SECONDS - 1
        )
        self.state._chromecast = FakeChromecast(app_id=BACKDROP_APP_ID, is_connected=True)
        self.state._dashcast = object()

        launch_calls = []

        def fake_launch(cc_id):
            launch_calls.append(cc_id)
            self.state.display_launched = True
            return True

        self.manager.launch_display = fake_launch

        await self.manager.ensure_device("cc1")

        self.assertEqual(launch_calls, ["cc1"])

    async def test_watchdog_waits_for_dashcast_launch_grace_period(self):
        self.state.connected = True
        self.state.rotating = True
        self.state.display_launched = True
        self.state.last_display_launch_monotonic = time.monotonic()
        self.state._chromecast = FakeChromecast(app_id=None, is_connected=True)
        self.state._dashcast = object()

        launch_calls = []

        def fake_launch(cc_id):
            launch_calls.append(cc_id)
            return True

        self.manager.launch_display = fake_launch

        await self.manager.ensure_device("cc1")

        self.assertEqual(launch_calls, [])
        self.assertFalse(self.state.display_ready)
        self.assertIsNone(self.state.last_error)

    async def test_watchdog_does_not_relaunch_when_rotation_is_stopped(self):
        self.state.connected = True
        self.state.rotating = False
        self.state.display_launched = True
        self.state.last_display_launch_monotonic = (
            time.monotonic() - DASHCAST_LAUNCH_GRACE_SECONDS - 1
        )
        self.state._chromecast = FakeChromecast(app_id="CC1AD845", is_connected=True)
        self.state._dashcast = object()

        launch_calls = []

        def fake_launch(cc_id):
            launch_calls.append(cc_id)
            return True

        self.manager.launch_display = fake_launch

        await self.manager.ensure_device("cc1")

        self.assertEqual(launch_calls, [])
        self.assertFalse(self.state.display_ready)

    async def test_watchdog_preserves_index_when_resuming_rotation(self):
        self.state.connected = True
        self.state.rotating = True
        self.state.display_launched = True
        self.state.current_index = 1
        self.state.current_url = self.manager.links[1]["url"]
        self.state.current_label = self.manager.links[1]["label"]
        self.state._chromecast = FakeChromecast(is_connected=False)
        self.state._dashcast = object()

        def fake_connect(state):
            state._chromecast = FakeChromecast()
            state._dashcast = object()
            state.connected = True
            state.display_launched = False
            state.display_ready = False
            state.last_error = None
            state.reconnect_attempts = 0
            return True

        def fake_launch(cc_id):
            self.state.display_launched = True
            return True

        def fake_create_task(coro):
            coro.close()
            return object()

        self.manager._connect_state = fake_connect
        self.manager.launch_display = fake_launch

        with patch("quiosco.cast_manager.asyncio.create_task", side_effect=fake_create_task):
            await self.manager.ensure_device("cc1")

        self.assertEqual(self.state.current_index, 1)
        self.assertIsNotNone(self.state.task)


class CastManagerFallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        config_path = Path(self.tmpdir.name) / "config.json"
        write_config(config_path)
        self.manager = CastManager(config_path=str(config_path), proxy_base="http://testserver")
        self.state = self.manager.states["cc1"]
        self.asset_path = Path(self.tmpdir.name) / "example_com_abc123def456.gif"
        self.asset_path.write_bytes(b"GIF89a")

    def tearDown(self):
        self.tmpdir.cleanup()

    def _degrade_state(self):
        self.state.connected = True
        self.state.rotating = True
        self.state.display_launched = True
        self.state.last_display_launch_monotonic = (
            time.monotonic() - DASHCAST_LAUNCH_GRACE_SECONDS - 1
        )
        self.state._chromecast = FakeChromecast(app_id=BACKDROP_APP_ID, is_connected=True)
        self.state._dashcast = object()

    async def test_watchdog_activates_fallback_after_consecutive_failures(self):
        self._degrade_state()

        launch_calls = []

        def fake_launch(cc_id):
            launch_calls.append(cc_id)
            self.state.display_launched = True
            return True

        self.manager.launch_display = fake_launch

        with patch("quiosco.cast_manager.screenshot_asset_path", return_value=self.asset_path):
            for _ in range(FALLBACK_AFTER_FAILURES):
                await self.manager.ensure_device("cc1")

        self.assertTrue(self.state.fallback_active)
        self.assertEqual(self.state.dashcast_failures, FALLBACK_AFTER_FAILURES)
        # Solo relanza DashCast en los intentos previos al fallback
        self.assertEqual(len(launch_calls), FALLBACK_AFTER_FAILURES - 1)
        played = self.state._chromecast.media_controller.played
        self.assertEqual(len(played), 1)
        url, content_type = played[0]
        self.assertEqual(content_type, "image/gif")
        self.assertIn("http://testserver/static/screenshots/", url)
        self.assertIn(self.asset_path.name, url)

    async def test_fallback_does_not_retry_dashcast_within_window(self):
        self._degrade_state()
        self.state.fallback_active = True
        self.state.last_fallback_retry_monotonic = time.monotonic()

        launch_calls = []
        self.manager.launch_display = lambda cc_id: launch_calls.append(cc_id) or True

        await self.manager.ensure_device("cc1")

        self.assertEqual(launch_calls, [])
        self.assertTrue(self.state.fallback_active)

    async def test_fallback_retries_dashcast_after_retry_window(self):
        self._degrade_state()
        self.state.fallback_active = True
        self.state.last_fallback_retry_monotonic = (
            time.monotonic() - FALLBACK_DASHCAST_RETRY_SECONDS - 1
        )

        launch_calls = []

        def fake_launch(cc_id):
            launch_calls.append(cc_id)
            self.state.display_launched = True
            return True

        self.manager.launch_display = fake_launch

        before = self.state.last_fallback_retry_monotonic
        await self.manager.ensure_device("cc1")

        self.assertEqual(launch_calls, ["cc1"])
        self.assertTrue(self.state.fallback_active)
        self.assertGreater(self.state.last_fallback_retry_monotonic, before)

    async def test_fallback_clears_when_dashcast_recovers(self):
        self._degrade_state()
        self.state.fallback_active = True
        self.state.dashcast_failures = 5
        self.state._chromecast = FakeChromecast(app_id=DASHCAST_APP_ID, is_connected=True)
        # La pagina cargo de verdad: heartbeat posterior al ultimo launch
        self.state.last_heartbeat_monotonic = time.monotonic()

        await self.manager.ensure_device("cc1")

        self.assertFalse(self.state.fallback_active)
        self.assertEqual(self.state.dashcast_failures, 0)
        self.assertTrue(self.state.display_ready)

    async def test_fallback_persists_if_dashcast_runs_but_page_never_loads(self):
        self._degrade_state()
        self.state.fallback_active = True
        self.state.last_fallback_retry_monotonic = time.monotonic()
        self.state._chromecast = FakeChromecast(app_id=DASHCAST_APP_ID, is_connected=True)
        self.state.last_heartbeat_monotonic = None

        await self.manager.ensure_device("cc1")

        self.assertTrue(self.state.fallback_active)
        self.assertFalse(self.state.display_ready)

    async def test_cast_fallback_media_without_asset_returns_false(self):
        self.state.connected = True
        self.state._chromecast = FakeChromecast(is_connected=True)
        self.manager._sync_current_link_state(self.state)

        result = self.manager.cast_fallback_media("cc1")

        self.assertFalse(result)
        self.assertEqual(self.state._chromecast.media_controller.played, [])

    async def test_live_screenshot_fallback_uses_png_content_type(self):
        self.state.connected = True
        self.state._chromecast = FakeChromecast(is_connected=True)
        self.manager.links[0]["render_mode"] = "live_screenshot"
        live_asset = Path(self.tmpdir.name) / "agents.png"
        live_asset.write_bytes(b"png")

        with patch("quiosco.cast_manager.screenshot_asset_path", return_value=live_asset) as path:
            result = self.manager.cast_fallback_media("cc1")

        self.assertTrue(result)
        path.assert_called_once_with(self.manager.links[0]["url"], "png")
        [(url, content_type)] = self.state._chromecast.media_controller.played
        self.assertEqual(content_type, "image/png")
        self.assertIn(live_asset.name, url)


class CastManagerHeartbeatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        config_path = Path(self.tmpdir.name) / "config.json"
        write_config(config_path)
        self.manager = CastManager(config_path=str(config_path), proxy_base="http://testserver")
        self.state = self.manager.states["cc1"]
        self.state.connected = True
        self.state.rotating = True
        self.state.display_launched = True
        self.state.last_display_launch_monotonic = (
            time.monotonic() - DASHCAST_LAUNCH_GRACE_SECONDS - 1
        )
        self.state._chromecast = FakeChromecast(app_id=DASHCAST_APP_ID, is_connected=True)
        self.state._dashcast = object()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_note_display_heartbeat_sets_timestamp(self):
        self.assertIsNone(self.state.last_heartbeat_monotonic)
        self.manager.note_display_heartbeat("cc1")
        self.assertIsNotNone(self.state.last_heartbeat_monotonic)

    async def test_stale_heartbeat_with_dashcast_active_relaunches(self):
        # Escenario del 2026-07-20: DashCast corre (logo pegado) pero la
        # display page nunca cargo -> sin heartbeat -> degradacion real.
        self.state.last_heartbeat_monotonic = None

        launch_calls = []

        def fake_launch(cc_id):
            launch_calls.append(cc_id)
            self.state.display_launched = True
            return True

        self.manager.launch_display = fake_launch

        await self.manager.ensure_device("cc1")

        self.assertEqual(launch_calls, ["cc1"])
        self.assertEqual(self.state.last_error, "Display page sin heartbeat")
        self.assertEqual(self.state.dashcast_failures, 1)
        self.assertFalse(self.state.display_ready)

    async def test_old_heartbeat_counts_as_stale(self):
        self.state.last_heartbeat_monotonic = (
            time.monotonic() - DISPLAY_HEARTBEAT_TIMEOUT_SECONDS - 5
        )

        launch_calls = []
        self.manager.launch_display = lambda cc_id: launch_calls.append(cc_id) or True

        await self.manager.ensure_device("cc1")

        self.assertEqual(launch_calls, ["cc1"])
        self.assertFalse(self.state.display_ready)

    async def test_fresh_heartbeat_marks_display_ready(self):
        self.state.last_heartbeat_monotonic = time.monotonic()
        self.state.dashcast_failures = 2

        launch_calls = []
        self.manager.launch_display = lambda cc_id: launch_calls.append(cc_id) or True

        await self.manager.ensure_device("cc1")

        self.assertEqual(launch_calls, [])
        self.assertTrue(self.state.display_ready)
        self.assertEqual(self.state.dashcast_failures, 0)

    async def test_stale_heartbeat_ignored_when_not_rotating(self):
        self.state.rotating = False
        self.state.last_heartbeat_monotonic = None

        launch_calls = []
        self.manager.launch_display = lambda cc_id: launch_calls.append(cc_id) or True

        await self.manager.ensure_device("cc1")

        self.assertEqual(launch_calls, [])
        self.assertFalse(self.state.display_ready)


class CastManagerForeignAppTests(unittest.IsolatedAsyncioTestCase):
    """Alguien castea Spotify/YouTube a una pantalla que esta rotando."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        config_path = Path(self.tmpdir.name) / "config.json"
        write_config(config_path)
        self.manager = CastManager(config_path=str(config_path), proxy_base="http://testserver")
        self.state = self.manager.states["cc1"]
        self.state.connected = True
        self.state.rotating = True
        self.state.display_launched = True
        self.state.last_display_launch_monotonic = (
            time.monotonic() - DASHCAST_LAUNCH_GRACE_SECONDS - 1
        )
        self.state._dashcast = object()
        self.launch_calls = []
        self.manager.launch_display = lambda cc_id: self.launch_calls.append(cc_id) or True

    def tearDown(self):
        self.tmpdir.cleanup()

    async def test_foreign_app_is_quit_and_display_relaunched(self):
        cc = FakeChromecast(app_id="CC32E753", is_connected=True)
        cc.status = SimpleNamespace(
            display_name="Spotify", status_text="Enviando contenido: X", session_id="s1"
        )
        self.state._chromecast = cc
        self.state.dashcast_failures = 2

        with self.assertLogs("quiosco.cast_manager", level="WARNING") as logs:
            await self.manager.ensure_device("cc1")

        self.assertEqual(cc.quit_calls, 1)
        self.assertEqual(self.launch_calls, ["cc1"])
        self.assertEqual(self.state.dashcast_failures, 0)
        self.assertFalse(self.state.fallback_active)
        self.assertIn("Spotify", self.state.last_error)
        self.assertTrue(any("session_id=s1" in line for line in logs.output))

    async def test_foreign_app_is_quit_even_in_fallback(self):
        self.state._chromecast = FakeChromecast(app_id="233637DE", is_connected=True)
        self.state.fallback_active = True

        await self.manager.ensure_device("cc1")

        self.assertEqual(self.state._chromecast.quit_calls, 1)
        self.assertFalse(self.state.fallback_active)
        self.assertEqual(self.launch_calls, ["cc1"])

    async def test_foreign_app_left_alone_when_not_rotating(self):
        self.state.rotating = False
        self.state._chromecast = FakeChromecast(app_id="CC32E753", is_connected=True)

        await self.manager.ensure_device("cc1")

        self.assertEqual(self.state._chromecast.quit_calls, 0)

    async def test_expected_apps_are_not_quit(self):
        for app_id in (DASHCAST_APP_ID, DEFAULT_MEDIA_RECEIVER_APP_ID, BACKDROP_APP_ID, None):
            cc = FakeChromecast(app_id=app_id, is_connected=True)
            self.state._chromecast = cc
            await self.manager.ensure_device("cc1")
            self.assertEqual(cc.quit_calls, 0, app_id)


class CastManagerWatchdogLoopTests(unittest.IsolatedAsyncioTestCase):
    """El loop del watchdog: cada pantalla se revisa sin esperar a las demas."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        config_path = Path(self.tmpdir.name) / "config.json"
        write_config(config_path)
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        cfg["chromecasts"].append(
            {
                "id": "cc2",
                "name": "Otra pantalla",
                "host": "127.0.0.2",
                "port": 8009,
                "uuid": "00000000-0000-0000-0000-000000000002",
            }
        )
        config_path.write_text(json.dumps(cfg), encoding="utf-8")
        self.manager = CastManager(config_path=str(config_path), proxy_base="http://testserver")

    def tearDown(self):
        self.tmpdir.cleanup()

    async def _wait_until(self, condition, timeout=3.0):
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > deadline:
                self.fail("el watchdog no llego a la condicion esperada")
            await asyncio.sleep(0.005)

    async def _stop(self, task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_pantalla_en_recovery_no_frena_a_las_demas(self):
        calls = {"cc1": 0, "cc2": 0}
        never = asyncio.Event()
        cancelled = []

        async def fake_ensure(cc_id):
            calls[cc_id] += 1
            if cc_id == "cc1":
                try:
                    await never.wait()  # un recovery que no termina
                except asyncio.CancelledError:
                    cancelled.append(cc_id)
                    raise

        self.manager.ensure_device = fake_ensure
        task = asyncio.create_task(self.manager.watchdog_loop(interval_seconds=0.01))
        try:
            await self._wait_until(lambda: calls["cc2"] >= 3)
            # cc1 sigue en su primera revision: no se le encima una segunda.
            self.assertEqual(calls["cc1"], 1)
        finally:
            await self._stop(task)

        # Al parar el watchdog, la revision que seguia en curso se cancela con el.
        self.assertEqual(cancelled, ["cc1"])

    async def test_pantalla_vuelve_al_ciclo_cuando_termina_su_revision(self):
        calls = {"cc1": 0, "cc2": 0}
        release = asyncio.Event()

        async def fake_ensure(cc_id):
            calls[cc_id] += 1
            if cc_id == "cc1" and calls["cc1"] == 1:
                await release.wait()

        self.manager.ensure_device = fake_ensure
        task = asyncio.create_task(self.manager.watchdog_loop(interval_seconds=0.01))
        try:
            await self._wait_until(lambda: calls["cc2"] >= 2)
            self.assertEqual(calls["cc1"], 1)
            release.set()
            await self._wait_until(lambda: calls["cc1"] >= 3)
        finally:
            await self._stop(task)

    async def test_error_en_una_pantalla_no_tumba_el_watchdog(self):
        calls = {"cc1": 0, "cc2": 0}

        async def fake_ensure(cc_id):
            calls[cc_id] += 1
            if cc_id == "cc1":
                raise RuntimeError("boom")

        self.manager.ensure_device = fake_ensure
        with self.assertLogs("quiosco.cast_manager", level="ERROR"):
            task = asyncio.create_task(self.manager.watchdog_loop(interval_seconds=0.01))
            try:
                await self._wait_until(lambda: calls["cc1"] >= 2 and calls["cc2"] >= 2)
            finally:
                await self._stop(task)

        self.assertEqual(self.manager.states["cc1"].last_error, "boom")
        self.assertIsNone(self.manager.states["cc2"].last_error)

    async def test_dashcast_cerrado_se_relanza_aunque_otra_pantalla_este_caida(self):
        """El caso del 15-dic-2026, con el ensure_device real.

        cc1 esta fuera de la red y su reconexion se queda esperando el
        handshake; a cc2 le cerraron DashCast. cc2 tiene que volver en un tick,
        sin esperar a que cc1 termine.
        """
        handshake = threading.Event()
        connect_calls = []

        def slow_connect(state):
            connect_calls.append(state.id)
            handshake.wait(timeout=10)
            return False

        launch_calls = []

        def fake_launch(cc_id):
            launch_calls.append(cc_id)
            return True

        self.manager._connect_state = slow_connect
        self.manager._discover_by_name = lambda name: None
        self.manager._scan_subnet_for_device = lambda name, host, port: None
        self.manager.launch_display = fake_launch

        cc2 = self.manager.states["cc2"]
        cc2.connected = True
        cc2.rotating = True
        cc2.display_launched = True
        cc2.last_display_launch_monotonic = (
            time.monotonic() - DASHCAST_LAUNCH_GRACE_SECONDS - 1
        )
        cc2._chromecast = FakeChromecast(app_id=BACKDROP_APP_ID, is_connected=True)
        cc2._dashcast = object()

        task = asyncio.create_task(self.manager.watchdog_loop(interval_seconds=0.01))
        try:
            await self._wait_until(lambda: "cc2" in launch_calls)
            # cc1 sigue colgada en su unico intento de reconexion.
            self.assertEqual(connect_calls, ["cc1"])
            self.assertFalse(handshake.is_set())
        finally:
            handshake.set()  # suelta el hilo de reconexion antes de cerrar el loop
            await self._stop(task)


class CastManagerConcurrentRecoveryTests(unittest.TestCase):
    """Lo que comparten dos recoveries que ahora pueden correr a la vez."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.config_path = Path(self.tmpdir.name) / "config.json"
        write_config(self.config_path)
        self.state_path = Path(self.tmpdir.name) / "data" / "runtime-state.json"
        self.manager = CastManager(
            config_path=str(self.config_path),
            proxy_base="http://testserver",
            runtime_state_path=str(self.state_path),
        )

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_dos_discoveries_a_la_vez_corren_uno_solo(self):
        started = threading.Event()
        release = threading.Event()
        calls = []

        def slow_discover(**kwargs):
            calls.append(kwargs["friendly_names"])
            started.set()
            release.wait(timeout=10)
            return ([], FakeDiscoveryBrowser())

        with patch(
            "quiosco.cast_manager.pychromecast.discovery.discover_listed_chromecasts",
            side_effect=slow_discover,
        ):
            first = threading.Thread(
                target=self.manager._discover_by_name, args=("Test Chromecast",)
            )
            second = threading.Thread(
                target=self.manager._discover_by_name, args=("Otra pantalla",)
            )
            first.start()
            self.assertTrue(started.wait(timeout=5))
            second.start()
            # El segundo queda esperando al primero, no arranca un discovery propio.
            second.join(timeout=0.2)
            self.assertTrue(second.is_alive())
            release.set()
            first.join(timeout=5)
            second.join(timeout=5)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        # Al terminar el primero, el segundo cae en el cooldown.
        self.assertEqual(calls, [["Test Chromecast"]])

    def test_persistir_hosts_a_la_vez_no_pierde_ninguno(self):
        count = 16
        barrier = threading.Barrier(count)

        def persist(index):
            state = SimpleNamespace(
                id=f"cc{index}", name=f"Pantalla {index}", host=f"10.0.0.{index}", port=8009
            )
            barrier.wait(timeout=5)
            self.manager._persist_host_update(state)

        threads = [threading.Thread(target=persist, args=(i,)) for i in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

        saved = json.loads(self.state_path.read_text(encoding="utf-8"))["chromecasts"]
        self.assertEqual(set(saved), {f"cc{i}" for i in range(count)})
