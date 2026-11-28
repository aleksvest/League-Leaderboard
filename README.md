# Road to Masters

A static site that tracks the ranked Solo/Duo climb of six EUW accounts toward Master. A GitHub Actions
job asks the Riot API for fresh data every 30 minutes and publishes the result to GitHub Pages.

```
GitHub Actions (every 30 min)
  scripts/fetch.py  ->  Riot API (Account-V1, League-V4, Match-V5)
                    ->  site/data.json   (what the page reads)
                    ->  state/*.json     (memory between runs, committed back to the repo)
  deploy site/      ->  GitHub Pages
```

Only ranked Solo/Duo is used: the `RANKED_SOLO_5x5` league entry and Match-V5 games from queue 420.

## Set it up

1. **Create a public GitHub repository** and push this folder to it. GitHub Pages is free only for public
   repositories. Nothing in the repository is secret: the API key is never written to a file.
2. **Add the API key as a secret.** Repository → Settings → Secrets and variables → Actions → New
   repository secret. Name it `RIOT_API_KEY` and paste the key from <https://developer.riotgames.com>.
3. **Turn on Pages.** Settings → Pages → Build and deployment → Source: **GitHub Actions**.
4. **Run it once by hand.** Actions → Update ranks → Run workflow. The first run takes several minutes
   because it works through Riot's rate limit. When it finishes, the site is live at
   `https://<your-username>.github.io/<repository-name>/`.
5. After that it updates itself every 30 minutes.

## The API key

A personal **development key expires after 24 hours**. When it does, the workflow fails with a clear error,
the site keeps showing the last good data, and you replace the secret with a new key.

For unattended use, register this project as a product on <https://developer.riotgames.com> and apply for a
**production key**. It does not expire. When you switch keys nothing else needs to change: Riot encrypts
player IDs per key, so the script looks them up on every run instead of saving them.

If a key is ever pasted somewhere public, regenerate it.

## What the page shows

- Current rank, LP, and the distance to Master on one ladder, with the season peak marked.
- **LP ladder** graph: LP over time with promotions and demotions marked.
- **Season record** graph: wins minus losses over every ranked game this season.
- **Recent form**: the last 20 games, with win rate, KDA and kill participation compared with the season.
- **Last 3 ranked games** with champion, KDA, CS, damage, kill participation, vision score and length.
- **Past 7 days** and **Season most played** with champion icons (served by Riot's Data Dragon).

## Good to know

- **The LP graph starts when tracking starts.** Riot has no endpoint for LP history, so the script saves a
  snapshot whenever LP changes. Games before the first run can't be plotted on that graph. The season record
  graph does cover them, because it is built from match history.
- **The first runs back-fill the season.** Each run fetches up to 300 games, so a busy account needs a few
  runs before its whole season is loaded. The page says how many games are still to come.
- **`seasonStart`** in `accounts.json` decides which games count. Check it against the date the current
  ranked season began and change it if needed. Delete `state/matches.json` afterwards so games are
  re-counted.
- **GitHub pauses scheduled workflows after 60 days without repository activity.** The state commits count
  as activity while games are being played. If the schedule ever stops, run the workflow by hand once.
- `seedPeak` in `accounts.json` is an optional starting peak for accounts whose peak was reached before
  tracking began. Remove it if you don't want it.

## Changing accounts

Edit `accounts.json`: each account needs `gameName`, `tagLine` and an `epithet`. Commit, then run the
workflow. The page sorts by rank by itself.

## Running it on your own computer

```
RIOT_API_KEY=RGAPI-your-key python scripts/fetch.py
python -m http.server --directory site 8000
```

Then open <http://localhost:8000>. Python 3.9 or newer, no packages to install.

Tests run against simulated Riot responses and never touch the network:

```
python -m unittest discover tests     # the fetch script
node --test tests/page.test.js        # the page (Node 18 or newer)
```

## Files

| Path | Purpose |
| --- | --- |
| `accounts.json` | The accounts to track, region and season start |
| `scripts/fetch.py` | Fetches from Riot, writes `site/data.json` and `state/` |
| `site/index.html` | The page; reads `data.json` |
| `site/img/` | Rank emblems |
| `state/` | LP snapshots and games already fetched (committed by the workflow) |
| `.github/workflows/update.yml` | The schedule, state commit and Pages deployment |
| `tests/` | Tests that run against simulated Riot responses |

Road to Masters isn't endorsed by Riot Games and doesn't reflect the views or opinions of Riot Games or
anyone officially involved in producing or managing Riot Games properties. Riot Games, and all associated
properties are trademarks or registered trademarks of Riot Games, Inc.
