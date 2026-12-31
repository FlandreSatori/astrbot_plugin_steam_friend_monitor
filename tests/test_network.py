import asyncio
import importlib
import io
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from PIL import Image


class Star:
    def __init__(self, context):
        self.context = context


# Only stub the host API. Exercise the real plugin, HTTPX and Pillow offline.
package = ModuleType("sfm_under_test")
package.__path__ = [str(Path(__file__).resolve().parents[1])]
host = ModuleType("astrbot")
host.api = ModuleType("astrbot.api")
host.api.logger = logging.getLogger("sfm_tests")
host.api.AstrBotConfig = dict
host.api.message_components = ModuleType("astrbot.api.message_components")
host.api.event = SimpleNamespace(
    AstrMessageEvent=object,
    MessageChain=object,
    filter=SimpleNamespace(command=lambda name: lambda fn: fn),
)
host.api.star = SimpleNamespace(Star=Star, Context=object, StarTools=SimpleNamespace())
with patch.dict(
    sys.modules,
    {
        package.__name__: package,
        "astrbot": host,
        "astrbot.api": host.api,
        "astrbot.api.event": host.api.event,
        "astrbot.api.star": host.api.star,
        "astrbot.api.message_components": host.api.message_components,
    },
):
    main = importlib.import_module("sfm_under_test.main")
    network = importlib.import_module("sfm_under_test.network")


class NetworkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        main.StarTools.get_data_dir = lambda name: self.root
        self.config = {"steam_api_key": "dummy-key", "sgdb_api_key": "dummy-sgdb"}
        self.requests = []
        buffer = io.BytesIO()
        Image.new("RGB", (40, 40), "orange").save(buffer, "PNG")
        self.png = buffer.getvalue()

    def plugin(self, handler=None):
        with patch.object(main.SteamFriendMonitor, "_ensure_fonts"):
            if handler is None:
                plugin = main.SteamFriendMonitor(None, self.config)
            else:
                client = httpx.AsyncClient(
                    transport=httpx.MockTransport(handler), trust_env=False
                )
                with patch.object(
                    main.SteamFriendMonitor, "_build_http_client", return_value=client
                ):
                    plugin = main.SteamFriendMonitor(None, self.config)
        self.addAsyncCleanup(plugin.terminate)
        return plugin

    async def test_explicit_proxy_and_direct_ignore_environment(self):
        async def server(reader, writer):
            line = await reader.readline()
            await reader.readuntil(b"\r\n\r\n")
            self.requests.append((writer.get_extra_info("sockname")[1], line))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        servers = []
        for _ in range(3):
            listener = await asyncio.start_server(server, "127.0.0.1", 0)
            self.addAsyncCleanup(listener.wait_closed)
            self.addCleanup(listener.close)
            servers.append(listener.sockets[0].getsockname()[1])
        origin, explicit, ambient = servers
        url = f"http://127.0.0.1:{origin}/probe"
        for address, excluded, expected in [
            ("  ", "", origin),
            (f"http://127.0.0.1:{explicit}", "*", explicit),
        ]:
            env = dict.fromkeys(
                ("http_proxy", "https_proxy", "all_proxy"),
                f"http://127.0.0.1:{ambient}",
            )
            env["no_proxy"] = excluded
            with patch.dict(
                os.environ, {**env, **{k.upper(): v for k, v in env.items()}}
            ):
                self.config["proxy_url"] = address
                plugin = self.plugin()
                self.assertIs(plugin.http, plugin.achievement_monitor.http)
                await plugin.http.get(url)
                self.assertEqual(self.requests[-1][0], expected)
                self.assertEqual(os.environ["http_proxy"], env["http_proxy"])
        self.assertEqual(len(self.requests), 2)
        self.assertIn(b"GET /probe ", self.requests[0][1])
        self.assertIn(b"GET http://", self.requests[1][1])

    async def test_invalid_proxy_not_printed_or_ignored(self):
        self.config["proxy_url"] = "bad://user:dummy-password@example.invalid:4444"
        with self.assertRaises(ValueError) as err:
            self.plugin()
        self.assertNotIn("dummy-password", str(err.exception))

    async def test_proxy_error_zero_retries_and_pool_survives(self):
        def handler(request):
            self.requests.append(request)
            raise httpx.ProxyError("offline")

        self.config["steam_fetch_max_retries"] = 0
        plugin = self.plugin(handler)
        with self.assertRaisesRegex(RuntimeError, "ProxyError"):
            await plugin._fetch_players(["1"])
        self.assertEqual(len(self.requests), 1)
        self.assertFalse(plugin.http.is_closed)

    async def test_api_errors_do_not_leak_key_or_retry_429(self):
        def handler(request):
            self.requests.append(request)
            return httpx.Response(429)

        plugin = self.plugin(handler)
        with self.assertRaisesRegex(RuntimeError, "429") as err:
            await plugin._fetch_players(["1"])
        _, message = await plugin._resolve_vanity_url("demo")
        self.assertNotIn("dummy-key", str(err.exception) + message)
        am = plugin.achievement_monitor
        self.assertIsNone(await am.get_player_achievements("dummy-key", "g", "1", "2"))
        self.assertEqual(len(self.requests), 3)
        self.assertFalse(am.is_blacklisted("2"))
        self.assertEqual(await am.get_achievement_details("g", "2"), {})
        self.assertEqual(len(self.requests), 4)

    async def test_empty_baseline_allows_first_real_unlock(self):
        plugin = self.plugin(
            lambda request: httpx.Response(
                200, json={"playerstats": {"achievements": []}}
            )
        )
        key = ("g", "1", "2")
        await plugin._start_achievement_monitoring(*key, "test", "game")
        self.assertEqual(plugin.achievement_snapshots[key], [])
        plugin._notify_new_achievements = AsyncMock()
        plugin.achievement_monitor.get_player_achievements = AsyncMock(
            return_value={"NEW"}
        )
        plugin._achievement_final_delay_sec = lambda: 0
        plugin._schedule_achievement_final_check(*key, "test", "game")
        await plugin.achievement_final_tasks[key]
        plugin._notify_new_achievements.assert_awaited_once_with(
            "g", "1", "test", "2", "game", {"NEW"}, {"NEW"}
        )
        self.assertNotIn(key, plugin.achievement_snapshots)

    async def test_game_card_without_keys_does_not_request_steam(self):
        def handler(request):
            self.requests.append(request)
            return httpx.Response(404)

        plugin = self.plugin(handler)
        card = await main.render_game_start(
            str(self.root), "1", "test", "", "2", "test", client=plugin.http
        )
        self.assertTrue(card.startswith(b"\x89PNG"))
        self.assertFalse(self.requests)

    async def test_failed_baseline_is_not_an_empty_list(self):
        plugin = self.plugin(
            lambda request: httpx.Response(
                200, json={"playerstats": {"success": False}}
            )
        )
        am = plugin.achievement_monitor
        key = ("g", "1", "2")
        await plugin._start_achievement_monitoring(*key, "test", "game")
        self.assertNotIn(key, plugin.achievement_snapshots)
        self.assertNotIn(am._make_key(*key), am.initial_achievements)
        plugin._notify_new_achievements = AsyncMock()
        am.get_player_achievements = AsyncMock(return_value={"OLD"})
        plugin._achievement_final_delay_sec = lambda: 0
        await plugin._achievement_delayed_final_check(*key, "test", "game")
        plugin._notify_new_achievements.assert_not_awaited()
        self.assertEqual(am.initial_achievements[am._make_key(*key)], ["OLD"])

    async def test_image_limits_and_corrupt_icon_recovery(self):
        payloads = iter(
            [
                httpx.Response(200, text="not an image"),
                httpx.Response(
                    200, content=self.png, headers={"Content-Length": "99999999"}
                ),
                httpx.Response(200, content=self.png, headers={"Content-Length": "1"}),
                httpx.Response(200, content=b"bad"),
                httpx.Response(200, content=self.png),
            ]
        )
        plugin = self.plugin(lambda request: next(payloads))
        url = "https://img.invalid/icon"
        am = plugin.achievement_monitor
        for size in (1000, 1000, 3):
            self.assertIsNone(await network.download_image(plugin.http, url, size))
        self.assertIsNone(await am._load_achievement_icon(url, 32))
        self.assertFalse(am._icon_cache_path(url).exists())
        for _ in range(2):
            self.assertEqual((await am._load_achievement_icon(url, 32)).size, (32, 32))

    async def test_cards_and_achievements_use_the_shared_client(self):
        def handler(request):
            path = request.url.path
            self.requests.append(path)
            if request.url.host == "img.invalid":
                return httpx.Response(
                    200, content=self.png, headers={"content-type": "image/png"}
                )
            if "GetPlayerSummaries" in path:
                return httpx.Response(
                    200,
                    json={
                        "response": {
                            "players": [
                                {
                                    "avatarfull": "https://img.invalid/avatar",
                                    "personaname": "Test",
                                }
                            ]
                        }
                    },
                )
            if "GetPlayerAchievements" in path:
                return httpx.Response(
                    200,
                    json={
                        "playerstats": {
                            "achievements": [{"achieved": 1, "apiname": "WIN"}]
                        }
                    },
                )
            if "GetSchemaForGame" in path:
                ach = {
                    "name": "WIN",
                    "description": "test",
                    "icon": "https://img.invalid/icon",
                }
                return httpx.Response(
                    200, json={"game": {"availableGameStats": {"achievements": [ach]}}}
                )
            if "autocomplete" in path:
                return httpx.Response(200, json={"success": True, "data": [{"id": 10}]})
            if "grids" in path:
                return httpx.Response(
                    200,
                    json={
                        "data": [{"type": "static", "url": "https://img.invalid/cover"}]
                    },
                )
            if "GetOwnedGames" in path:
                return httpx.Response(
                    200,
                    json={
                        "response": {"games": [{"appid": 2, "playtime_forever": 60}]}
                    },
                )
            return httpx.Response(200, json={})

        plugin = self.plugin(handler)
        plugin._is_authorized = lambda event: True
        plugin._get_group_steam_ids = lambda group: ["1"]
        event = SimpleNamespace(
            stop_event=lambda: None,
            image_result=Path,
            plain_result=self.fail,
            unified_msg_origin="g",
        )
        with patch.object(
            httpx, "AsyncClient", side_effect=AssertionError("extra connection pool")
        ):
            cards = [
                card
                async for card in plugin.steam_monitor_test(event, "game_start", "2")
            ]
            with Image.open(cards[0]) as img:
                self.assertEqual(img.size, (512, 192))
            am = plugin.achievement_monitor
            unlocked = await am.get_player_achievements("dummy-key", "g", "1", "2")
            self.assertEqual(unlocked, {"WIN"})
            details = await am.get_achievement_details("g", "2", api_key="dummy-key")
            details["WIN"]["game_name"] = "test"
            cached = await am.get_achievement_details("g", "2", api_key="dummy-key")
            self.assertNotIn("game_name", cached["WIN"])
            card = await am.render_achievement_image(
                details, unlocked, unlocked_set=unlocked
            )
            self.assertTrue(card.startswith(b"\x89PNG"))
        for path in ("/icon", "/avatar", "/cover", "/IPlayerService/GetOwnedGames/v1/"):
            self.assertEqual(self.requests.count(path), 1)
        self.assertFalse(plugin.http.is_closed)
        await plugin.terminate()
        self.assertTrue(plugin.http.is_closed)
