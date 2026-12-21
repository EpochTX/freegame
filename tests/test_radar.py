"""Unit tests require no network or login credentials."""
from http.client import InvalidURL
import gzip
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import radar


NOW = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)


def epic_offer(title, identifier, original=1999, discount=0,
               start="2026-10-09T15:00:00.000Z", end="2026-10-16T15:00:00.000Z"):
    return {
        "id": identifier,
        "title": title,
        "productSlug": "good-game",
        "price": {"totalPrice": {"originalPrice": original, "discountPrice": discount}},
        "promotions": {"promotionalOffers": [
            {"promotionalOffers": [{"startDate": start, "endDate": end}]}
        ]},
    }


class RadarTests(unittest.TestCase):
    def setUp(self):
        # Test fixtures describe October 2026 promotions. Never compare them
        # against the runner's real clock or read/write production state.
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        base = Path(temp_dir.name)
        patches = [
            patch.object(radar, "utc_now", return_value=NOW),
            patch.object(radar, "SENT_FILE", base / "data/sent.json"),
            patch.object(radar, "CURRENT_FILE", base / "data/current.json"),
            patch.object(radar, "FIRST_SEEN_FILE", base / "data/first_seen.json"),
            patch.object(radar, "EXPIRED_FILE", base / "data/expired.json"),
            patch.object(radar, "OUTPUT_FILE", base / "FREE_GAMES.md"),
            patch.dict(os.environ, {"BARK_URL": "", "NTFY_TOPIC": "", "MAX_PUSH": "8"}),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_epic_only_current_paid_to_free(self):
        data = {"data": {"Catalog": {"searchStore": {"elements": [
            epic_offer("Free this week", "123"),
            epic_offer("Always free", "234", original=0),
            epic_offer("Paid sale", "345", discount=99),
            epic_offer("Expired", "456", start="2026-10-01T00:00:00Z",
                       end="2026-10-02T00:00:00Z"),
            epic_offer("Upcoming", "789", start="2026-10-12T00:00:00Z",
                       end="2026-10-20T00:00:00Z"),
        ]}}}}
        games = radar.parse_epic(data, NOW, "zh-CN")
        self.assertEqual(len(games), 1)
        self.assertEqual(games[0]["title"], "Free this week")
        self.assertEqual(games[0]["url"], "https://store.epicgames.com/zh-CN/p/good-game")
        self.assertTrue(games[0]["id"].startswith("epic:123:"))
        self.assertEqual(games[0]["start"], "2026-10-09T15:00:00+00:00")

    def test_epic_safe_search_link_fallback(self):
        link = radar.epic_link({"title": "Hello World", "productSlug": "games/bad-path"},
                               "zh-CN")
        self.assertIn("browse?", link)
        self.assertIn("Hello+World", link)

    def test_steam_filters_weekends_and_other_loot(self):
        data = [
            {"id": 1, "title": "Great Game (Steam) Giveaway", "type": "Game",
             "platforms": "PC, Steam",
             "open_giveaway_url": "https://www.gamerpower.com/open/great-game",
             "description": "Free copy of full game", "end_date": "2026-10-20 00:00:00"},
            {"id": 2, "title": "Free Weekend", "type": "Game",
             "platforms": "Steam", "open_giveaway_url": "https://www.gamerpower.com/open/weekend"},
            {"id": 3, "title": "Skin Giveaway", "type": "Loot",
             "platforms": "Steam", "open_giveaway_url": "https://www.gamerpower.com/open/skin"},
            {"id": 4, "title": "Another Game", "type": "Game",
             "platforms": "Epic Games Store", "open_giveaway_url": "https://www.gamerpower.com/open/other"},
            {"id": 5, "title": "Wrong Link", "type": "Game",
             "platforms": "Steam", "open_giveaway_url": "http://example.com/secret"},
        ]
        games = radar.parse_gamerpower(data, "Steam")
        self.assertEqual([g["id"] for g in games], ["steam:gamerpower:1"])
        self.assertIn("领码", games[0]["note"])

    def test_date_parser(self):
        self.assertEqual(radar.parse_date("2026-10-10T12:00:00Z"), NOW)
        self.assertIsNone(radar.parse_date("N/A"))

    def test_dedupe_across_runs(self):
        game = {"id": "epic:123:2026-10-09", "platform": "Epic",
                "title": "Test game", "url": "https://store.epicgames.com/en-US/p/test-game",
                "end": "2026-10-16T15:00:00Z", "note": "Test"}
        with tempfile.TemporaryDirectory() as temp:
            with (
                patch.object(radar, "SENT_FILE", Path(temp) / "data" / "sent.json"),
                patch.object(radar, "CURRENT_FILE", Path(temp) / "data" / "current.json"),
                patch.object(radar, "EXPIRED_FILE", Path(temp) / "data" / "expired.json"),
                patch.object(radar, "FIRST_SEEN_FILE", Path(temp) / "first_seen.json"),
                patch.object(radar, "OUTPUT_FILE", Path(temp) / "FREE_GAMES.md"),
                patch.object(radar, "collect_games", return_value=([game], [], {"Epic"})),
                patch.object(radar, "bark_notify") as bark,
                patch.dict(os.environ, {"BARK_URL": "https://api.day.app/test",
                                        "MAX_PUSH": "8"}),
            ):
                radar.scan(now=NOW)
                radar.scan(now=NOW)
                self.assertEqual(bark.call_count, 1)
                self.assertIn("bark:" + game["id"], json.loads(radar.SENT_FILE.read_text()))
                self.assertIn("bark:" + radar.game_fingerprint(game), json.loads(radar.SENT_FILE.read_text()))
                self.assertTrue(radar.OUTPUT_FILE.exists())

    def test_no_push_secret_still_updates_free_games(self):
        game = {"id": "epic:zero-channel", "platform": "Epic",
                "title": "No Push Needed",
                "url": "https://store.epicgames.com/p/no-push",
                "end": "2026-10-16T15:00:00Z", "note": "Test"}
        with tempfile.TemporaryDirectory() as temp:
            sent_path = Path(temp) / "data" / "sent.json"
            current_path = Path(temp) / "data" / "current.json"
            expired_path = Path(temp) / "data" / "expired.json"
            md_path = Path(temp) / "FREE_GAMES.md"
            with (
                patch.object(radar, "SENT_FILE", sent_path),
                patch.object(radar, "CURRENT_FILE", current_path),
                patch.object(radar, "EXPIRED_FILE", expired_path),
                patch.object(radar, "FIRST_SEEN_FILE", Path(temp) / "first_seen.json"),
                patch.object(radar, "OUTPUT_FILE", md_path),
                patch.object(radar, "collect_games", return_value=([game], [], {"Epic"})),
                patch.object(radar, "bark_notify") as bark,
                patch.object(radar, "ntfy_notify") as ntfy,
                patch.dict(os.environ, {"BARK_URL": "", "NTFY_TOPIC": ""}),
            ):
                radar.scan(now=NOW)
                self.assertTrue(md_path.exists())
                self.assertIn("No Push Needed", md_path.read_text())
                saved_games = json.loads(current_path.read_text())
                self.assertEqual(saved_games[0]["id"], game["id"])
                self.assertIsNotNone(radar.parse_date(saved_games[0]["added_at"]))
                self.assertTrue((Path(temp) / "first_seen.json").exists())
                self.assertEqual(json.loads(sent_path.read_text()), {})
                bark.assert_not_called()
                ntfy.assert_not_called()

    def test_bark_json_and_url(self):
        class FakeResponse:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self):
                return b'{"code":200,"message":"success"}'
        with patch.object(radar, "urlopen", return_value=FakeResponse()) as mock_open:
            radar.bark_notify("https://api.day.app/testkey", "title", "body",
                              "https://store.epicgames.com/")
            request = mock_open.call_args.args[0]
            payload = json.loads(request.data)
            self.assertEqual(payload["group"], "免费游戏雷达")
            self.assertEqual(payload["url"], "https://store.epicgames.com/")
            self.assertEqual(payload["title"], "title")
            self.assertEqual(payload["body"], "body")
            self.assertEqual(payload["isArchive"], "1")
            self.assertNotIn("ttl", payload)
        with self.assertRaises(ValueError):
            radar.bark_notify("http://api.day.app/testkey", "title", "body",
                              "https://store.epicgames.com/")


    def test_normalize_bark_example_removes_ttl_and_placeholder(self):
        example = "https://api.day.app/testkey/title/body?group=example&ttl=600"
        self.assertEqual(radar.normalize_bark_url(example),
                         "https://api.day.app/testkey")
        self.assertEqual(radar.normalize_bark_url("https://api.day.app/testkey/"),
                         "https://api.day.app/testkey")
        with self.assertRaises(ValueError):
            radar.normalize_bark_url("https://api.day.app/push")

    def test_full_example_posts_real_game_title_and_archive(self):
        class FakeResponse:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self):
                return b'{"code":200}'
        game = {"platform": "Epic", "title": "Pony Island",
                "end": "2026-10-16T15:00:00Z",
                "note": "Epic 官方限时免费；领取时请核对账号所在地区。"}
        title, body = radar.make_push_text(game)
        self.assertIn("Pony Island", title)
        self.assertIn("北京时间 10月16日 23:00", body)
        with patch.object(radar, "urlopen", return_value=FakeResponse()) as mock_open:
            radar.bark_notify("https://api.day.app/testkey/title/body?group=example&ttl=600",
                              title, body, "https://store.epicgames.com/")
            request = mock_open.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.day.app/testkey")
            self.assertEqual(json.loads(request.data)["title"], title)
            self.assertNotIn("ttl", json.loads(request.data))

    def test_steam_deadline_not_falsely_converted_to_beijing(self):
        game = {"platform": "Steam", "title": "Free Steam Game",
                "end": "2026-10-20 00:00:00", "note": "第三方免费游戏"}
        title, body = radar.make_push_text(game)
        self.assertIn("Steam", title)
        self.assertIn("以活动页面为准", body)
        self.assertNotIn("北京时间", body)


    def test_ntfy_json_push_and_click(self):
        class FakeResponse:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self):
                return b'{"id":"test"}'
        topic = "freegame_" + ("a" * 24)
        with patch.object(radar, "urlopen", return_value=FakeResponse()) as call:
            radar.ntfy_notify(topic, "游戏测试", "点击打开", "https://store.epicgames.com/")
            request = call.call_args.args[0]
            self.assertEqual(request.full_url, "https://ntfy.sh/")
            content = json.loads(request.data)
            self.assertEqual(content["topic"], topic)
            self.assertEqual(content["title"], "游戏测试")
            self.assertEqual(content["click"], "https://store.epicgames.com/")
        with self.assertRaises(ValueError):
            radar.ntfy_notify("short", "title", "body", "https://example.com")

    def test_two_channels_dedupe_and_legacy_bark_state(self):
        game = {"id": "epic:test:2026-10-10", "platform": "Epic",
                "title": "Two-channel test",
                "url": "https://store.epicgames.com/p/something",
                "end": "2026-10-20T00:00:00Z", "note": "Test"}
        with tempfile.TemporaryDirectory() as temp:
            sent_path = Path(temp) / "sent.json"
            sent_path.write_text(json.dumps({game["id"]: NOW.isoformat()}),
                                 encoding="utf-8")
            with (
                patch.object(radar, "SENT_FILE", sent_path),
                patch.object(radar, "CURRENT_FILE", Path(temp) / "current.json"),
                patch.object(radar, "EXPIRED_FILE", Path(temp) / "expired.json"),
                patch.object(radar, "FIRST_SEEN_FILE", Path(temp) / "first_seen.json"),
                patch.object(radar, "OUTPUT_FILE", Path(temp) / "FREE_GAMES.md"),
                patch.object(radar, "collect_games", return_value=([game], [], {"Epic"})),
                patch.object(radar, "bark_notify") as bark,
                patch.object(radar, "ntfy_notify") as ntfy,
                patch.dict(os.environ, {"BARK_URL": "https://api.day.app/test",
                                        "NTFY_TOPIC": "freegame_" + "z" * 25,
                                        "MAX_PUSH": "8"}),
            ):
                radar.scan(now=NOW)
                radar.scan(now=NOW)
                self.assertEqual(bark.call_count, 0)
                self.assertEqual(ntfy.call_count, 1)
                state = json.loads(sent_path.read_text())
                self.assertIn("ntfy:" + game["id"], state)

    def test_no_channel_raises(self):
        with patch.dict(os.environ, {"BARK_URL": "", "NTFY_TOPIC": ""}):
            with self.assertRaises(RuntimeError):
                radar.configured_channels()


    def test_new_giveaway_id_same_game_is_suppressed(self):
        game = {"id": "steam:gamerpower:100", "platform": "Steam",
                "title": "Pony Island (Steam) Giveaway"}
        duplicate = {"id": "steam:gamerpower:101", "platform": "Steam",
                     "title": "Pony Island (Steam) Key Giveaway"}
        self.assertEqual(radar.game_fingerprint(game), radar.game_fingerprint(duplicate))
        now = radar.utc_now()
        sent = {}
        radar.mark_game_sent(sent, "bark", game, now)
        self.assertTrue(radar.game_is_sent(sent, "bark", duplicate, now))
        self.assertFalse(radar.game_is_sent(sent, "ntfy", duplicate, now))
        self.assertFalse(radar.game_is_sent(sent, "bark", duplicate,
                                            now + radar.timedelta(days=46)))

    def test_backfill_legacy_state_for_new_id(self):
        original = {"id": "steam:gamerpower:3716", "platform": "Steam",
                    "title": "Dwarven Realms (Steam) Key Giveaway"}
        same = {"id": "steam:gamerpower:3816", "platform": "Steam",
                "title": "Dwarven Realms (Steam) Giveaway"}
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "current.json"
            state.write_text(json.dumps([original]), encoding="utf-8")
            with patch.object(radar, "CURRENT_FILE", state):
                sent = {original["id"]: radar.utc_now().isoformat()}
                radar.upgrade_old_game_state(sent)
            self.assertTrue(radar.game_is_sent(sent, "bark", same, radar.utc_now()))


    def test_first_seen_survives_scan_gap_and_does_not_reset(self):
        game = {"id": "steam:gamerpower:42", "platform": "Steam", "title": "Test"}
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(radar, "FIRST_SEEN_FILE", Path(temp) / "seen.json"):
                first = radar.record_first_seen([game.copy()], NOW)
                radar.save_json(radar.FIRST_SEEN_FILE, first)
                next_day = NOW + radar.timedelta(days=1)
                empty = radar.record_first_seen([], next_day)
                radar.save_json(radar.FIRST_SEEN_FILE, empty)
                again = [game.copy()]
                radar.record_first_seen(again, next_day + radar.timedelta(days=1))
                self.assertEqual(again[0]["added_at"], NOW.isoformat())

    def test_markdown_shows_added_start_end_and_steam_unknown_timezone(self):
        epic = {"platform": "Epic", "title": "Epic game",
                "url": "https://store.epicgames.com/p/game",
                "added_at": "2026-10-10T12:00:00Z",
                "start": "2026-10-09T15:00:00Z",
                "end": "2026-10-16T15:00:00Z", "note": "Epic promotion"}
        steam = {"platform": "Steam", "title": "Steam game",
                 "url": "https://www.gamerpower.com/open/game",
                 "added_at": "2026-10-10T12:00:00Z",
                 "end": "2026-10-12 23:59:00", "note": "Third party"}
        md = radar.markdown_games([epic, steam], [])
        self.assertIn("**加入时间**：2026-10-10 20:00（北京时间）", md)
        self.assertIn("**活动开始**：2026-10-09 23:00（北京时间）", md)
        self.assertIn("**截止时间**：2026-10-16 23:00（北京时间）", md)
        self.assertIn("**截止时间**：2026-10-12 23:59（来源未注明时区）", md)
        self.assertNotIn("2026-10-13 07:59", md)

    def test_steam_unknown_deadline_is_not_guessed(self):
        game = {"platform": "Steam", "end": "N/A"}
        self.assertIn("未公布", radar.format_deadline(game))
        self.assertEqual(
            radar.format_deadline({"platform": "Steam", "end": "2026-10-12T15:00:00Z"}),
            "2026-10-12 23:00（北京时间）"
        )


    def test_source_disappearance_moves_to_expired_and_keeps_first_seen(self):
        old = {"id": "epic:old", "platform": "Epic", "title": "Old promotion",
               "url": "https://store.epicgames.com/p/old",
               "added_at": "2026-10-09T12:00:00Z", "end": "2026-10-16T15:00:00Z",
               "note": "Promotion"}
        with tempfile.TemporaryDirectory() as temp:
            current = Path(temp) / "current.json"
            archived = Path(temp) / "expired.json"
            current.write_text(json.dumps([old]), encoding="utf-8")
            with (patch.object(radar, "CURRENT_FILE", current),
                  patch.object(radar, "EXPIRED_FILE", archived)):
                active, expired = radar.reconcile_games([], NOW, {"Epic", "Steam"})
                self.assertEqual(active, [])
                self.assertEqual(len(expired), 1)
                self.assertEqual(expired[0]["invalid_reason"], "来源不再列出")
                self.assertEqual(expired[0]["added_at"], old["added_at"])
                self.assertIn("已结束 / 已失效（1）", radar.markdown_games(active, [], expired))

    def test_failed_platform_is_unverified_not_expired(self):
        game = {"id": "epic:old", "platform": "Epic", "title": "Retained",
                "url": "https://store.epicgames.com/p/old",
                "end": "2026-10-16T15:00:00Z", "note": "Valid"}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "current.json"
            path.write_text(json.dumps([game]), encoding="utf-8")
            with (patch.object(radar, "CURRENT_FILE", path),
                  patch.object(radar, "EXPIRED_FILE", Path(temp) / "expired.json")):
                active, expired = radar.reconcile_games([], NOW, {"Steam"})
                self.assertEqual(active[0]["status"], "unverified")
                self.assertEqual(expired, [])
                md = radar.markdown_games(active, ["Epic 查询失败"], expired)
                self.assertIn("状态待核实（1）", md)
                self.assertIn("正在免费领取（0）", md)
                self.assertNotIn("已结束 / 已失效（1）", md)

    def test_expired_by_reliable_deadline_even_if_source_fails(self):
        game = {"id": "epic:late", "platform": "Epic", "title": "Ended",
                "url": "https://store.epicgames.com/p/late",
                "end": "2026-10-10T11:00:00Z", "note": "Promotion"}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "current.json"
            path.write_text(json.dumps([game]), encoding="utf-8")
            with (patch.object(radar, "CURRENT_FILE", path),
                  patch.object(radar, "EXPIRED_FILE", Path(temp) / "expired.json")):
                active, expired = radar.reconcile_games([], NOW, set())
                self.assertEqual(active, [])
                self.assertEqual(expired[0]["invalid_reason"], "已到截止时间")
                self.assertEqual(expired[0]["invalid_at"], "2026-10-10T11:00:00+00:00")

    def test_steam_naive_deadline_requires_source_absence(self):
        game = {"id": "steam:old", "platform": "Steam", "title": "No TZ",
                "url": "https://www.gamerpower.com/open/steam",
                "end": "2026-10-01 23:59:00", "note": "Giveaway"}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "current.json"
            path.write_text(json.dumps([game]), encoding="utf-8")
            with (patch.object(radar, "CURRENT_FILE", path),
                  patch.object(radar, "EXPIRED_FILE", Path(temp) / "expired.json")):
                active, archived = radar.reconcile_games([game], NOW, {"Steam"})
                self.assertEqual(active[0]["status"], "active")
                self.assertEqual(archived, [])
                active, archived = radar.reconcile_games([], NOW, {"Steam"})
                self.assertFalse(active)
                self.assertEqual(archived[0]["invalid_reason"], "来源不再列出")

    def test_expired_reappearance_is_restored_and_archive_deduped(self):
        game = {"id": "epic:back", "platform": "Epic", "title": "Returned",
                "url": "https://store.epicgames.com/p/back",
                "end": "2026-10-16T15:00:00Z",
                "added_at": "2026-10-09T12:00:00Z", "note": "Promotion"}
        archive = dict(game, invalid_reason="来源不再列出",
                       invalid_at="2026-10-10T11:00:00Z")
        with tempfile.TemporaryDirectory() as temp:
            current = Path(temp) / "current.json"
            archived = Path(temp) / "expired.json"
            current.write_text("[]", encoding="utf-8")
            archived.write_text(json.dumps([archive]), encoding="utf-8")
            with (patch.object(radar, "CURRENT_FILE", current),
                  patch.object(radar, "EXPIRED_FILE", archived)):
                active, expired = radar.reconcile_games([game], NOW, {"Epic"})
                self.assertEqual(len(active), 1)
                self.assertEqual(active[0]["status"], "active")
                self.assertEqual(active[0]["added_at"], game["added_at"])
                self.assertEqual(expired, [])

    def test_archive_retention_and_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            recent = [
                {"id": f"epic:{i}", "platform": "Epic", "title": f"Game{i}",
                 "url": "https://store.epicgames.com/",
                 "invalid_at": "2026-10-10T11:00:00Z",
                 "invalid_reason": "来源不再列出"}
                for i in range(90)
            ]
            recent.append({"id": "epic:veryold", "platform": "Epic",
                           "title": "Old", "url": "https://store.epicgames.com/",
                           "invalid_at": "2026-07-01T10:00:00Z",
                           "invalid_reason": "来源不再列出"})
            archive = Path(temp) / "expired.json"
            archive.write_text(json.dumps(recent), encoding="utf-8")
            with (patch.object(radar, "CURRENT_FILE", Path(temp) / "current.json"),
                  patch.object(radar, "EXPIRED_FILE", archive)):
                active, expired = radar.reconcile_games([], NOW, set())
                self.assertEqual(active, [])
                self.assertEqual(len(expired), 80)
                self.assertNotIn("epic:veryold", {x["id"] for x in expired})

    def test_scan_sends_only_new_confirmed_active_not_unverified(self):
        old = {"id": "epic:pending", "platform": "Epic", "title": "Pending",
               "url": "https://store.epicgames.com/p/pending",
               "end": "2026-10-16T15:00:00Z", "note": "Promotion"}
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory / "current.json").write_text(json.dumps([old]), encoding="utf-8")
            with (patch.object(radar, "SENT_FILE", directory / "sent.json"),
                  patch.object(radar, "FIRST_SEEN_FILE", directory / "first_seen.json"),
                  patch.object(radar, "CURRENT_FILE", directory / "current.json"),
                  patch.object(radar, "EXPIRED_FILE", directory / "expired.json"),
                  patch.object(radar, "OUTPUT_FILE", directory / "FREE_GAMES.md"),
                  patch.object(radar, "collect_games", return_value=([], ["Epic 网络错误"], set())),
                  patch.object(radar, "bark_notify") as bark,
                  patch.dict(os.environ, {"BARK_URL": "https://api.day.app/test",
                                          "NTFY_TOPIC": ""})):
                radar.scan(now=NOW)
                bark.assert_not_called()
                md = radar.OUTPUT_FILE.read_text(encoding="utf-8")
                self.assertIn("待核实（1）", md)
                self.assertIn("正在免费领取（0）", md)

    def test_epic_malformed_payload_is_error_not_zero_offers(self):
        with self.assertRaises(ValueError):
            radar.parse_epic({"data": {"Catalog": {}}}, NOW, "zh-CN")
        with self.assertRaises(ValueError):
            radar.parse_epic({"data": None}, NOW, "zh-CN")
        with self.assertRaises(ValueError):
            radar.parse_epic([], NOW, "zh-CN")

    def test_markdown_sanitizes_html_newlines_and_url_injection(self):
        malicious_active = {
            "platform": "Steam",
            "title": "Free [Game]\r\n<script>alert(1)</script><a href='https://evil.example'>Click</a>",
            "url": "https://www.gamerpower.com/open/game-(steam))** [Phishing](https://evil.example)",
            "added_at": "2026-10-10T12:00:00Z",
            "end": "N/A",
            "note": "Line1\n<img src=x onerror=alert(1)>",
        }
        unsafe_scheme = {
            "platform": "Epic",
            "title": "Bad Scheme",
            "url": "javascript:alert(document.domain)",
            "added_at": "2026-10-10T12:00:00Z",
            "start": "2026-10-09T15:00:00Z",
            "end": "2026-10-16T15:00:00Z",
            "note": "Note",
        }
        md = radar.markdown_games([malicious_active, unsafe_scheme], ["Warn\n<b>tag</b>"])
        self.assertNotIn("<script>", md)
        self.assertNotIn("<a href", md)
        self.assertNotIn("<img", md)
        self.assertNotIn("<b>", md)
        self.assertNotIn("javascript:", md)
        self.assertIn("（链接不可用）", md)
        self.assertIn("%28steam%29%29", md)
        self.assertNotIn(")[Phishing](", md)

    def test_bark_never_leaks_secret_key_in_exceptions(self):
        secret = "SUPER_SECRET_BARK_DEVICE_KEY_999"
        for bad_url in (
            f"https://api.day.app:{secret}",
            f"https://api.day.app/{secret} with space",
            f"https://127.0.0.1/{secret}",
            f"https://169.254.169.254/{secret}",
            f"https://localhost/{secret}",
        ):
            with self.assertRaises(ValueError) as ctx:
                radar.normalize_bark_url(bad_url)
            self.assertNotIn(secret, str(ctx.exception))
            self.assertIsNone(ctx.exception.__cause__)

        http_err = HTTPError(
            f"https://api.day.app/{secret}",
            403,
            "Forbidden",
            hdrs=None,
            fp=io.BytesIO(b""),
        )
        with patch.object(radar, "urlopen", side_effect=http_err):
            with self.assertRaises(RuntimeError) as ctx:
                radar.bark_notify(
                    f"https://api.day.app/{secret}",
                    "t",
                    "b",
                    "https://store.epicgames.com/",
                )
            self.assertNotIn(secret, str(ctx.exception))
            self.assertIn("HTTP 403", str(ctx.exception))
            self.assertIsNone(ctx.exception.__cause__)

        with patch.object(radar, "urlopen", side_effect=InvalidURL(f"bad '/{secret}'")):
            with patch.object(radar.time, "sleep"):
                with self.assertRaises(RuntimeError) as ctx:
                    radar.bark_notify(
                        f"https://api.day.app/{secret}",
                        "t",
                        "b",
                        "https://store.epicgames.com/",
                    )
                self.assertNotIn(secret, str(ctx.exception))
                self.assertIsNone(ctx.exception.__cause__)

        with self.assertRaises(ValueError):
            radar.bark_notify(
                f"https://api.day.app/{secret}",
                "t",
                "b",
                "javascript:alert(1)",
            )

    def test_ntfy_and_fetch_json_transient_retries_and_bounds(self):
        class OkResponse:
            status = 200
            def __init__(self, body=b'{"id":"ok"}'):
                self._body = body
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self, amt=None):
                return self._body if amt is None else self._body[:amt]

        transient_502 = HTTPError("https://ntfy.sh/", 502, "Bad Gateway", None, io.BytesIO(b""))
        topic = "freegame_" + ("k" * 24)
        with (
            patch.object(radar, "urlopen", side_effect=[transient_502, OkResponse()]) as mocked,
            patch.object(radar.time, "sleep") as sleep_mock,
        ):
            radar.ntfy_notify(topic, "标题", "正文", "https://store.epicgames.com/")
            self.assertEqual(mocked.call_count, 2)
            sleep_mock.assert_called_once()

        not_found = HTTPError("https://example.com/api", 404, "Not Found", None, io.BytesIO(b""))
        with (
            patch.object(radar, "urlopen", side_effect=not_found) as mocked_404,
            patch.object(radar.time, "sleep") as sleep_404,
        ):
            with self.assertRaises(RuntimeError):
                radar.fetch_json("https://example.com/api")
            self.assertEqual(mocked_404.call_count, 1)
            sleep_404.assert_not_called()

        oversized = OkResponse(b"x" * (radar.MAX_CATALOG_BYTES + 10))
        with (
            patch.object(radar, "urlopen", return_value=oversized),
            patch.object(radar.time, "sleep"),
        ):
            with self.assertRaises(RuntimeError):
                radar.fetch_json("https://example.com/api")

    def test_epic_null_fields_home_slug_and_duplicate_promo_groups(self):
        item = {
            "id": "abc",
            "title": "Mystery Game",
            "offerMappings": None,
            "catalogNs": {"mappings": None},
            "productSlug": "mystery-game/home",
            "price": {"totalPrice": {"originalPrice": 2000, "discountPrice": 0}},
            "promotions": {
                "promotionalOffers": [
                    None,
                    {"promotionalOffers": [None, {"startDate": "2026-10-09T00:00:00Z", "endDate": "2026-10-16T00:00:00Z"}]},
                    {"promotionalOffers": [{"startDate": "2026-10-10T00:00:00Z", "endDate": "2026-10-17T00:00:00Z"}]},
                ]
            },
        }
        games = radar.parse_epic({"data": {"Catalog": {"searchStore": {"elements": [item]}}}}, NOW, "zh-CN")
        self.assertEqual(len(games), 1)
        self.assertEqual(games[0]["url"], "https://store.epicgames.com/zh-CN/p/mystery-game")

    def test_pruning_preserves_long_running_active_and_drops_garbage(self):
        very_old = (NOW - radar.timedelta(days=200)).isoformat()
        game = {
            "id": "steam:gamerpower:3716",
            "platform": "Steam",
            "title": "Long Running Giveaway",
            "url": "https://www.gamerpower.com/open/long-running",
            "end": "N/A",
            "note": "Test",
        }
        radar.FIRST_SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        radar.FIRST_SEEN_FILE.write_text(
            json.dumps({game["id"]: very_old, "vanished:old": very_old}),
            encoding="utf-8",
        )
        radar.SENT_FILE.write_text(
            json.dumps({
                f"bark:{game['id']}": very_old,
                "bark:vanished:old": very_old,
                "corrupt:key": "not-a-timestamp",
            }),
            encoding="utf-8",
        )
        with (
            patch.object(radar, "collect_games", return_value=([game], [], {"Steam"})),
            patch.object(radar, "bark_notify") as bark,
            patch.dict(os.environ, {"BARK_URL": "https://api.day.app/testkey", "MAX_PUSH": ""}),
        ):
            radar.scan(now=NOW)
            bark.assert_not_called()
        seen = json.loads(radar.FIRST_SEEN_FILE.read_text(encoding="utf-8"))
        self.assertEqual(seen[game["id"]], very_old)
        self.assertNotIn("vanished:old", seen)
        sent = json.loads(radar.SENT_FILE.read_text(encoding="utf-8"))
        self.assertIn(f"bark:{game['id']}", sent)
        self.assertNotIn("bark:vanished:old", sent)
        self.assertNotIn("corrupt:key", sent)

    def test_collect_games_concurrent_and_epic_fallback(self):
        steam_payload = [{
            "id": 99,
            "title": "Concurrent Steam Game",
            "type": "Game",
            "platforms": "Steam",
            "open_giveaway_url": "https://www.gamerpower.com/open/concurrent-steam",
            "description": "Full free game",
            "end_date": "N/A",
        }]
        epic_fallback_payload = [{
            "id": 100,
            "title": "Fallback Epic Game",
            "type": "Game",
            "platforms": "Epic Games Store",
            "open_giveaway_url": "https://www.gamerpower.com/open/fallback-epic",
            "description": "Full free game",
            "end_date": "N/A",
        }]

        def fake_fetch(url):
            if "epicgames.com" in url:
                raise RuntimeError("Epic down")
            if "platform=steam" in url:
                return steam_payload
            return epic_fallback_payload

        with patch.object(radar, "fetch_json", side_effect=fake_fetch):
            games, errors, verified = radar.collect_games(NOW)
        self.assertEqual(verified, {"Steam"})
        self.assertEqual({g["platform"] for g in games}, {"Epic", "Steam"})
        self.assertTrue(any("备用数据源" in e for e in errors))

    def test_cli_test_push_exits_nonzero_without_leaking_secret(self):
        secret = "TOP_SECRET_KEY_12345"
        with (
            patch.dict(os.environ, {"BARK_URL": f"https://api.day.app/{secret}", "NTFY_TOPIC": ""}),
            patch.object(radar, "urlopen", side_effect=URLError("network unreachable")),
            patch.object(radar.time, "sleep"),
            patch.object(sys, "argv", ["radar.py", "--test-push"]),
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            with self.assertRaises(SystemExit) as ctx:
                radar.main()
            self.assertEqual(ctx.exception.code, 1)
            self.assertNotIn(secret, stdout.getvalue())

    def test_ssrf_blocks_cgnat_mapped_ipv6_and_inet_aton_hosts(self):
        secret = "SECRET_DEVICE_KEY_777"
        for bad_host in (
            "100.64.0.1",
            "127.1",
            "2130706433",
            "0x7f000001",
            "0177.0.0.1",
            "[::ffff:127.0.0.1]",
            "[::ffff:100.64.0.1]",
            "intranet",
        ):
            with self.assertRaises(ValueError) as ctx:
                radar.normalize_bark_url(f"https://{bad_host}/{secret}")
            self.assertNotIn(secret, str(ctx.exception))

    def test_transient_outage_does_not_prune_old_active_or_repushe_on_recovery(self):
        very_old = (NOW - radar.timedelta(days=200)).isoformat()
        epic_game = {
            "id": "epic:steady:2026-10-09",
            "platform": "Epic",
            "title": "Steady Epic Game",
            "url": "https://store.epicgames.com/zh-CN/p/steady",
            "start": "2026-10-09T15:00:00+00:00",
            "end": "2026-10-16T15:00:00+00:00",
            "note": "Epic",
        }
        long_steam = {
            "id": "steam:gamerpower:3716",
            "platform": "Steam",
            "title": "Long Running Steam Giveaway",
            "url": "https://www.gamerpower.com/open/long-running",
            "end": "N/A",
            "note": "Steam",
            "added_at": very_old,
            "status": "active",
        }
        radar.CURRENT_FILE.parent.mkdir(parents=True, exist_ok=True)
        radar.CURRENT_FILE.write_text(json.dumps([epic_game, long_steam]), encoding="utf-8")
        radar.FIRST_SEEN_FILE.write_text(
            json.dumps({epic_game["id"]: NOW.isoformat(), long_steam["id"]: very_old}),
            encoding="utf-8",
        )
        radar.SENT_FILE.write_text(
            json.dumps({
                f"bark:{epic_game['id']}": NOW.isoformat(),
                f"bark:{long_steam['id']}": very_old,
            }),
            encoding="utf-8",
        )
        with (
            patch.object(radar, "bark_notify") as bark,
            patch.dict(os.environ, {"BARK_URL": "https://api.day.app/testkey", "MAX_PUSH": "8"}),
        ):
            # Scan 1: Steam source fails transiently while Epic succeeds
            with patch.object(radar, "collect_games", return_value=([epic_game], ["Steam 数据源失败"], {"Epic"})):
                radar.scan(now=NOW)
            # Scan 2: Steam source recovers 6 hours later
            later = NOW + radar.timedelta(hours=6)
            recovered_steam = {k: v for k, v in long_steam.items() if k not in {"added_at", "status"}}
            with patch.object(radar, "collect_games", return_value=([epic_game, recovered_steam], [], {"Epic", "Steam"})):
                radar.scan(now=later)
            bark.assert_not_called()
        seen = json.loads(radar.FIRST_SEEN_FILE.read_text(encoding="utf-8"))
        self.assertEqual(seen[long_steam["id"]], very_old)

    def test_epic_vaulted_mystery_game_and_unrevealed_placeholder(self):
        vaulted_live = {
            "id": "81a75596086e4f83892d91474be74590",
            "title": "Graveyard Keeper",
            "offerType": "OTHERS",
            "productSlug": "graveyard-keeper-fa5116",
            "urlSlug": "holidaysale-mysterygame5-2026",
            "categories": [{"path": "freegames/vaulted"}, {"path": "freegames"}],
            "customAttributes": [
                {"key": "com.epicgames.app.freegames.vault.slug", "value": "free-games"},
                {"key": "com.epicgames.app.productSlug", "value": "graveyard-keeper-fa5116"},
            ],
            "price": {"totalPrice": {"originalPrice": 0, "discountPrice": 0}},
            "promotions": {
                "promotionalOffers": [{
                    "promotionalOffers": [{
                        "startDate": "2026-10-10T00:00:00.000Z",
                        "endDate": "2026-10-11T00:00:00.000Z",
                        "discountSetting": {"discountType": "PERCENTAGE", "discountPercentage": 0},
                    }]
                }]
            },
        }
        vaulted_custom_attr_only = {
            "id": "custom-attr-id",
            "title": "Revealed Custom Attr Game",
            "productSlug": "[]",
            "urlSlug": "holidaysale-mysterygame4-2026",
            "categories": [{"path": "freegames/vaulted"}],
            "customAttributes": [
                {"key": "com.epicgames.app.productSlug", "value": "revealed-game/home"},
            ],
            "price": {"totalPrice": {"originalPrice": 0, "discountPrice": 0}},
            "promotions": {
                "promotionalOffers": [{
                    "promotionalOffers": [{
                        "startDate": "2026-10-10T00:00:00.000Z",
                        "endDate": "2026-10-11T00:00:00.000Z",
                        "discountSetting": {"discountType": "PERCENTAGE", "discountPercentage": 0},
                    }]
                }]
            },
        }
        unrevealed_placeholder = {
            "id": "unrevealed-id",
            "title": "Mystery Game 6 - Holiday Sale 2026",
            "productSlug": "[]",
            "urlSlug": "holidaysale-mysterygame6-2026",
            "categories": [{"path": "freegames/vaulted"}],
            "customAttributes": [
                {"key": "com.epicgames.app.productSlug", "value": "[]"},
            ],
            "price": {"totalPrice": {"originalPrice": 0, "discountPrice": 0}},
            "promotions": {
                "promotionalOffers": [{
                    "promotionalOffers": [{
                        "startDate": "2026-10-10T00:00:00.000Z",
                        "endDate": "2026-10-11T00:00:00.000Z",
                        "discountSetting": {"discountType": "PERCENTAGE", "discountPercentage": 0},
                    }]
                }]
            },
        }
        partial_discount_vault = {
            "id": "partial-discount",
            "title": "Not Free Vault",
            "productSlug": "not-free-vault",
            "categories": [{"path": "freegames/vaulted"}],
            "price": {"totalPrice": {"originalPrice": 0, "discountPrice": 0}},
            "promotions": {
                "promotionalOffers": [{
                    "promotionalOffers": [{
                        "startDate": "2026-10-10T00:00:00.000Z",
                        "endDate": "2026-10-11T00:00:00.000Z",
                        "discountSetting": {"discountType": "PERCENTAGE", "discountPercentage": 50},
                    }]
                }]
            },
        }
        data = {"data": {"Catalog": {"searchStore": {"elements": [
            vaulted_live,
            vaulted_custom_attr_only,
            unrevealed_placeholder,
            partial_discount_vault,
            epic_offer("Always Free F2P", "f2p-1", original=0),
        ]}}}}
        games = radar.parse_epic(data, NOW, "zh-CN")
        self.assertEqual({g["title"] for g in games}, {"Graveyard Keeper", "Revealed Custom Attr Game"})
        by_title = {g["title"]: g for g in games}
        self.assertEqual(by_title["Graveyard Keeper"]["url"], "https://store.epicgames.com/zh-CN/p/graveyard-keeper-fa5116")
        self.assertEqual(by_title["Revealed Custom Attr Game"]["url"], "https://store.epicgames.com/zh-CN/p/revealed-game")

    def test_epic_link_bundles_and_rejects_placeholder_url_slugs(self):
        bundle_item = {
            "title": "Fallout Classic Collection",
            "offerType": "BUNDLE",
            "offerMappings": [{"pageSlug": "fallout-classic-collection", "pageType": "bundle"}],
        }
        self.assertEqual(
            radar.epic_link(bundle_item, "zh-CN"),
            "https://store.epicgames.com/zh-CN/bundles/fallout-classic-collection",
        )
        mystery_urlslug_only = {
            "title": "Mystery Title",
            "productSlug": "[]",
            "urlSlug": "holidaysale-mysterygame5-2026",
        }
        self.assertIn("/browse?", radar.epic_link(mystery_urlslug_only, "zh-CN"))
        hex_urlslug_only = {
            "title": "Hex Slug Game",
            "productSlug": None,
            "urlSlug": "0123456789abcdef0123456789abcdef",
        }
        self.assertIn("/browse?", radar.epic_link(hex_urlslug_only, "zh-CN"))

    def test_epic_host_fallback_and_cn_region_lock_us_supplement(self):
        cn_offer = epic_offer("Shared Game", "shared-1")
        us_only_offer = epic_offer("US Only AAA", "us-only-1")
        us_only_offer["productSlug"] = "us-only-aaa"

        def fake_fetch(url):
            if "store-site-backend-static-ipv4.ak.epicgames.com" in url and "country=CN" in url:
                raise RuntimeError("ipv4 edge hiccup")
            if "store-site-backend-static.ak.epicgames.com" in url and "country=CN" in url:
                return {"data": {"Catalog": {"searchStore": {"elements": [cn_offer]}}}}
            if "epicgames.com" in url and "country=US" in url:
                return {"data": {"Catalog": {"searchStore": {"elements": [cn_offer, us_only_offer]}}}}
            if "store.steampowered.com" in url:
                return {"results_html": ""}
            return []

        with patch.object(radar, "fetch_json", side_effect=fake_fetch):
            games, errors, verified = radar.collect_games(NOW)
        self.assertEqual(verified, {"Epic", "Steam"})
        self.assertEqual(errors, [])
        by_title = {g["title"]: g for g in games}
        self.assertEqual(set(by_title), {"Shared Game", "US Only AAA"})
        self.assertNotIn("暂未开放", by_title["Shared Game"]["note"])
        self.assertIn("CN 地区暂未开放", by_title["US Only AAA"]["note"])

    def test_epic_official_zero_games_crosschecks_gamerpower_and_skips_mobile_only(self):
        gp_epic = [
            {
                "id": 3901,
                "title": "Graveyard Keeper (Epic Games) Giveaway",
                "type": "Game",
                "status": "Active",
                "platforms": "PC, Epic Games Store",
                "open_giveaway_url": "https://www.gamerpower.com/open/graveyard-keeper",
                "description": "Free on Epic",
                "end_date": "2026-10-12 23:59:00",
            },
            {
                "id": 3889,
                "title": "The Dark Meadow (Mobile) Giveaway",
                "type": "Game",
                "status": "Active",
                "platforms": "Epic Games Store, Android, iOS",
                "open_giveaway_url": "https://www.gamerpower.com/open/dark-meadow",
                "description": "Mobile only",
                "end_date": "2026-10-12 23:59:00",
            },
        ]

        def fake_fetch(url):
            if "epicgames.com" in url:
                return {"data": {"Catalog": {"searchStore": {"elements": []}}}}
            if "platform=epic-games-store" in url:
                return gp_epic
            if "store.steampowered.com" in url:
                return {"results_html": ""}
            return []

        with patch.object(radar, "fetch_json", side_effect=fake_fetch):
            games, errors, verified = radar.collect_games(NOW)
        self.assertEqual(verified, {"Steam"})
        self.assertEqual([g["id"] for g in games], ["epic:gamerpower:3901"])
        self.assertTrue(any("未解析到有效限免" in e for e in errors))

    def test_gamerpower_empty_dict_inactive_and_epic_games_fingerprint(self):
        empty_payload = {"status": 0, "status_message": "No active giveaways available at the moment."}
        self.assertEqual(radar.parse_gamerpower(empty_payload, "Steam"), [])
        with self.assertRaises(ValueError):
            radar.parse_gamerpower({"status": 1, "error": "bad"}, "Steam")

        items = [
            {
                "id": 1,
                "title": "Active Game (Steam) Giveaway",
                "type": "Game",
                "status": "Active",
                "platforms": "PC, Steam",
                "open_giveaway_url": "https://www.gamerpower.com/open/active",
            },
            {
                "id": 2,
                "title": "Expired Game (Steam) Giveaway",
                "type": "Game",
                "status": "Expired",
                "platforms": "PC, Steam",
                "open_giveaway_url": "https://www.gamerpower.com/open/expired",
            },
        ]
        self.assertEqual([g["id"] for g in radar.parse_gamerpower(items, "Steam")], ["steam:gamerpower:1"])

        official_epic = {"platform": "Epic", "title": "Graveyard Keeper"}
        gp_epic = {"platform": "Epic", "title": "Graveyard Keeper (Epic Games) Giveaway"}
        self.assertEqual(radar.game_fingerprint(official_epic), radar.game_fingerprint(gp_epic))

    def test_steam_store_official_parser_and_gamerpower_outage_resilience(self):
        steam_html = (
            '<a href="https://store.steampowered.com/app/24010/Train/" data-ds-appid="24010" '
            'class="search_result_row ds_collapse_flag">'
            '<span class="title">Train Simulator Classic</span>'
            '<div class="discount_block search_discount_block" data-price-final="599" data-discount="80"></div>'
            '</a>'
            '<a href="https://store.steampowered.com/app/400/Portal/" data-ds-appid="400" '
            'class="search_result_row ds_collapse_flag">'
            '<span class="title">Portal &amp; Friends</span>'
            '<div class="discount_block search_discount_block" data-price-final="0" data-discount="100"></div>'
            '</a>'
        )
        parsed = radar.parse_steam_store_search({"results_html": steam_html})
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["id"], "steam:store:400")
        self.assertEqual(parsed[0]["title"], "Portal & Friends")
        self.assertEqual(parsed[0]["url"], "https://store.steampowered.com/app/400/")

        def fake_fetch(url):
            if "epicgames.com" in url:
                return {"data": {"Catalog": {"searchStore": {"elements": [epic_offer("Epic Game", "e1")]}}}}
            if "store.steampowered.com" in url:
                return {"results_html": steam_html}
            raise RuntimeError("GamerPower down")

        with patch.object(radar, "fetch_json", side_effect=fake_fetch):
            games, errors, verified = radar.collect_games(NOW)
        self.assertEqual(verified, {"Epic"})
        self.assertIn("steam:store", verified.sources)
        self.assertNotIn("steam:gamerpower", verified.sources)
        self.assertIn("steam:store:400", {g["id"] for g in games})
        self.assertTrue(any("Steam 数据源失败" in e for e in errors))

    def test_reconcile_cross_source_fallback_and_recovery_preserves_state(self):
        official = {
            "id": "epic:81a755:2026-10-09",
            "platform": "Epic",
            "title": "Graveyard Keeper",
            "url": "https://store.epicgames.com/zh-CN/p/graveyard-keeper-fa5116",
            "start": "2026-10-09T16:00:00+00:00",
            "end": "2026-10-16T16:00:00+00:00",
            "note": "Epic 官方",
            "added_at": "2026-10-09T17:00:00+00:00",
        }
        fallback = {
            "id": "epic:gamerpower:3901",
            "platform": "Epic",
            "title": "Graveyard Keeper (Epic Games) Giveaway",
            "url": "https://www.gamerpower.com/open/graveyard-keeper",
            "end": "2026-10-16 23:59:00",
            "note": "GamerPower",
            "added_at": NOW.isoformat(),
        }
        radar.CURRENT_FILE.parent.mkdir(parents=True, exist_ok=True)
        radar.CURRENT_FILE.write_text(json.dumps([official]), encoding="utf-8")
        # Step 1: Epic official fails, GamerPower fallback returns the same game
        active, expired = radar.reconcile_games([fallback], NOW, radar.VerifiedPlatforms({"Steam"}, {"steam:gamerpower"}))
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["id"], fallback["id"])
        self.assertEqual(active[0]["status"], "active")
        self.assertEqual(active[0]["added_at"], official["added_at"])
        self.assertEqual(expired, [])
        radar.save_json(radar.CURRENT_FILE, active)

        # Step 2: Epic official recovers on the next scan
        recovered = dict(official, added_at=(NOW + radar.timedelta(hours=4)).isoformat())
        active2, expired2 = radar.reconcile_games(
            [recovered],
            NOW + radar.timedelta(hours=4),
            radar.VerifiedPlatforms({"Epic", "Steam"}, {"epic:official", "steam:gamerpower"}),
        )
        self.assertEqual(len(active2), 1)
        self.assertEqual(active2[0]["id"], official["id"])
        self.assertEqual(active2[0]["added_at"], official["added_at"])
        self.assertEqual(expired2, [])

    def test_fetch_json_retries_cloudflare_522_and_decodes_gzip(self):
        gz_payload = gzip.compress(b'[{"id": 1}]')

        class GzResponse:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self, amt=None):
                return gz_payload if amt is None else gz_payload[:amt]

        cf_522 = HTTPError("https://www.gamerpower.com/api/giveaways", 522, "Timed Out", None, io.BytesIO(b""))
        with (
            patch.object(radar, "urlopen", side_effect=[cf_522, GzResponse()]) as mocked,
            patch.object(radar.time, "sleep") as sleep_mock,
        ):
            data = radar.fetch_json("https://www.gamerpower.com/api/giveaways")
            self.assertEqual(data, [{"id": 1}])
            self.assertEqual(mocked.call_count, 2)
            sleep_mock.assert_called_once()

    def test_normalize_bark_chinese_placeholders_and_rejects_missing_key(self):
        self.assertEqual(
            radar.normalize_bark_url("https://api.day.app/mykey/推送标题/这里改成你自己的推送内容?ttl=600"),
            "https://api.day.app/mykey",
        )
        self.assertEqual(
            radar.normalize_bark_url("https://api.day.app/mykey/Title/Body"),
            "https://api.day.app/mykey",
        )
        with self.assertRaises(ValueError):
            radar.normalize_bark_url("https://api.day.app/title/body")


if __name__ == "__main__":
    unittest.main()
