#!/usr/bin/env python3
"""
cbbw_paper.py  --  daily PAPER test of the college basketball model on the WOMEN'S D1 slate.

PAPER ONLY. This script never places bets anywhere. Its only output is data/cbbw_paper.csv
(plus what it prints). It is cbb_paper.py run with women's settings: the same modes, columns,
flag rule, Illinois exclusion, report and UNLOCK rule. See cbb_paper.py for the definitions.

Modes (no arguments = --settle, then --log, then --report, in that order):
  --log      today's D1 women's slate vs FanDuel moneyline + spread (Odds API sport key
             basketball_wncaab). Costs 2 Odds API requests; a re-run within 10 minutes is free.
  --settle   final scores from ESPN's womens-college-basketball scoreboard JSON.
  --report   record, ROI, calibration, -150 to -300 favorites, and the UNLOCK line.
  --rematch  (only when asked for) void rows whose teams the current matcher resolves differently.

Ratings: Bart Torvik's women's files, barttorvik.com/ncaaw/{SEASON}_team_results.csv and
ncaaw/{SEASON}_super_sked.csv, cached as data/torvik/ncaaw_*. Same fetch rules as the men's:
robots.txt checked first, 10 seconds between requests, a copy under 12 hours old is reused.
Model prob per side is the lower of "ours" and Torvik's own pre-game number, as for the men.

Women's constants (the men's stay in cbb_check.py, unchanged). Measured 2026-12-05 on the 2027
season files:
  HOME_COURT_W = 2.7   Torvik's own home court, backed out of super_sked: for every upcoming
                       true-home game, Torvik's projected margin minus our neutral-court margin
                       from the same ratings. Women: +2.87 at true-home games, +0.19 at neutral
                       sites, so about 2.7 points. The same method gives 3.39 for the men,
                       consistent with the men's 3.5.
  MARGIN_SD_W = 11.7   std dev of actual margin around Torvik's pre-game projection over the
                       1,478 women's D1-vs-D1 games played so far (men: 10.59, vs 10.5 in use).
"""

import os
import sys

import cbb_paper as cp

HOME_COURT_W = 2.7
MARGIN_SD_W = 11.7

ESPN_SCOREBOARD_W = ("https://site.api.espn.com/apis/site/v2/sports/basketball/womens-college-basketball/"
                     "scoreboard?dates={ymd}&groups=50&limit=500")

# Women's nicknames ESPN uses that the men's MASCOTS list lacks (stripped only as a whole trailing word).
MASCOTS_W = ["Cowgirls", "Devilettes", "Lady Bears", "Lady Braves", "Lady Bulldogs", "Lady Demons",
             "Lady Eagles", "Lady Griz", "Lady Hornets", "Lady Lions", "Lady Panthers", "Lady Pirates",
             "Lady Raiders", "Lady Rebels", "Lady Techsters", "Lady Tigers", "Lady Toppers",
             "Lady Volunteers", "Ladyjacks", "Minutewomen", "Rainbow Wahine", "Sugar Bears"]

# Women's-only aliases (the men's ALIASES in cbb_check.py apply too): source name -> Torvik name.
ALIASES_W = {
}

WOMEN = cp.League("cbbw_paper", "wncaab", os.path.join(cp.HERE, "data", "cbbw_paper.csv"), ESPN_SCOREBOARD_W,
                  torvik_prefix="ncaaw/", torvik_cache_prefix="ncaaw_", torvik_label="women's ",
                  hca=HOME_COURT_W, sd=MARGIN_SD_W, extra_aliases=ALIASES_W, extra_mascots=MASCOTS_W)

if __name__ == "__main__":
    sys.exit(cp.main(WOMEN, __doc__))
