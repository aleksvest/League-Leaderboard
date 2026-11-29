#!/usr/bin/env python3
"""Road to Masters: fetch ranked Solo/Duo data from the Riot API.

Reads accounts.json, calls the Riot API (Account-V1, League-V4, Match-V5) and writes:

  site/data.json    what the web page reads (rebuilt on every run)
  state/*.json      memory between runs (matches already fetched, LP snapshots)

Only ranked Solo/Duo is used: League-V4 entries for RANKED_SOLO_5x5 and Match-V5
games from queue 420. The page has two views: the whole season (games since seasonStart) and
the challenge (games since challengeStart in accounts.json, with LP changes measured from then).

The API key is read from the RIOT_API_KEY environment variable. It is never written to disk.
"""

import argparse
import collections
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SOLO_QUEUE_ID = 420
SOLO_LEAGUE = "RANKED_SOLO_5x5"

TIER_BASE = {
    "IRON": 0, "BRONZE": 400, "SILVER": 800, "GOLD": 1200,
    "PLATINUM": 1600, "EMERALD": 2000, "DIAMOND": 2400,
}
DIVISION = {"IV": 0, "III": 100, "II": 200, "I": 300}
MASTER_FLOOR = 2800

ROLE_NAMES = {"TOP": "Top", "JUNGLE": "Jungle", "MIDDLE": "Mid", "BOTTOM": "Bot", "UTILITY": "Support"}
CHAMPION_ALIASES = {"FiddleSticks": "Fiddlesticks"}

# A development key allows 100 requests per 2 minutes and 20 per second. Stay just under.
MAX_PER_WINDOW = int(os.environ.get("RIOT_MAX_REQUESTS", "95"))
WINDOW_SECONDS = 120
MAX_PER_SECOND = 18
# New match details fetched per run. The first runs back-fill the season, a few hundred at a time.
MAX_NEW_MATCHES = int(os.environ.get("RIOT_MAX_NEW_MATCHES", "300"))
CHUNK = 10
# Games in each account's match history in data.json (the page shows as many as fit).
MATCH_HISTORY = 20
# Runs come every 5 minutes. An account's game list is only fetched when it may have changed: the win/loss count
# moved, the account played within RECENT_PLAY seconds (Riot lists a game a few minutes after it ends), or in one
# 10-minute window an hour as a safety net.
RECENT_PLAY = 3600
# A game is matched to the LP reading that first counted it. It must have ended after the previous reading (or at
# most LINK_BEFORE seconds before it, when Riot updated the counts late) and by the reading (plus LINK_AFTER).
LINK_BEFORE = 180
LINK_AFTER = 120


def log(message):
    print(message, flush=True)


def abs_lp(tier, division, lp):
    """Position on one straight ladder: Iron IV 0 LP is 0, Master is 2800."""
    if tier not in TIER_BASE:
        return MASTER_FLOOR + lp
    return TIER_BASE[tier] + DIVISION.get(division, 0) + lp


def parse_start(text):
    """seasonStart or challengeStart from accounts.json as a Unix time. A time without a UTC offset is UTC."""
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp())


class AuthError(RuntimeError):
    pass


class RateLimiter:
    def __init__(self, per_window=MAX_PER_WINDOW, window=WINDOW_SECONDS, per_second=MAX_PER_SECOND):
        self.per_window = per_window
        self.window = window
        self.per_second = per_second
        self.stamps = collections.deque()

    def wait(self):
        while True:
            now = time.monotonic()
            while self.stamps and now - self.stamps[0] >= self.window:
                self.stamps.popleft()
            last_second = sum(1 for s in self.stamps if now - s < 1)
            if len(self.stamps) < self.per_window and last_second < self.per_second:
                self.stamps.append(now)
                return
            if len(self.stamps) >= self.per_window:
                pause = self.window - (now - self.stamps[0]) + 0.05
            else:
                pause = 0.1
            time.sleep(max(pause, 0.05))


