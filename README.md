# Road to Masters

**Live site: <https://aleksvest.github.io/League-Leaderboard/>**

A leaderboard for six EUW accounts climbing toward Master in ranked Solo/Duo: current rank and LP, the season's LP graph, recent form, the last three games with statlines, and most-played champions.

## How it works

The **Update Site** workflow runs every 30 minutes. It asks the Riot API for fresh ranked data, saves it to `state/`, and publishes `site/` to GitHub Pages. You can also start it by hand from the Actions tab.

- The Riot API key lives in the repository secret `RIOT_API_KEY` (Settings → Secrets and variables → Actions). It is never stored in a file.
- Pages must use **Settings → Pages → Source: GitHub Actions**. Otherwise GitHub shows this README instead of the site.
- To change the accounts, edit `accounts.json`.
- `state/` is the workflow's memory between runs. Leave it alone, or the season history starts over.

Road to Masters isn't endorsed by Riot Games and doesn't reflect the views or opinions of Riot Games or anyone officially involved in producing or managing Riot Games properties. Riot Games, and all associated properties are trademarks or registered trademarks of Riot Games, Inc.
