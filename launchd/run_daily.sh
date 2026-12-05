#!/bin/bash
# Daily paper run for the launch agent: men's, then women's, both appending to data/cbb_paper.log.
# Paper only: neither script places bets. Each costs 2 Odds API requests.
cd "$(dirname "$0")/.." || exit 1
echo "===== MEN'S  cbb_paper.py  $(date '+%Y-%m-%d %H:%M') ====="
.venv/bin/python cbb_paper.py
men=$?
echo
echo "===== WOMEN'S  cbbw_paper.py  $(date '+%Y-%m-%d %H:%M') ====="
.venv/bin/python cbbw_paper.py
women=$?
echo
exit $(( men || women ))
