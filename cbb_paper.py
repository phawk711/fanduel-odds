#!/usr/bin/env python3
"""
cbb_paper.py  --  daily PAPER test of the cbb_check.py model against FanDuel prices.

PAPER ONLY. This script never places bets anywhere. Its only output is data/cbb_paper.csv
(plus what it prints). The point is to measure hit rate and calibration before any real
promo token goes on a college basketball game.

Modes (no arguments = --settle, then --log, then --report, in that order):
  --log      today's D1 men's slate: Torvik model (cbb_check.py) vs FanDuel moneyline + spread,
             one row per game appended to data/cbb_paper.csv. Costs 2 Odds API requests
             (h2h + spreads); re-running within 10 minutes uses fd_odds.py's cache.
  --settle   fill final scores for open rows from ESPN's public scoreboard JSON, mark the pick
             win / loss (void if the game was canceled or postponed), and P&L at a flat $10.
             Games that are not final are left open.
  --report   record, ROI, calibration, the -150 to -300 favorite record, and the UNLOCK line.
  --rematch  (only when asked for) re-check every row's team names with the current matcher and
             void any row that was matched to the wrong team; --log then logs that game again
             if it hasn't tipped. Void rows never count in the report.

Definitions (also in README.md):
  model prob   the number cbb_check.py bets on: per side, the lower of "ours" (efficiency model)
               and Torvik's own pre-game probability (super_sked; Barthag log5 if not listed).
  market prob  FanDuel's two-way moneyline with the vig removed (each implied prob / their sum).
  pick         the side whose model prob beats its market prob by more (can be a negative edge).
  edge_pts     (pick model prob - pick market prob) x 100.
  flag         edge_pts >= 3 and the game is not excluded.
  excluded     an Illinois school is playing (house rule). Logged, never flagged, and left out of
               every report figure except the logged-games count.
  model_fav    the side with the higher model prob; model_prob_fav drives the calibration table.

Torvik rules: files come only from barttorvik.com, fetched from this Mac, after a robots.txt
check, at least 10 seconds apart, and a cached copy under 12 hours old is reused.
"""

import argparse
import csv
import json
import os
import sys
import urllib.request
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone

import cbb_check as cbb
import fd_odds as fd

HERE = os.path.dirname(os.path.abspath(__file__))
CSV_PATH = os.path.join(HERE, "data", "cbb_paper.csv")
STAKE = 10.0
FLAG_EDGE_PTS = 3.0
TORVIK_MAX_AGE_HOURS = 12
UNLOCK_MIN_FLAGGED = 100
FAV_BAND = (-300, -150)          # flagged favorites "priced -150 to -300", inclusive
ESPN_SCOREBOARD = ("https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/"
                   "scoreboard?dates={ymd}&groups=50&limit=500")


class League:
    """Everything that differs between the men's and women's paper tests. cbbw_paper.py builds a
    women's League and calls the functions below with it; every function defaults to MEN."""
    def __init__(self, prog, sport, csv_path, espn_scoreboard, torvik_prefix="", torvik_cache_prefix="",
                 torvik_label="", hca=None, sd=None, extra_aliases=None, extra_mascots=None):
        self.prog, self.sport, self.csv_path, self.espn_scoreboard = prog, sport, csv_path, espn_scoreboard
        self.torvik_prefix, self.torvik_cache_prefix, self.torvik_label = torvik_prefix, torvik_cache_prefix, torvik_label
        self.hca, self.sd = hca, sd            # None = cbb_check.py's HOME_COURT / MARGIN_SD
        self.extra_aliases, self.extra_mascots = extra_aliases, extra_mascots

    def matcher(self, ratings):
        return cbb.Matcher(ratings, self.extra_aliases, self.extra_mascots)


MEN = League("cbb_paper", "ncaab", CSV_PATH, ESPN_SCOREBOARD)

