"""Tests for scripts/fetch.py against a simulated Riot API. Nothing here touches the network."""

import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import fetch  # noqa: E402

KEY = "RGAPI-TEST-KEY-DO-NOT-LEAK"
NOW = 1_796_000_000  # late November 2026
DAY = 86400
CONFIG = {
    "region": "euw1",
    "routing": "europe",
    "seasonStart": "2026-01-08",
    "accounts": [
        {"gameName": "Alpha", "tagLine": "Athen", "epithet": "First", "seedPeak": {"tier": "DIAMOND", "rank": "IV", "lp": 95}},
        {"gameName": "Beta", "tagLine": "Athen", "epithet": "Second"},
    ],
}


def static_fetch(url):
    if url.endswith("versions.json"):
        return ["16.1.1", "16.0.1"]
    return {"data": {
        "Ahri": {"id": "Ahri", "name": "Ahri"},
        "Fiddlesticks": {"id": "Fiddlesticks", "name": "Fiddlesticks"},
        "MissFortune": {"id": "MissFortune", "name": "Miss Fortune"},
        "Jinx": {"id": "Jinx", "name": "Jinx"},
    }}


def make_match(match_id, puuid, start, win=True, champ="Ahri", pos="MIDDLE", k=5, d=2, a=7,
               queue=420, remake=False, duration=1800, cs=150, jungle=10):
    me = {
        "puuid": puuid, "teamId": 100, "win": win, "championName": champ, "teamPosition": pos,
        "kills": k, "deaths": d, "assists": a, "totalMinionsKilled": cs, "neutralMinionsKilled": jungle,
        "totalDamageDealtToChampions": 21500, "visionScore": 30, "gameEndedInEarlySurrender": remake,
    }
    mates = [{"puuid": f"mate{i}", "teamId": 100, "kills": 5} for i in range(4)]  # 20 teammate kills
    foes = [{"puuid": f"foe{i}", "teamId": 200, "kills": 4} for i in range(5)]
    return {"info": {"queueId": queue, "gameDuration": duration, "gameStartTimestamp": start * 1000,
                     "participants": [me] + mates + foes}}


class World:
    """What the pretend Riot servers know."""

    def __init__(self):
        self.accounts = {}   # "Name#Tag" -> {"puuid", "league", "ids"}
        self.matches = {}    # match id -> JSON
        self.calls = []      # every URL requested
        self.headers = []    # every header dict used
        self.script = []     # (status, headers) answers to give before behaving normally

    def add_account(self, riot_id, puuid, tier="GOLD", rank="II", lp=50, wins=10, losses=8):
        self.accounts[riot_id] = {
            "puuid": puuid, "ids": [],
            "league": [
                {"queueType": "RANKED_FLEX_SR", "tier": "SILVER", "rank": "I", "leaguePoints": 1, "wins": 1, "losses": 1},
                {"queueType": "RANKED_SOLO_5x5", "tier": tier, "rank": rank, "leaguePoints": lp,
                 "wins": wins, "losses": losses, "hotStreak": False},
            ],
        }

    def add_match(self, riot_id, match_id, start, **kwargs):
        account = self.accounts[riot_id]
        self.matches[match_id] = make_match(match_id, account["puuid"], start, **kwargs)
        account["ids"].append((start, match_id))
        account["ids"].sort(reverse=True)

    def answer(self, url):
        parsed = urllib.parse.urlparse(url)
        path, query = parsed.path, urllib.parse.parse_qs(parsed.query)
        if path.startswith("/riot/account/v1/accounts/by-riot-id/"):
            name, tag = (urllib.parse.unquote(p) for p in path.rsplit("/", 2)[-2:])
            account = self.accounts.get(f"{name}#{tag}")
            return (200, {"puuid": account["puuid"]}) if account else (404, None)
        if path.startswith("/lol/league/v4/entries/by-puuid/"):
            puuid = path.rsplit("/", 1)[-1]
            for account in self.accounts.values():
                if account["puuid"] == puuid:
                    return 200, account["league"]
            return 404, None
        if path.endswith("/ids"):
            puuid = path.split("/")[-2]
            assert query["queue"] == ["420"], "only ranked Solo/Duo may be requested"
            start, count = int(query["start"][0]), int(query["count"][0])
            floor = int(query["startTime"][0])
            for account in self.accounts.values():
                if account["puuid"] == puuid:
                    ids = [m for t, m in account["ids"] if t >= floor]
                    return 200, ids[start:start + count]
            return 200, []
        if path.startswith("/lol/match/v5/matches/"):
            match = self.matches.get(path.rsplit("/", 1)[-1])
            return (200, match) if match else (404, None)
        raise AssertionError(f"unexpected request {url}")


