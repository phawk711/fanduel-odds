# fd_odds.py

Pulls current **FanDuel** odds from [The Odds API](https://the-odds-api.com) (v4) and writes CSVs to `odds/`.
**Read-only. It never places bets.**

## One-time setup

1. Get a free key at https://the-odds-api.com (500 requests/month).
2. `pip install requests`
3. Give the tool your key, one of two ways:
   - `export ODDS_API_KEY=your_key_here` (add it to `~/.bashrc` / `~/.zshrc` to keep it), **or**
   - put the key alone in a file named `.odds_api_key` next to `fd_odds.py`. Don't commit or share that file.

## Commands

```bash
python3 fd_odds.py board nfl [--today]     # ML / spread / total for every game -> odds/nfl_board_<ts>.csv
python3 fd_odds.py props nfl "chiefs"      # player props for one game -> odds/nfl_props_<away>_<home>_<ts>.csv
python3 fd_odds.py alts nba "lakers"       # alternate spreads + totals -> odds/nba_alts_<away>_<home>_<ts>.csv
python3 fd_odds.py budget                  # requests used / remaining (free call)
```

Sports: `nfl nba nhl ncaaf ncaab mlb epl`. Props support nfl, ncaaf, nba, ncaab, nhl.
`props` finds the game by team name; add `--player "mahomes"` to filter to one player.

## Notes

- Every response is cached in `odds/cache/`; a repeat run within 10 minutes uses the cache and costs nothing.
- Cost per fresh call: `board` = 3 requests (3 markets). `props`/`alts` = 1 per market FanDuel returns.
  Looking up a game by team name and `budget` are free.
- Times are America/Chicago. EPL boards get an extra `draw_ml` column.
- Games FanDuel hasn't priced are kept as blank rows and listed in the terminal.
