# fanduel-odds

`fd_odds.py` pulls current **FanDuel** odds from [The Odds API](https://the-odds-api.com) (v4) and writes CSVs to `odds/`.
**Read-only. It never places bets.**

## Using it from your phone (cloud)

1. Start a Claude Code session with this repo and the **FanDuel Odds** environment selected.
2. Ask for odds in plain English, like "NFL board for today", "Chiefs player props", or "Lakers alt lines".

### One-time cloud environment setup
- **Network access:** allow `api.the-odds-api.com`. Keep "Allow package managers" ticked.
- **Environment variable:** `ODDS_API_KEY=<your key>`. Never commit the key to the repo.

## Commands

```bash
python3 fd_odds.py board nfl [--today] [--upcoming]  # ML / spread / total; --upcoming skips games in progress -> odds/nfl_board_<ts>.csv
python3 fd_odds.py props nfl "chiefs"      # player props for one game -> odds/nfl_props_<away>_<home>_<ts>.csv
python3 fd_odds.py alts nba "lakers"       # alternate spreads + totals -> odds/nba_alts_<away>_<home>_<ts>.csv
python3 fd_odds.py budget                  # requests used / remaining (free call)
```

Sports: `nfl nba nhl ncaaf ncaab mlb epl`. Props support nfl, ncaaf, nba, ncaab, nhl.
`props` and `alts` find the game by team name, preferring whole names ("Kentucky" = Kentucky Wildcats,
not Eastern Kentucky). Add `--today` to only consider today's games, and `--player "mahomes"` to filter props
to one player. If a name matches more than one team (e.g. "Los Angeles"), the tool lists the games and stops
before spending any requests.

## Running locally (optional)

```bash
python3 -m venv .venv && .venv/bin/pip install requests
echo "YOUR_KEY" > .odds_api_key      # or: export ODDS_API_KEY=YOUR_KEY
.venv/bin/python fd_odds.py budget
```

## Notes
- Responses are cached in `odds/cache/` for 10 minutes. A repeat run in that window costs nothing.
- Cost per fresh call: `board` = 3 requests. `props`/`alts` = 1 per market FanDuel returns.
  The game lookup and `budget` are free.
- Times are America/Chicago. EPL boards get an extra `draw_ml` column.
- Games FanDuel hasn't priced are kept as blank rows and listed in the terminal.

## CBB paper test (`cbb_paper.py`, Mac only)

A daily **paper** test of the `cbb_check.py` model against FanDuel prices, to measure hit rate before
any real promo token goes on college basketball. It never places bets; its only output is
`data/cbb_paper.csv` (gitignored, like the rest of `data/`). Torvik files are fetched only from the Mac,
after a robots.txt check, 10 seconds apart, and a cached copy under 12 hours old is reused.

Each morning (one command, does settle, then log, then report):

```bash
cd "/path/to/this/repo" && .venv/bin/python cbb_paper.py
```

- `--settle` fills final scores for earlier rows from ESPN's public scoreboard and marks the pick
  win/loss at a flat $10 at the logged price. Games that aren't final stay open.
- `--log` writes one row per D1 game on today's slate that hasn't tipped: model win prob, FanDuel
  moneyline with the vig removed, both spreads, the edge in points, and the pick. Costs 2 Odds API requests.
- `--report` prints the record, ROI, a calibration table and the UNLOCK line.

Rules: a game is **flagged** when the model's probability for the pick beats the devigged market by
3+ points. The model probability is the one `cbb_check.py` bets on (per side, the lower of its own
efficiency model and Torvik's pre-game number). Games involving an Illinois school are logged with
`excluded=true`, never flagged, and left out of the report figures.

**Unlock rule:** the report ends `UNLOCK: YES` only when at least 100 flagged games have settled
**and** flagged favorites (pick priced below even money) are winning at or above the model's average
predicted probability for them. Until then it says how many flagged games are still needed.

### Women's version (`cbbw_paper.py`)

The same test on the D1 **women's** slate: same modes, columns, flag rule, Illinois exclusion, report and
unlock rule, written to `data/cbbw_paper.csv`. Ratings are Torvik's women's files
(`barttorvik.com/ncaaw/{SEASON}_team_results.csv` and `_super_sked.csv`, same fetch rules), prices are the
Odds API's `basketball_wncaab` (`fd_odds.py` sport `wncaab`, 2 requests per log), and scores come from
ESPN's women's scoreboard. Women's home court (2.7) and margin SD (11.7) are documented at the top of the
file; the men's constants in `cbb_check.py` are unchanged.

```bash
cd "/path/to/this/repo" && .venv/bin/python cbbw_paper.py
```

To run both automatically at 10:00 AM (men's, then women's, via `launchd/run_daily.sh`), install the
launch agent (from this folder):

```bash
sed "s|__REPO__|$PWD|g" launchd/local.cbb-paper.plist > ~/Library/LaunchAgents/local.cbb-paper.plist && launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.cbb-paper.plist
```

Both runs append to `data/cbb_paper.log`, each under its own `=====` header line. To reload after
editing the plist, run the remove command below and then the install command again. Remove it with
`launchctl bootout gui/$(id -u)/local.cbb-paper && rm ~/Library/LaunchAgents/local.cbb-paper.plist`.