class FakeClient(fetch.RiotClient):
    def __init__(self, world, **kwargs):
        super().__init__(KEY, "europe", "euw1", limiter=fetch.RateLimiter(per_window=10_000, per_second=10_000))
        self.world = world

    def _request(self, url):
        self.world.calls.append(url)
        self.world.headers.append({"X-Riot-Token": self.api_key})
        if self.world.script:
            status, headers = self.world.script.pop(0)
            return status, None, headers
        status, data = self.world.answer(url)
        return status, data, {}


def season_world():
    world = World()
    world.add_account("Alpha#Athen", "P-ALPHA", tier="DIAMOND", rank="IV", lp=40, wins=30, losses=25)
    world.add_account("Beta#Athen", "P-BETA", tier="EMERALD", rank="IV", lp=12, wins=3, losses=1)
    base = NOW - 40 * DAY
    # Alpha: 25 games, a win every other game, oldest first. Champion changes now and then.
    for i in range(25):
        champ = "Ahri" if i % 3 else "MissFortune"
        world.add_match("Alpha#Athen", f"EUW1_A{i:03d}", base + i * DAY, win=(i % 2 == 0), champ=champ,
                        pos="MIDDLE" if champ == "Ahri" else "BOTTOM")
    # a remake that must not count, and a game with Fiddlesticks (Riot spells it FiddleSticks)
    world.add_match("Alpha#Athen", "EUW1_A900", base + 25 * DAY + 5, win=False, remake=True, duration=200)
    world.add_match("Alpha#Athen", "EUW1_A901", NOW - 2 * 3600, win=True, champ="FiddleSticks", pos="JUNGLE",
                    k=0, d=0, a=9, duration=1500)
    for i in range(3):
        world.add_match("Beta#Athen", f"EUW1_B{i:03d}", NOW - (3 - i) * DAY, win=(i != 1), champ="Jinx", pos="BOTTOM")
    return world


class TestPipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def run_once(self, world, now=NOW, config=CONFIG):
        with contextlib.redirect_stdout(io.StringIO()):
            return fetch.run(FakeClient(world), config, self.root, now, static_fetch)

    def test_first_run_builds_everything_the_page_needs(self):
        world = season_world()
        out = self.run_once(world)
        self.assertEqual(out["ddragonVersion"], "16.1.1")
        alpha, beta = out["accounts"]
        self.assertEqual(alpha["riotId"], "Alpha#Athen")
        self.assertEqual(alpha["rank"]["tier"], "DIAMOND")
        self.assertEqual(alpha["rank"]["division"], "IV")
        self.assertEqual(alpha["rank"]["lp"], 40)
        # Flex queue data must never leak in
        self.assertNotEqual(alpha["rank"]["lp"], 1)

        # 25 normal games + 1 more; the remake is excluded
        self.assertEqual(alpha["season"]["games"], 26)
        self.assertEqual(alpha["backfill"], {"pending": 0, "total": 27})
        self.assertEqual(len(alpha["last20"]), 20)
        self.assertEqual(alpha["recent20"]["games"], 20)

        # last 3 games: newest first, with a full statline
        self.assertEqual(len(alpha["last3"]), 3)
        newest = alpha["last3"][0]
        self.assertEqual(newest["champ"], "Fiddlesticks")  # Riot sends "FiddleSticks"; the icon file is "Fiddlesticks"
        self.assertEqual(newest["name"], "Fiddlesticks")
        self.assertEqual(newest["role"], "Jungle")
        self.assertTrue(newest["win"])
        self.assertEqual((newest["k"], newest["de"], newest["a"]), (0, 0, 9))
        self.assertEqual(newest["cs"], 160)       # lane minions + jungle monsters
        self.assertEqual(newest["dmg"], 21500)
        self.assertEqual(newest["kp"], 45)        # 9 of the team's 20 kills
        self.assertEqual(newest["vis"], 30)
        self.assertEqual(newest["dur"], 1500)
        self.assertGreater(alpha["last3"][0]["t"], alpha["last3"][1]["t"])
        self.assertGreater(alpha["last3"][1]["t"], alpha["last3"][2]["t"])

        # Past 7 days: only the game from two hours ago
        self.assertEqual([(c["champ"], c["w"], c["l"]) for c in alpha["week"]], [("Fiddlesticks", 1, 0)])

        # Most played: Ahri leads, with display names for champions Data Dragon knows
        top = alpha["mostPlayed"]
        self.assertEqual(top[0]["champ"], "Ahri")
        self.assertEqual(top[0]["w"] + top[0]["l"], 16)
        self.assertEqual(top[1]["name"], "Miss Fortune")
        self.assertLessEqual(len(top), 3)

        # Season record: one point per game, ends at wins minus losses
        self.assertEqual(len(alpha["netWins"]), 26)
        wins, games = alpha["season"]["wins"], alpha["season"]["games"]
        self.assertEqual((wins, games), (14, 26))
        self.assertEqual(alpha["netWins"][-1][1], wins - (games - wins))
        times = [p[0] for p in alpha["netWins"]]
        self.assertEqual(times, sorted(times))

        # Peak comes from the seed (Diamond IV 95 LP) because it is higher than the current 40 LP
        self.assertEqual(alpha["peak"], {"tier": "DIAMOND", "division": "IV", "lp": 95})
        self.assertEqual(alpha["roles"], ["Mid", "Bot"])

        # One snapshot on the first run
        self.assertEqual(len(alpha["history"]), 1)
        self.assertEqual(alpha["history"][0]["t"], NOW)
        self.assertEqual(beta["season"]["games"], 3)
        self.assertEqual(beta["peak"]["tier"], "EMERALD")

        # data.json on disk is the same thing
        on_disk = json.loads((self.root / "site" / "data.json").read_text())
        self.assertEqual(on_disk, json.loads(json.dumps(out)))

    def test_only_ranked_solo_duo_is_requested(self):
        world = season_world()
        self.run_once(world)
        id_calls = [u for u in world.calls if u.endswith("/ids") or "/ids?" in u]
        self.assertTrue(id_calls)
        for url in id_calls:
            self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["queue"], ["420"])
        # Match-V5 from a different queue is dropped even if it slips through
        world.add_match("Beta#Athen", "EUW1_B777", NOW - 3600, queue=440)
        out = self.run_once(world)
        self.assertEqual(out["accounts"][1]["season"]["games"], 3)

    def test_key_is_sent_in_the_header_and_never_written_to_disk(self):
        world = season_world()
        self.run_once(world)
        self.assertTrue(all(h["X-Riot-Token"] == KEY for h in world.headers))
        self.assertFalse(any(KEY in url for url in world.calls))
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(KEY, path.read_text(), path)

    def test_second_run_only_fetches_what_is_new_and_extends_history(self):
        world = season_world()
        self.run_once(world)
        world.calls.clear()

        world.add_match("Alpha#Athen", "EUW1_A950", NOW + 600, win=False, champ="Ahri")
        world.accounts["Alpha#Athen"]["league"][1].update({"leaguePoints": 22, "wins": 31, "losses": 26})
        out = self.run_once(world, now=NOW + 1800)

        detail_calls = [u for u in world.calls if "/lol/match/v5/matches/EUW1_" in u]
        self.assertEqual(len(detail_calls), 1)
        self.assertTrue(detail_calls[0].endswith("EUW1_A950"))
        # one id page per account, since page one already contains known games
        id_calls = [u for u in world.calls if "/ids?" in u]
        self.assertEqual(len(id_calls), 2)

        alpha = out["accounts"][0]
        self.assertEqual(alpha["season"]["games"], 27)
        self.assertEqual([h["lp"] for h in alpha["history"]], [40, 22])
        self.assertEqual(alpha["history"][1]["t"], NOW + 1800)
        self.assertFalse(alpha["last3"][0]["win"])

        # a run with no changes adds no snapshot
        out = self.run_once(world, now=NOW + 3600)
        self.assertEqual(len(out["accounts"][0]["history"]), 2)
        self.assertEqual(len(out["accounts"][1]["history"]), 1)

    def test_backfill_spreads_over_runs(self):
        world = World()
        world.add_account("Alpha#Athen", "P-ALPHA")
        for i in range(250):
            world.add_match("Alpha#Athen", f"EUW1_{i:04d}", NOW - 100 * DAY + i * 3600, win=(i % 3 != 0))
        config = {**CONFIG, "accounts": [CONFIG["accounts"][0]]}
        with mock.patch.object(fetch, "MAX_NEW_MATCHES", 100):
            out = self.run_once(world, config=config)
            alpha = out["accounts"][0]
            self.assertEqual(alpha["backfill"], {"pending": 150, "total": 250})
            self.assertEqual(alpha["season"]["games"], 100)
            # newest games come first, so the visible streak is the real recent one
            self.assertEqual(alpha["last3"][0]["t"], NOW - 100 * DAY + 249 * 3600)
            id_pages = [u for u in world.calls if "/ids?" in u]
            self.assertEqual(len(id_pages), 3)
            self.run_once(world, config=config)
            out = self.run_once(world, config=config)
        alpha = out["accounts"][0]
        self.assertEqual(alpha["backfill"], {"pending": 0, "total": 250})
        self.assertEqual(alpha["season"]["games"], 250)
        self.assertEqual(len(alpha["netWins"]), 250)

    def test_unknown_account_is_reported_and_others_still_work(self):
        world = season_world()
        config = {**CONFIG, "accounts": CONFIG["accounts"] + [{"gameName": "Ghost", "tagLine": "Athen", "epithet": "Nobody"}]}
        out = self.run_once(world, config=config)
        ghost = out["accounts"][2]
        self.assertIn("Ghost#Athen", ghost["error"])
        self.assertIsNone(ghost["rank"])
        self.assertEqual(ghost["season"], None)
        self.assertEqual(out["accounts"][0]["error"], None)

    def test_failed_refresh_keeps_showing_the_last_known_rank(self):
        world = season_world()
        self.run_once(world)
        del world.accounts["Beta#Athen"]  # now looks "not found"
        out = self.run_once(world, now=NOW + 1800)
        beta = out["accounts"][1]
        self.assertTrue(beta["error"])
        self.assertEqual((beta["rank"]["tier"], beta["rank"]["division"], beta["rank"]["lp"]), ("EMERALD", "IV", 12))
        self.assertEqual(beta["rank"]["wins"], 3)

    def test_unranked_account_has_no_rank_but_has_a_page_entry(self):
        world = World()
        world.add_account("Beta#Athen", "P-BETA")
        world.accounts["Beta#Athen"]["league"] = []
        config = {**CONFIG, "accounts": [CONFIG["accounts"][1]]}
        out = self.run_once(world, config=config)
        beta = out["accounts"][0]
        self.assertIsNone(beta["rank"])
        self.assertEqual(beta["history"], [])
        self.assertEqual(beta["last3"], [])
        self.assertEqual(beta["netWins"], [])

    def test_puuid_is_looked_up_every_run_and_not_stored(self):
        world = season_world()
        self.run_once(world)
        for path in self.root.joinpath("state").glob("*.json"):
            self.assertNotIn("P-ALPHA", path.read_text(), path)
        world.calls.clear()
        self.run_once(world)
        self.assertEqual(len([u for u in world.calls if "/by-riot-id/" in u]), 2)

    def test_server_errors_stop_early_and_leave_games_for_next_run(self):
        world = World()
        world.add_account("Alpha#Athen", "P-ALPHA")
        for i in range(6):
            world.add_match("Alpha#Athen", f"EUW1_{i}", NOW - (10 - i) * DAY)
        config = {**CONFIG, "accounts": [CONFIG["accounts"][0]]}
        original = World.answer

        def flaky(self, url):
            if "/lol/match/v5/matches/EUW1_" in url and not self.healed:
                return 503, None
            return original(self, url)

        world.healed = False
        with mock.patch.object(World, "answer", flaky), mock.patch.object(fetch.time, "sleep"):
            out = self.run_once(world, config=config)
        alpha = out["accounts"][0]
        self.assertEqual(alpha["season"], None)
        self.assertEqual(alpha["backfill"]["pending"], 6)
        # state was still saved and nothing was marked as permanently missing
        saved = json.loads((self.root / "state" / "matches.json").read_text())
        self.assertEqual(saved["Alpha#Athen"]["missing"], [])
        world.healed = True
        out = self.run_once(world, config=config)
        self.assertEqual(out["accounts"][0]["season"]["games"], 6)
        self.assertEqual(out["accounts"][0]["backfill"]["pending"], 0)