COLS = ["date", "game_id", "tip_ct", "game", "away", "home", "neutral",
        "model_fav", "model_prob_fav", "market_prob_fav",
        "pick", "pick_ml", "pick_model_prob", "pick_market_prob", "edge_pts", "flag", "excluded",
        "away_ml", "home_ml", "model_spread_home", "market_spread_home",
        "ours_home", "torvik_home", "torvik_source", "away_torvik", "home_torvik", "logged_at",
        "status", "away_score", "home_score", "fav_won", "result", "pnl", "note"]
BAD_MATCH_NOTE = "bad team match"   # rows voided by --rematch; --log may log that game again


# ----------------------------------------------------------------------------- csv store
def read_rows(lg=None):
    path = (lg or MEN).csv_path
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_rows(rows, lg=None):
    path = (lg or MEN).csv_path
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


def is_true(v):
    return str(v).strip().lower() == "true"


def fnum(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------------------------- pricing helpers
def devig(away_ml, home_ml):
    """Two-way moneyline -> (away prob, home prob) with the vig removed proportionally."""
    a, h = cbb.american_to_implied(away_ml), cbb.american_to_implied(home_ml)
    return a / (a + h), h / (a + h)


def profit(price, stake=STAKE):
    return cbb.american_profit(price, stake)


# ----------------------------------------------------------------------------- --log
def fanduel_today(lg=None):
    """Today's (Chicago date) games with FanDuel h2h + spreads, via fd_odds.py's API client."""
    lg = lg or MEN
    today_ct = fd.now_ct().date()
    day_start_ct = fd.now_ct().replace(hour=0, minute=0, second=0, microsecond=0)
    params = dict(fd.BASE_PARAMS, markets="h2h,spreads",
                  commenceTimeFrom=day_start_ct.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                  commenceTimeTo=(day_start_ct + timedelta(days=1)).astimezone(timezone.utc)
                  .strftime("%Y-%m-%dT%H:%M:%SZ"))
    games, headers = fd.api_get(f"/v4/sports/{fd.sport_key(lg.sport)}/odds", params)
    out = []
    for g in games or []:
        start = fd.to_chicago(fd.parse_utc(g["commence_time"]))
        if start.date() != today_ct:
            continue
        book = fd.fanduel(g)
        row = {"id": g["id"], "start": start, "started": fd.parse_utc(g["commence_time"]) <= datetime.now(timezone.utc),
               "home": g["home_team"], "away": g["away_team"], "home_ml": None, "away_ml": None,
               "spread_home": None}
        for o in fd.market(book, "h2h"):
            if o["name"] == row["home"]:
                row["home_ml"] = int(round(float(o["price"])))
            elif o["name"] == row["away"]:
                row["away_ml"] = int(round(float(o["price"])))
        for o in fd.market(book, "spreads"):
            if o["name"] == row["home"] and o.get("point") is not None:
                row["spread_home"] = float(o["point"])
        out.append(row)
    return sorted(out, key=lambda r: r["start"]), headers


def do_log(lg=None):
    lg = lg or MEN
    print("== LOG ==")
    try:
        ratings, proj, lines, _ = cbb.load_torvik(max_age_hours=TORVIK_MAX_AGE_HOURS, **_torvik_kw(lg))
    except cbb.RobotsDisallowed as e:
        print(f"  Torvik: {e}. Nothing logged.")
        return
    except Exception as e:  # noqa: BLE001
        print(f"  Torvik ratings unavailable ({type(e).__name__}: {e}). Nothing logged.")
        return
    for ln in lines:
        print("  " + ln)
    if not proj:
        print("  Torvik schedule missing: site falls back to home/away as FanDuel lists it, "
              "and the Torvik number to Barthag log5.")

    try:
        slate, _ = fanduel_today(lg)
    except fd.OddsError as e:
        print(f"  FanDuel prices unavailable: {e}. Nothing logged.")
        return

    rows = read_rows(lg)
    today = date.today().isoformat()
    # a row voided for a wrong team match does not count as logged, so that game can be logged again
    seen = {(r["date"], r["game_id"]) for r in rows
            if not (r.get("status") == "void" and (r.get("note") or "").startswith(BAD_MATCH_NOTE))}
    matcher = lg.matcher(ratings)
    logged, skipped = [], OrderedDict(started=[], no_price=[], unmatched=[], already=[])

    for s in slate:
        label = f"{s['away']} @ {s['home']}"
        if (today, s["id"]) in seen:
            skipped["already"].append(label)
            continue
        if s["started"]:
            skipped["started"].append(label)
            continue
        if s["home_ml"] is None or s["away_ml"] is None:
            skipped["no_price"].append(label)
            continue
        g = {"away": s["away"], "home": s["home"], "away_price": s["away_ml"],
             "home_price": s["home_ml"], "neutral": False}
        e = cbb.evaluate_game(g, ratings, proj, matcher, allow_illinois=True, hca=lg.hca, sd=lg.sd)
        if e["skip"]:
            skipped["unmatched"].append(f"{label} ({e['skip']})")
            continue
        g = e["g"]                       # may be flipped to Torvik's true home side
        flipped = g["home"] != s["home"]
        spread_home = s["spread_home"]
        if flipped and spread_home is not None:
            spread_home = -spread_home

        sides = {}
        for side, team, p_ours, p_tv, price in (
                ("home", e["h"], e["p_home"], e["t_home"], g["home_price"]),
                ("away", e["aw"], 1 - e["p_home"], None if e["t_home"] is None else 1 - e["t_home"],
                 g["away_price"])):
            _, p_use, _, _, _ = cbb.price_side(p_ours, p_tv, price, STAKE)
            sides[side] = {"team": team, "p": p_use, "price": price}
        mk_away, mk_home = devig(g["away_price"], g["home_price"])
        sides["home"]["mkt"], sides["away"]["mkt"] = mk_home, mk_away

        fav = "home" if sides["home"]["p"] >= sides["away"]["p"] else "away"
        pick = max(("home", "away"), key=lambda k: sides[k]["p"] - sides[k]["mkt"])
        edge = (sides[pick]["p"] - sides[pick]["mkt"]) * 100
        excluded = bool(e["illinois"])
        flag = (edge >= FLAG_EDGE_PTS) and not excluded

        row = {"date": today, "game_id": s["id"], "tip_ct": s["start"].strftime("%Y-%m-%d %H:%M"),
               "game": e["label"], "away": g["away"], "home": g["home"], "neutral": g["neutral"],
               "model_fav": sides[fav]["team"], "model_prob_fav": f"{sides[fav]['p']:.4f}",
               "market_prob_fav": f"{sides[fav]['mkt']:.4f}",
               "pick": sides[pick]["team"], "pick_ml": sides[pick]["price"],
               "pick_model_prob": f"{sides[pick]['p']:.4f}", "pick_market_prob": f"{sides[pick]['mkt']:.4f}",
               "edge_pts": f"{edge:.1f}", "flag": flag, "excluded": excluded,
               "away_ml": g["away_price"], "home_ml": g["home_price"],
               "model_spread_home": f"{-e['margin']:+.1f}",
               "market_spread_home": "" if spread_home is None else f"{spread_home:+g}",
               "ours_home": f"{e['p_home']:.4f}", "torvik_home": f"{e['t_home']:.4f}",
               "torvik_source": e["src"], "away_torvik": e["aw"], "home_torvik": e["h"],
               "logged_at": datetime.now().strftime("%Y-%m-%d %H:%M"), "status": "open"}
        rows.append(row)
        logged.append(row)

    write_rows(rows, lg)
    print(f"\n  Logged {len(logged)} game(s) for {today} -> {os.path.relpath(lg.csv_path, HERE)}")
    if logged:
        print(f"  {'tip CT':6s} {'game':58s} {'pick':20s} {'ML':>6s} {'model':>6s} {'mkt':>6s} "
              f"{'edge':>6s} {'spr mdl/mkt':>12s}  flag")
        for r in logged:
            mark = "FLAG" if r["flag"] else ("excluded (IL)" if r["excluded"] else "")
            print(f"  {r['tip_ct'][11:]:6s} {r['game'][:58]:58s} {r['pick'][:20]:20s} "
                  f"{cbb.fmt_price(r['pick_ml']):>6s} {float(r['pick_model_prob'])*100:5.1f}% "
                  f"{float(r['pick_market_prob'])*100:5.1f}% {float(r['edge_pts']):+6.1f} "
                  f"{r['model_spread_home']:>5s}/{r['market_spread_home'] or 'n/a':>5s}  {mark}")
        print(f"  Flagged today: {sum(1 for r in logged if r['flag'])}")
    for k, what in (("started", "already tipped, not logged"), ("no_price", "no FanDuel moneyline"),
                    ("unmatched", "no Torvik match (non-D1 or name needs an alias)"),
                    ("already", "already logged today")):
        if skipped[k]:
            print(f"  {len(skipped[k])} {what}: " + "; ".join(skipped[k][:8])
                  + (" ..." if len(skipped[k]) > 8 else ""))


# ----------------------------------------------------------------------------- --settle
def espn_events(ymd, cache, lg=None):
    if ymd not in cache:
        req = urllib.request.Request((lg or MEN).espn_scoreboard.format(ymd=ymd), headers={"User-Agent": "cbb_paper/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            cache[ymd] = json.load(resp).get("events", [])
    return cache[ymd]


def espn_game(row, matcher, cache, lg=None):
    """Find the row's game on ESPN (tip date, then the next day for late tips). Returns
    (state, {torvik_name: score}) where state is 'final', 'void', 'pending' or 'notfound'."""
    want = {row["home_torvik"], row["away_torvik"]}
    tip = datetime.strptime(row["tip_ct"], "%Y-%m-%d %H:%M")
    for d in (tip.date(), tip.date() + timedelta(days=1)):
        for ev in espn_events(d.strftime("%Y%m%d"), cache, lg):
            comp = (ev.get("competitions") or [{}])[0]
            teams = {}
            for c in comp.get("competitors", []):
                t = c.get("team", {})
                name = None
                for cand in (t.get("displayName"), t.get("location"), t.get("shortDisplayName")):
                    if cand:
                        name, _ = matcher.match(cand)
                        if name in want:
                            break
                teams[name] = c.get("score")
            if set(teams) != want:
                continue
            st = (ev.get("status") or {}).get("type", {})
            if st.get("completed") and st.get("state") == "post":
                return "final", {k: int(float(v)) for k, v in teams.items()}
            if st.get("name") in ("STATUS_CANCELED", "STATUS_POSTPONED", "STATUS_FORFEIT"):
                return "void", {}
            return "pending", {}
    return "notfound", {}


def _torvik_kw(lg):
    return dict(prefix=lg.torvik_prefix, cache_prefix=lg.torvik_cache_prefix, label=lg.torvik_label)


def names_matcher(lg=None):
    """Team-name matching only needs Torvik's team list: use whatever ratings file is cached
    (any age), and download only if there is none at all."""
    lg = lg or MEN
    text, _ = cbb.fetch(f"{cbb.BASE}/{lg.torvik_prefix}{cbb.SEASON}_team_results.csv",
                        f"{lg.torvik_cache_prefix}{cbb.SEASON}_team_results.csv", max_age_hours=24 * 365)
    return lg.matcher(cbb.load_ratings(text)[0])


def do_rematch(lg=None):
    """Re-check every row's FanDuel names against the current matcher. A row whose stored Torvik
    team differs is voided (it never counts) with a note; if the game hasn't tipped, the next
    --log logs it again with the right teams."""
    print("== REMATCH ==")
    rows = read_rows(lg)
    matcher = names_matcher(lg)
    voided = 0
    for r in rows:
        if r.get("status") == "void":
            continue
        wrong = []
        for side in ("away", "home"):
            t, _ = matcher.match(r[side])
            if t != r[f"{side}_torvik"]:
                wrong.append(f"{r[side]} was {r[side + '_torvik']}, should be {t or 'unmatched'}")
        if wrong:
            r.update(status="void", result="void", pnl="0.00", fav_won="",
                     note=f"{BAD_MATCH_NOTE}: " + "; ".join(wrong))
            voided += 1
            print(f"  void {r['date']} {r['game']}: " + "; ".join(wrong))
    write_rows(rows, lg)
    print(f"  {voided} row(s) voided; {len(rows)} checked.")


def do_settle(lg=None):
    print("== SETTLE ==")
    rows = read_rows(lg)
    todo = [r for r in rows if r.get("status") == "open"
            and datetime.strptime(r["tip_ct"], "%Y-%m-%d %H:%M") < datetime.now()]
    if not todo:
        print("  Nothing to settle.")
        return
    try:
        matcher = names_matcher(lg)
    except Exception as e:  # noqa: BLE001
        print(f"  Can't load Torvik team names to match ESPN ({e}); nothing settled.")
        return
    cache, done, waiting, missing = {}, 0, 0, []
    for r in todo:
        try:
            state, scores = espn_game(r, matcher, cache, lg)
        except Exception as e:  # noqa: BLE001
            print(f"  ESPN scoreboard unavailable ({type(e).__name__}); stopping, rows stay open.")
            break
        if state == "pending":
            waiting += 1
            continue
        if state == "notfound":
            missing.append(f"{r['game']} ({r['tip_ct']})")
            continue
        if state == "void":
            r.update(status="void", result="void", pnl="0.00", fav_won="")
            done += 1
            continue
        hs, as_ = scores[r["home_torvik"]], scores[r["away_torvik"]]
        r["home_score"], r["away_score"] = hs, as_
        winner = r["home_torvik"] if hs > as_ else (r["away_torvik"] if as_ > hs else None)
        if winner is None:
            r.update(result="push", pnl="0.00", fav_won="")
        else:
            won = winner == r["pick"]
            r["result"] = "win" if won else "loss"
            r["pnl"] = f"{profit(int(r['pick_ml'])) if won else -STAKE:.2f}"
            r["fav_won"] = winner == r["model_fav"]
        r["status"] = "final"
        done += 1
    write_rows(rows, lg)
    print(f"  Settled {done}; {waiting} not final yet (left open).")
    if missing:
        print(f"  {len(missing)} not found on ESPN (left open): " + "; ".join(missing[:6])
              + (" ..." if len(missing) > 6 else ""))


# ----------------------------------------------------------------------------- --report
def _record(rs):
    w = sum(1 for r in rs if r["result"] == "win")
    l = sum(1 for r in rs if r["result"] == "loss")
    p = sum(1 for r in rs if r["result"] == "push")
    pnl = sum(fnum(r["pnl"]) or 0.0 for r in rs)
    n = w + l + p
    roi = pnl / (STAKE * n) * 100 if n else 0.0
    return w, l, p, pnl, roi


def do_report(lg=None):
    print("== REPORT (paper only) ==")
    rows = read_rows(lg)
    if not rows:
        print("  No games logged yet.")
        print(f"UNLOCK: NO - 0 flagged games settled, {UNLOCK_MIN_FLAGGED} to go.")
        return
    void = [r for r in rows if r["status"] == "void"]
    live = [r for r in rows if not is_true(r["excluded"]) and r["status"] != "void"]
    settled = [r for r in live if r["status"] == "final"]
    days = sorted({r["date"] for r in rows})
    n_excl = sum(1 for r in rows if is_true(r["excluded"]) and r["status"] != "void")
    print(f"  Games logged: {len(rows)} ({n_excl} excluded, Illinois; {len(void)} void)  |  "
          f"days of data: {len(days)} ({days[0]} to {days[-1]})  |  settled: {len(settled)}  |  "
          f"open: {sum(1 for r in live if r['status'] == 'open')}")

    flagged = [r for r in live if is_true(r["flag"])]
    fs = [r for r in flagged if r["status"] == "final"]
    w, l, p, pnl, roi = _record(fs)
    print(f"\n  Flagged picks: {len(flagged)} logged, {len(fs)} settled  |  record {w}-{l}"
          + (f"-{p}" if p else "") + f"  |  P&L ${pnl:+.2f} at $10 flat  |  ROI {roi:+.1f}%")

    print("\n  Calibration, model favorite (all non-excluded settled games):")
    print(f"    {'bucket':8s} {'n':>4s} {'predicted':>10s} {'actual':>8s}")
    buckets = [("<50", 0.0, 0.5), ("50-60", 0.5, 0.6), ("60-70", 0.6, 0.7), ("70-80", 0.7, 0.8), ("80+", 0.8, 1.01)]
    cal = [r for r in settled if r["fav_won"] in ("True", "False")]
    for name, lo, hi in buckets:
        b = [r for r in cal if lo <= float(r["model_prob_fav"]) < hi]
        if not b and name == "<50":
            continue
        if b:
            pred = sum(float(r["model_prob_fav"]) for r in b) / len(b) * 100
            act = sum(1 for r in b if r["fav_won"] == "True") / len(b) * 100
            print(f"    {name:8s} {len(b):4d} {pred:9.1f}% {act:7.1f}%")
        else:
            print(f"    {name:8s} {0:4d} {'-':>10s} {'-':>8s}")

    lo, hi = FAV_BAND
    band = [r for r in fs if lo <= int(r["pick_ml"]) <= hi]
    w, l, p, pnl, roi = _record(band)
    pred = (sum(float(r["pick_model_prob"]) for r in band) / len(band) * 100) if band else 0.0
    act = (w / (w + l) * 100) if (w + l) else 0.0
    print(f"\n  Flagged favorites priced {hi} to {lo}: {len(band)} settled  |  record {w}-{l}"
          + (f"  |  hit {act:.1f}% vs model {pred:.1f}%  |  P&L ${pnl:+.2f}  |  ROI {roi:+.1f}%" if band else ""))

    favs = [r for r in fs if int(r["pick_ml"]) < 0 and r["result"] in ("win", "loss")]
    fav_pred = sum(float(r["pick_model_prob"]) for r in favs) / len(favs) if favs else None
    fav_act = sum(1 for r in favs if r["result"] == "win") / len(favs) if favs else None
    fav_ok = favs and fav_act >= fav_pred
    fav_txt = (f"flagged favorites hit {fav_act*100:.1f}% vs model {fav_pred*100:.1f}% over {len(favs)}"
               if favs else "no settled flagged favorites yet")
    print()
    if len(fs) >= UNLOCK_MIN_FLAGGED and fav_ok:
        print(f"UNLOCK: YES - {len(fs)} flagged games settled; {fav_txt}.")
    else:
        need = max(0, UNLOCK_MIN_FLAGGED - len(fs))
        why = [f"{need} more flagged games needed ({len(fs)}/{UNLOCK_MIN_FLAGGED} settled)"] if need else []
        if not fav_ok:
            why.append(fav_txt + (" (below the model's rate)" if favs else ""))
        print("UNLOCK: NO - " + "; ".join(why) + ".")


# ----------------------------------------------------------------------------- main
def main(lg=None, doc=None):
    lg = lg or MEN
    ap = argparse.ArgumentParser(description=doc or __doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--log", action="store_true", help="log today's slate")
    ap.add_argument("--settle", action="store_true", help="settle finished games")
    ap.add_argument("--report", action="store_true", help="print the record and the UNLOCK line")
    ap.add_argument("--rematch", action="store_true",
                    help="void rows whose teams the current matcher resolves differently (not part of the default run)")
    a = ap.parse_args()
    if not (a.log or a.settle or a.report or a.rematch):
        a.settle = a.log = a.report = True
    print(f"{lg.prog}  {datetime.now():%Y-%m-%d %H:%M}  (paper only: no bets are placed)\n")
    if a.rematch:
        do_rematch(lg)
        print()
    if a.settle:
        do_settle(lg)
        print()
    if a.log:
        do_log(lg)
        print()
    if a.report:
        do_report(lg)


if __name__ == "__main__":
    sys.exit(main())
