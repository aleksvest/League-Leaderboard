#!/usr/bin/env python3
"""Road to Masters: fetch ranked Solo/Duo data from the Riot API.

Reads accounts.json, calls the Riot API (Account-V1, League-V4, Match-V5) and writes:

  site/data.json    what the web page reads (rebuilt on every run)
  state/*.json      memory between runs (matches already fetched, LP snapshots)

Only ranked Solo/Duo is used: League-V4 entries for RANKED_SOLO_5x5 and Match-V5
games from queue 420. Everything counts from challengeStart in accounts.json: LP gained from each
account's startRank, and the games played since then.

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
# New match details fetched per run: a safety cap, as a run normally needs only a few.
MAX_NEW_MATCHES = int(os.environ.get("RIOT_MAX_NEW_MATCHES", "300"))
CHUNK = 10
# Games are listed from a little before the challenge start, so a game already under way at the start is found too.
LIST_EARLY = 2 * 3600
# A game is matched to the LP reading that first counted it. It must have ended after the previous reading (or at
# most LINK_BEFORE seconds before it, when Riot updated the counts late) and by the reading (plus LINK_AFTER).
LINK_BEFORE = 180
LINK_AFTER = 60


def log(message):
    print(message, flush=True)


def abs_lp(tier, division, lp):
    """Position on one straight ladder: Iron IV 0 LP is 0, Master is 2800."""
    if tier not in TIER_BASE:
        return MASTER_FLOOR + lp
    return TIER_BASE[tier] + DIVISION.get(division, 0) + lp


def parse_start(text):
    """challengeStart from accounts.json as a Unix time. A time without a UTC offset is UTC."""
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
    if solo:
        record_snapshot(history, riot_id, solo, now)

    state = matches_state.setdefault(riot_id, {"ids": [], "missing": [], "matches": {}})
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

def build_account_output(account, riot_id, solo, error, history, matches_state, names, start_ts, now):
    """Everything the page shows for one account, counted from the challenge start.

    LP gained counts from the rank entered for the start (startRank in accounts.json), or else from the first LP
    reading after the start. A game counts when it ended after the start, so one already under way at the start
    counts together with the LP it changed.
    """
    state = matches_state.get(riot_id) or {"ids": [], "missing": [], "matches": {}}
    points = (history.get(riot_id) or {}).get("points", [])

    def champion(champ_id):
        return {"champ": champ_id, "name": names.get(champ_id) or words(champ_id)}

    games = [dict(g, id=i) for i, g in state["matches"].items() if not g["rm"] and g["t"] + g["dur"] >= start_ts]
    games.sort(key=lambda g: (g["t"], g["id"]), reverse=True)  # newest first; remakes never count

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

    readings = [{"tier": p["tier"], "division": p["rank"], "lp": p["lp"]} for p in points if p["t"] >= start_ts]
    start_rank = account.get("startRank")
    if start_rank:
        start = {"tier": start_rank["tier"], "division": start_rank.get("rank", "I"), "lp": start_rank["lp"]}
    elif readings:
        start = dict(readings[0])
    else:
        start = None
    lp_change = (abs_lp(current["tier"], current["division"], current["lp"])
                 - abs_lp(start["tier"], start["division"], start["lp"])) if current and start else None

    role_counts = collections.Counter(g["role"] for g in games if g["role"] in ROLE_NAMES)
    roles = []
    if role_counts:
        total = sum(role_counts.values())
        for role, count in role_counts.most_common(2):
            if not roles or count / total >= 0.2:
                roles.append(ROLE_NAMES[role])

    # A game's own LP change is known when it was the only game between two LP readings.
    game_lp = {e["games"][0]["id"]: e["change"] for e in lp_events(points, games) if e["n"] == 1 and len(e["games"]) == 1}

    def grouped(selection):
        tally = collections.OrderedDict()
        for g in selection:
            entry = tally.setdefault(g["champ"], {"w": 0, "l": 0})
            entry["w" if g["win"] else "l"] += 1
        rows = [dict(champion(c), w=v["w"], l=v["l"]) for c, v in tally.items()]
        rows.sort(key=lambda r: (r["w"] + r["l"], r["w"]), reverse=True)
        return rows

    last20 = list(reversed(games[:20]))  # oldest to newest for the form strip
    return {
        "riotId": riot_id,
        "gameName": account["gameName"],
        "tagLine": account["tagLine"],
        "epithet": account.get("epithet", ""),
        "error": error,
        "rank": rank,
        "start": start,
        "lpChange": lp_change,
        "peak": best_rank([current, start] + readings),
        "roles": roles,
        "recent20": summarize(games[:20]),
        "overall": summarize(games),
        "last20": [dict(champion(g["champ"]), win=g["win"], k=g["k"], de=g["de"], a=g["a"]) for g in last20],
        "last3": [dict(champion(g["champ"]), t=g["t"], dur=g["dur"], win=g["win"], role=ROLE_NAMES.get(g["role"], ""),
                       k=g["k"], de=g["de"], a=g["a"], cs=g["cs"], dmg=g["dmg"], kp=g["kp"], vis=g["vis"],
                       lp=game_lp.get(g["id"])) for g in games[:3]],
        "mostPlayed": grouped(games)[:3],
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

    start_ts = parse_start(config["challengeStart"])
    list_from = start_ts - LIST_EARLY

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
                                 matches_state, dd.get("names", {}), start_ts, now)
        )

    save_json(state_dir / "meta.json", meta, pretty=True)
    save_json(state_dir / "history.json", history)
    save_json(state_dir / "matches.json", matches_state)

    output = {
        "generatedAt": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
        "ddragonVersion": dd.get("version"),
        "challengeStart": datetime.fromtimestamp(start_ts, timezone.utc).isoformat(timespec="seconds"),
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