class TestClient(unittest.TestCase):
    def test_429_waits_for_retry_after_then_succeeds(self):
        world = season_world()
        world.script = [(429, {"Retry-After": "7"})]
        client = FakeClient(world)
        with mock.patch.object(fetch.time, "sleep") as sleep, contextlib.redirect_stdout(io.StringIO()):
            data = client.get("europe", "/riot/account/v1/accounts/by-riot-id/Alpha/Athen")
        self.assertEqual(data, {"puuid": "P-ALPHA"})
        sleep.assert_called_once_with(8)
        self.assertEqual(len(world.calls), 2)

    def test_429_without_retry_after_header_still_backs_off(self):
        world = season_world()
        world.script = [(429, {})]
        client = FakeClient(world)
        with mock.patch.object(fetch.time, "sleep") as sleep, contextlib.redirect_stdout(io.StringIO()):
            client.get("europe", "/riot/account/v1/accounts/by-riot-id/Alpha/Athen")
        sleep.assert_called_once_with(11)

    def test_404_returns_none(self):
        client = FakeClient(season_world())
        self.assertIsNone(client.get("europe", "/riot/account/v1/accounts/by-riot-id/Nobody/Athen"))

    def test_rejected_key_raises_auth_error(self):
        for status in (401, 403):
            world = season_world()
            world.script = [(status, {})]
            with self.assertRaises(fetch.AuthError) as ctx:
                FakeClient(world).get("europe", "/anything")
            self.assertIn("24 hours", str(ctx.exception))

    def test_names_with_spaces_and_unicode_are_encoded(self):
        world = World()
        world.add_account("Spaced Name#Ünï", "P-X")
        client = FakeClient(world)
        with contextlib.redirect_stdout(io.StringIO()):
            found = fetch.refresh_account(client, {"gameName": "Spaced Name", "tagLine": "Ünï"}, {}, {}, 0, NOW)
        self.assertEqual(found[0], "P-X")
        self.assertNotIn(" ", world.calls[0])

    def test_unexpected_status_is_an_error(self):
        world = season_world()
        world.script = [(400, {})]
        with self.assertRaises(RuntimeError):
            FakeClient(world).get("europe", "/anything")