class RiotClient:
    def __init__(self, api_key, routing, region, limiter=None):
        self.api_key = api_key
        self.routing = routing
        self.region = region
        self.limiter = limiter or RateLimiter()

    def _request(self, url):
        """Return (status, parsed JSON or None, headers). Status 0 means a network error."""
        request = urllib.request.Request(
            url, headers={"X-Riot-Token": self.api_key, "User-Agent": "road-to-masters"}
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.load(response), response.headers
        except urllib.error.HTTPError as error:
            return error.code, None, error.headers
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            return 0, None, {}

    def get(self, host, path, params=None):
        url = f"https://{host}.api.riotgames.com{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        for attempt in range(6):
            self.limiter.wait()
            status, data, headers = self._request(url)
            if status == 200:
                return data
            if status == 404:
                return None
            if status in (401, 403):
                raise AuthError(
                    f"Riot rejected the API key (HTTP {status}). A development key expires after 24 hours: "
                    "create a new one at developer.riotgames.com and update the RIOT_API_KEY secret."
                )
            if status == 429:
                try:
                    delay = int(headers.get("Retry-After") or 10) + 1
                except (TypeError, ValueError):
                    delay = 11
                log(f"Rate limited, waiting {delay}s")
                time.sleep(delay)
                continue
            if status == 0 or status >= 500:
                time.sleep(min(2 ** attempt, 30))
                continue
            raise RuntimeError(f"Riot API returned HTTP {status} for {path}")
        raise RuntimeError(f"Riot API kept failing for {path}")


def fetch_static(url):
    """Fetch public JSON that needs no key (Data Dragon). Returns None on any failure."""
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            return json.load(response)
    except Exception as error:  # noqa: BLE001 - champion names are optional
        log(f"Could not fetch {url}: {error}")
        return None


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data, pretty=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        if pretty:
            json.dump(data, handle, indent=2, sort_keys=True)
        else:
            json.dump(data, handle, separators=(",", ":"), sort_keys=True)
        handle.write("\n")


# ---------------------------------------------------------------------------
# Riot data -> small records
# ---------------------------------------------------------------------------

def to_record(match, puuid):
    """Reduce one Match-V5 response to the fields the site needs. None if unusable."""
    info = match.get("info") or {}
    participants = info.get("participants") or []
    me = next((p for p in participants if p.get("puuid") == puuid), None)
    if me is None:
        return None
    if info.get("queueId") not in (None, SOLO_QUEUE_ID):
        return None
    duration = info.get("gameDuration") or 0
    if duration > 100000:  # very old games report milliseconds
        duration //= 1000
    team_kills = sum(p.get("kills", 0) for p in participants if p.get("teamId") == me.get("teamId"))
    kills, deaths, assists = me.get("kills", 0), me.get("deaths", 0), me.get("assists", 0)
    started = info.get("gameStartTimestamp") or info.get("gameCreation") or 0
    champion = me.get("championName") or ""
    return {
        "t": int(started / 1000),
        "dur": int(duration),
        "win": bool(me.get("win")),
        "champ": CHAMPION_ALIASES.get(champion, champion),
        "role": me.get("teamPosition") or me.get("individualPosition") or "",
        "k": kills,
        "de": deaths,
        "a": assists,
        "cs": me.get("totalMinionsKilled", 0) + me.get("neutralMinionsKilled", 0),
        "dmg": me.get("totalDamageDealtToChampions", 0),
        "kp": round(100 * (kills + assists) / team_kills) if team_kills else 0,
        "vis": me.get("visionScore", 0),
        "rm": bool(me.get("gameEndedInEarlySurrender")),  # remake, not a ranked result
    }


def words(identifier):
    return re.sub(r"(?<!^)(?=[A-Z])", " ", identifier)


def net_wins(games):
    """Wins minus losses after each game, oldest first, as [start time, running total] pairs (the season graph)."""
    running, out = 0, []
    for g in sorted(games, key=lambda g: (g["t"], g["id"])):
        running += 1 if g["win"] else -1
        out.append([g["t"], running])
    return out


def summarize(games):
    count = len(games)
    if not count:
        return None
    wins = sum(1 for g in games if g["win"])
    kills = sum(g["k"] for g in games)
    deaths = sum(g["de"] for g in games)
    assists = sum(g["a"] for g in games)
    return {
        "games": count,
        "wins": wins,
        "wr": round(100 * wins / count, 1),
        "kda": round((kills + assists) / max(1, deaths), 2),
        "kp": round(sum(g["kp"] for g in games) / count, 1),
        "len": round(sum(g["dur"] for g in games) / count),
    }


def best_rank(candidates):
    candidates = [c for c in candidates if c and c.get("tier")]
    if not candidates:
        return None
    return max(candidates, key=lambda c: abs_lp(c["tier"], c["division"], c["lp"]))


def record_snapshot(history, riot_id, solo, now):
    """Append an LP snapshot, but only when something changed."""
    entry = history.setdefault(riot_id, {"points": []})
    point = {
        "t": now, "tier": solo["tier"], "rank": solo.get("rank", "I"),
        "lp": solo["leaguePoints"], "w": solo["wins"], "l": solo["losses"],
    }
    points = entry["points"]
    if points:
        last = points[-1]
        same = all(last[k] == point[k] for k in ("tier", "rank", "lp", "w", "l"))
        if same:
            return
    points.append(point)


# ---------------------------------------------------------------------------
# Talking to Riot
# ---------------------------------------------------------------------------

def refresh_account(client, account, history, matches_state, list_from, now):
    """Look up rank and the list of ranked game IDs. Returns (puuid, solo entry).

    The PUUID is looked up on every run and never stored: Riot encrypts PUUIDs per API key, so a
    saved one would stop working the day the development key is replaced by a production key.
    State is keyed by Riot ID instead.
    """
    name, tag = account["gameName"], account["tagLine"]
    riot_id = f"{name}#{tag}"

    found = client.get(
        client.routing,
        "/riot/account/v1/accounts/by-riot-id/"
        f"{urllib.parse.quote(name, safe='')}/{urllib.parse.quote(tag, safe='')}",
    )
    if not found or not found.get("puuid"):
        raise LookupError(f"Riot ID {riot_id} was not found")
    puuid = found["puuid"]

    entries = client.get(client.region, f"/lol/league/v4/entries/by-puuid/{puuid}") or []
    solo = next((e for e in entries if e.get("queueType") == SOLO_LEAGUE), None)
    points = (history.get(riot_id) or {}).get("points", [])
    before = points[-1] if points else None  # the last reading that differed from the one before it
    if solo:
        record_snapshot(history, riot_id, solo, now)

    state = matches_state.setdefault(riot_id, {"ids": [], "missing": [], "matches": {}})
    played_now = solo["wins"] + solo["losses"] if solo else None
    played_before = before["w"] + before["l"] if before else None
    if (state["ids"] and played_now == played_before
            and not (before and now - before["t"] < RECENT_PLAY) and (now // 600) % 6):
        return puuid, solo  # nothing new to list: no games since the last check

    known = set(state["ids"])
    fresh, start = [], 0
    while True:
        page = client.get(
            client.routing,
            f"/lol/match/v5/matches/by-puuid/{puuid}/ids",
            {"queue": SOLO_QUEUE_ID, "startTime": list_from, "start": start, "count": 100},
        ) or []
        new_ids = [m for m in page if m not in known]
        fresh.extend(new_ids)
        # Stop at a short page, or once we reach games we already know about.
        if len(page) < 100 or len(new_ids) < len(page):
            break
        start += 100
    state["ids"] = fresh + state["ids"]  # newest first
    return puuid, solo


def fetch_match_details(client, matches_state, puuids, budget):
    """Fetch details for games we have not seen, newest first, spread evenly across accounts.

    A game that fails to load because of a server problem is left for the next run. After three
    failures in a row the run stops early so the games already fetched can still be saved.
    """
    queues = {}
    for riot_id, puuid in puuids.items():
        state = matches_state[riot_id]
        skip = set(state["matches"]) | set(state["missing"])
        queues[riot_id] = collections.deque(m for m in state["ids"] if m not in skip)
    fetched, failures = 0, 0
    while fetched < budget and any(queues.values()):
        for riot_id, queue in queues.items():
            state = matches_state[riot_id]
            for _ in range(CHUNK):
                if not queue or fetched >= budget:
                    break
                match_id = queue.popleft()
                try:
                    data = client.get(client.routing, f"/lol/match/v5/matches/{match_id}")
                except AuthError:
                    raise
                except RuntimeError as error:
                    failures += 1
                    log(f"Skipping {match_id} for now: {error}")
                    if failures >= 3:
                        return fetched
                    continue
                failures = 0
                fetched += 1
                record = to_record(data, puuids[riot_id]) if data else None
                if record is None:
                    state["missing"].append(match_id)
                else:
                    state["matches"][match_id] = record
    return fetched


# ---------------------------------------------------------------------------
# LP per game
# ---------------------------------------------------------------------------

def lp_events(points, games):
    """What happened between each pair of consecutive LP readings.

    Riot gives no LP per game, only the current LP, so it is worked out from the readings. Each reading stores the
    win and loss counts: the games played between two readings is the change in those counts, and the LP change
    between them belongs to those games. With one game that is the game's own LP change; with several it is their
    combined change; an LP change with no game is a dodge or decay. Games are matched to readings by when they ended.
    """
    def end(g):
        return g["t"] + g["dur"]

    by_end = sorted(games, key=lambda g: (end(g), g["id"]))
    events, used = [], set()
    for a, b in zip(points, points[1:]):
        wins, losses = b["w"] - a["w"], b["l"] - a["l"]
        if wins < 0 or losses < 0:
            continue  # the counts went down: a new season began
        n = wins + losses
        change = abs_lp(b["tier"], b["rank"], b["lp"]) - abs_lp(a["tier"], a["rank"], a["lp"])
        if not n and not change:
            continue
        linked = []
        if n:
            def fit(g):
                # 2: ended between the two readings, as expected; 1: ended just before the earlier reading but was
                # counted late; 0: ended just after the later reading (clock slack). Best fit first, then latest.
                e = end(g)
                return 2 if a["t"] < e <= b["t"] else (1 if e <= a["t"] else 0)

            pool = [g for g in by_end if g["id"] not in used and a["t"] - LINK_BEFORE < end(g) <= b["t"] + LINK_AFTER]
            pool.sort(key=lambda g: (fit(g), end(g)))
            linked = sorted(pool[-n:], key=end)
            # Keep the match only if its results fit the counts; a game Riot has not listed yet is linked next run.
            if sum(g["win"] for g in linked) > wins or sum(not g["win"] for g in linked) > losses:
                linked = []
            used.update(g["id"] for g in linked)
        events.append({"a": a, "b": b, "n": n, "w": wins, "l": losses, "change": change, "games": linked})
    return events


# ---------------------------------------------------------------------------
# Building the file the page reads
# ---------------------------------------------------------------------------

def build_account_output(account, riot_id, solo, error, history, matches_state, names, season_ts, challenge_ts, now):
    """Everything the page shows for one account, in two views: the whole season, and the challenge."""
    state = matches_state.get(riot_id) or {"ids": [], "missing": [], "matches": {}}
    points = (history.get(riot_id) or {}).get("points", [])

    def champion(champ_id):
        return {"champ": champ_id, "name": names.get(champ_id) or words(champ_id)}

    played = [dict(g, id=i) for i, g in state["matches"].items() if not g["rm"]]  # remakes never count
    played.sort(key=lambda g: (g["t"], g["id"]), reverse=True)  # newest first

    rank = None
    if solo:
        rank = {
            "tier": solo["tier"], "division": solo.get("rank", "I"), "lp": solo["leaguePoints"],
            "wins": solo["wins"], "losses": solo["losses"], "hotStreak": bool(solo.get("hotStreak")),
        }
    elif error and points:
        # The refresh failed this time: keep showing the last rank we saw rather than "Unranked".
        last = points[-1]
        rank = {
            "tier": last["tier"], "division": last["rank"], "lp": last["lp"],
            "wins": last["w"], "losses": last["l"], "hotStreak": False,
        }
    current = {"tier": rank["tier"], "division": rank["division"], "lp": rank["lp"]} if rank else None

    def ladder_since(moment):
        return [{"t": p["t"], "tier": p["tier"], "division": p["rank"], "lp": p["lp"]} for p in points if p["t"] >= moment]

    def grouped(selection):
        tally = collections.OrderedDict()
        for g in selection:
            entry = tally.setdefault(g["champ"], {"w": 0, "l": 0})
            entry["w" if g["win"] else "l"] += 1
        rows = [dict(champion(c), w=v["w"], l=v["l"]) for c, v in tally.items()]
        rows.sort(key=lambda r: (r["w"] + r["l"], r["w"]), reverse=True)
        return rows

    def view(games, ladder, chips, extra_peaks=()):
        role_counts = collections.Counter(g["role"] for g in games if g["role"] in ROLE_NAMES)
        roles = []
        if role_counts:
            total = sum(role_counts.values())
            for role, count in role_counts.most_common(2):
                if not roles or count / total >= 0.2:
                    roles.append(ROLE_NAMES[role])

        last20 = list(reversed(games[:20]))  # oldest to newest for the form strip
        # The match history: the page shows as many of these, newest first, as fit beside the rest of the card.
        matches = []
        for g in games[:MATCH_HISTORY]:
            matches.append(dict(champion(g["champ"]), t=g["t"], dur=g["dur"], win=g["win"], role=ROLE_NAMES.get(g["role"], ""),
                                k=g["k"], de=g["de"], a=g["a"], cs=g["cs"], dmg=g["dmg"], kp=g["kp"], vis=g["vis"],
                                lp=game_lp.get(g["id"])))  # None when the game's own LP change is not known

        # The readings come first, oldest to newest, so a peak reached more than once keeps the time it was first
        # reached ("t"); the current rank and a hand-entered peak have no time.
        peaks = [{"tier": p["tier"], "division": p["division"], "lp": p["lp"], "t": p["t"]} for p in ladder] + [current, *extra_peaks]
        return {
            "peak": best_rank(peaks),
            "roles": roles,
            "recent20": summarize(games[:20]),
            "overall": summarize(games),
            "last20": [dict(champion(g["champ"]), win=g["win"], k=g["k"], de=g["de"], a=g["a"]) for g in last20],
            "matches": matches,
            "chips": grouped(chips),
            "mostPlayed": grouped(games)[:3],
            "history": ladder,
        }

    # LP per game from the readings; a game's own LP change is known when it was the only game between two readings.
    events = lp_events(points, played)
    game_lp = {e["games"][0]["id"]: e["change"] for e in events if e["n"] == 1 and len(e["games"]) == 1}

    # Season: every game since the season start. The season peak can be seeded by hand in accounts.json.
    season_games = [g for g in played if g["t"] >= season_ts]
    seed = account.get("seedPeak")
    seed = {"tier": seed["tier"], "division": seed["rank"], "lp": seed["lp"]} if seed else None
    season = view(season_games, ladder_since(season_ts), [g for g in season_games if g["t"] >= now - 7 * 86400], [seed])
    season["netWins"] = net_wins(season_games)

    # Challenge: only games from the moment the challenge started. LP counts from the rank entered for that
    # moment (startRank), or else from the first LP reading after it: Riot has no LP history, so nothing earlier is known.
    # A startRank marked "estimated" was worked out backwards from the first LP reading and the games played before
    # it; it is used like an entered rank, and the page marks it as an estimate.
    challenge_games = [g for g in played if g["t"] >= challenge_ts]
    ladder = ladder_since(challenge_ts)
    start_rank = account.get("startRank")
    if start_rank:
        start = {"t": challenge_ts, "tier": start_rank["tier"], "division": start_rank.get("rank", "I"),
                 "lp": start_rank["lp"], "exact": True, "estimated": bool(start_rank.get("estimated"))}
        ladder.insert(0, {k: start[k] for k in ("t", "tier", "division", "lp")})
    elif ladder:
        start = dict(ladder[0], exact=False)
    else:
        start = None
    challenge = view(challenge_games, ladder, challenge_games)
    challenge["start"] = start
    challenge["lpChange"] = (abs_lp(current["tier"], current["division"], current["lp"])
                             - abs_lp(start["tier"], start["division"], start["lp"])) if current and start else None
    challenge["lpTrack"] = lp_track(start, [p for p in points if p["t"] >= challenge_ts], events, challenge_games, champion)

    pending = len([i for i in state["ids"] if i not in state["matches"] and i not in set(state["missing"])])

    return {
        "riotId": riot_id,
        "gameName": account["gameName"],
        "tagLine": account["tagLine"],
        "epithet": account.get("epithet", ""),
        "error": error,
        "rank": rank,
        "backfill": {"pending": pending, "total": len(state["ids"])},
        "views": {"season": season, "challenge": challenge},
    }


def lp_track(start, readings, events, challenge_games, champion):
    """The challenge LP graph, game by game: a start point and one step per reading that changed the LP or counts.

    x is the challenge game number after the step. Games played between the challenge start and the first reading
    are counted, and with a rank entered for the start (exact) they form one combined step; otherwise the graph
    starts at the first reading. An LP change with no game sits half a game after the game before it.
    """
    if not start or not readings:
        return None
    first = readings[0]["t"]
    after = [e for e in events if e["a"]["t"] >= first]
    # Challenge games that ended before the first reading. Counted by end time, not as "all games minus those since",
    # because Riot lists a game a few minutes after it ends and that would leave the count one short meanwhile.
    linked = {g["id"] for e in after for g in e["games"]}
    earlier = sum(1 for g in challenge_games if g["t"] + g["dur"] <= first + LINK_AFTER and g["id"] not in linked)
    steps, count = [], (0 if start["exact"] else earlier)

    def rank_after(p):
        return {"t": p["t"], "tier": p["tier"], "division": p["rank"], "lp": p["lp"]}

    if start["exact"]:
        reading = readings[0]
        change = (abs_lp(reading["tier"], reading["rank"], reading["lp"])
                  - abs_lp(start["tier"], start["division"], start["lp"]))
        if earlier or change:
            count = earlier
            steps.append(dict(rank_after(reading), x=count, n=earlier, change=change, kind="before", games=[]))
    for e in after:
        if e["n"]:
            count += e["n"]
            x, kind = count, ("game" if e["n"] == 1 else "games")
        else:
            x, kind = count + 0.5, "none"
        steps.append(dict(rank_after(e["b"]), x=x, n=e["n"], w=e["w"], l=e["l"], change=e["change"], kind=kind,
                          games=[dict(champion(g["champ"]), win=g["win"]) for g in e["games"]]))
    return {
        "start": {"x": 0 if start["exact"] else earlier, "t": start["t"], "tier": start["tier"],
                  "division": start["division"], "lp": start["lp"], "exact": start["exact"],
                  "estimated": start.get("estimated", False)},
        "steps": steps,
    }


def run(client, config, root, now, static_fetch=fetch_static):
    state_dir = root / "state"
    site_dir = root / "site"

    meta = load_json(state_dir / "meta.json", {})
    history = load_json(state_dir / "history.json", {})
    matches_state = load_json(state_dir / "matches.json", {})

    # Champion names and the icon version come from Data Dragon (Riot's public asset service).
    versions = static_fetch("https://ddragon.leagueoflegends.com/api/versions.json")
    dd = meta.get("ddragon") or {"version": None, "names": {}}
    if versions:
        version = versions[0]
        if dd.get("version") != version or not dd.get("names"):
            champions = static_fetch(f"https://ddragon.leagueoflegends.com/cdn/{version}/data/en_US/champion.json")
            names = {c["id"]: c["name"] for c in champions["data"].values()} if champions else dd.get("names", {})
            dd = {"version": version, "names": names}
    meta["ddragon"] = dd

    season_ts = parse_start(config["seasonStart"])
    challenge_ts = parse_start(config.get("challengeStart") or config["seasonStart"])
    list_from = min(season_ts, challenge_ts)

    puuids, solos, errors = {}, {}, {}
    for account in config["accounts"]:
        riot_id = f'{account["gameName"]}#{account["tagLine"]}'
        try:
            puuids[riot_id], solos[riot_id] = refresh_account(
                client, account, history, matches_state, list_from, now)
            log(f"{riot_id}: ranked list refreshed")
        except AuthError:
            raise
        except Exception as error:  # noqa: BLE001 - keep going, show the problem on the page
            errors[riot_id] = str(error)
            log(f"{riot_id}: {error}")

    fetched = fetch_match_details(client, matches_state, puuids, MAX_NEW_MATCHES)
    log(f"Fetched {fetched} new ranked games")

    accounts_out = []
    for account in config["accounts"]:
        riot_id = f'{account["gameName"]}#{account["tagLine"]}'
        accounts_out.append(
            build_account_output(account, riot_id, solos.get(riot_id), errors.get(riot_id), history,
                                 matches_state, dd.get("names", {}), season_ts, challenge_ts, now)
        )

    save_json(state_dir / "meta.json", meta, pretty=True)
    save_json(state_dir / "history.json", history)
    save_json(state_dir / "matches.json", matches_state)

    output = {
        "generatedAt": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
        "ddragonVersion": dd.get("version"),
        "seasonStart": datetime.fromtimestamp(season_ts, timezone.utc).isoformat(timespec="seconds"),
        "challengeStart": datetime.fromtimestamp(challenge_ts, timezone.utc).isoformat(timespec="seconds"),
        "accounts": accounts_out,
    }
    save_json(site_dir / "data.json", output)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(Path(__file__).resolve().parent.parent), help="repository folder")
    args = parser.parse_args()
    root = Path(args.root)

    api_key = os.environ.get("RIOT_API_KEY", "").strip()
    if not api_key:
        sys.exit("RIOT_API_KEY is not set. Add it as a repository secret named RIOT_API_KEY "
                 "(Settings > Secrets and variables > Actions).")

    config = load_json(root / "accounts.json", None)
    if not config:
        sys.exit("accounts.json is missing or is not valid JSON.")

    client = RiotClient(api_key, config.get("routing", "europe"), config.get("region", "euw1"))
    try:
        run(client, config, root, int(time.time()))
    except AuthError as error:
        print(f"::error::{error}")
        sys.exit(1)


if __name__ == "__main__":
    main()