class TestMain(unittest.TestCase):
    def test_rejected_key_exits_with_failure_and_a_github_error_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "accounts.json").write_text(json.dumps(CONFIG))
            out = io.StringIO()
            real_run = fetch.run  # keep Data Dragon lookups off the network
            with mock.patch.dict(os.environ, {"RIOT_API_KEY": KEY}), \
                    mock.patch.object(sys, "argv", ["fetch.py", "--root", tmp]), \
                    mock.patch.object(fetch.RiotClient, "_request", return_value=(403, None, {})), \
                    mock.patch.object(fetch, "run", lambda c, cfg, root, now: real_run(c, cfg, root, now, lambda url: None)), \
                    contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
                fetch.main()
            self.assertEqual(ctx.exception.code, 1)
            self.assertIn("::error::", out.getvalue())
            self.assertNotIn(KEY, out.getvalue())
            self.assertFalse((Path(tmp) / "site" / "data.json").exists())

    def test_missing_key_exits_with_instructions(self):
        env = {k: v for k, v in os.environ.items() if k != "RIOT_API_KEY"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, "argv", ["fetch.py"]):
            with self.assertRaises(SystemExit) as ctx:
                fetch.main()
        self.assertIn("RIOT_API_KEY", str(ctx.exception.code))


class TestRateLimiter(unittest.TestCase):
    def test_blocks_once_the_window_is_full(self):
        limiter = fetch.RateLimiter(per_window=3, window=0.6, per_second=1000)
        start = time.monotonic()
        for _ in range(3):
            limiter.wait()
        self.assertLess(time.monotonic() - start, 0.3)
        limiter.wait()  # the fourth has to wait for the first to leave the window
        self.assertGreaterEqual(time.monotonic() - start, 0.55)

    def test_per_second_cap(self):
        limiter = fetch.RateLimiter(per_window=1000, window=60, per_second=2)
        start = time.monotonic()
        for _ in range(3):
            limiter.wait()
        self.assertGreaterEqual(time.monotonic() - start, 0.9)


class TestHelpers(unittest.TestCase):
    def test_abs_lp_ladder(self):
        self.assertEqual(fetch.abs_lp("IRON", "IV", 0), 0)
        self.assertEqual(fetch.abs_lp("GOLD", "II", 50), 1450)
        self.assertEqual(fetch.abs_lp("DIAMOND", "I", 99), 2799)
        self.assertEqual(fetch.abs_lp("MASTER", "I", 120), 2920)
        self.assertEqual(fetch.abs_lp("CHALLENGER", "I", 900), 3700)

    def test_to_record_handles_remakes_and_milliseconds(self):
        record = fetch.to_record(make_match("x", "me", 1_700_000_000, remake=True), "me")
        self.assertTrue(record["rm"])
        old = make_match("y", "me", 1_700_000_000, duration=1_800_000)
        self.assertEqual(fetch.to_record(old, "me")["dur"], 1800)
        self.assertIsNone(fetch.to_record(make_match("z", "me", 1), "someone-else"))
        self.assertIsNone(fetch.to_record(make_match("q", "me", 1, queue=450), "me"))

    def test_summarize(self):
        games = [dict(win=True, k=10, de=0, a=5, kp=60, dur=1800), dict(win=False, k=0, de=5, a=0, kp=0, dur=1200)]
        s = fetch.summarize(games)
        self.assertEqual((s["games"], s["wins"], s["wr"]), (2, 1, 50.0))
        self.assertEqual(s["kda"], 3.0)
        self.assertEqual(s["kp"], 30.0)
        self.assertEqual(s["len"], 1500)
        self.assertIsNone(fetch.summarize([]))

    def test_peak_picks_the_highest_rank(self):
        best = fetch.best_rank([
            {"tier": "GOLD", "division": "I", "lp": 98},
            {"tier": "PLATINUM", "division": "IV", "lp": 0},
            None,
            {"tier": "GOLD", "division": "I", "lp": 99},
        ])
        self.assertEqual((best["tier"], best["lp"]), ("PLATINUM", 0))


if __name__ == "__main__":
    unittest.main()
