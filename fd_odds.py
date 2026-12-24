#!/usr/bin/env python3
"""fd_odds.py - pull current FanDuel odds from The Odds API (v4) into CSV files.

READ-ONLY: this tool only reads odds. It never places bets.

Commands:
  python3 fd_odds.py board <sport> [--today] [--upcoming]
  python3 fd_odds.py props <sport> "<team>" [--today] [--player "<name substring>"]
  python3 fd_odds.py alts  <sport> "<team>" [--today]
  python3 fd_odds.py budget
  python3 fd_odds.py today                 tonight's NBA + NHL, NCAAB moneylines, star points lines
  python3 fd_odds.py today <sport> [--slot HH:MM] [--first "Team A,Team B"] [--props "<team>"]
  python3 fd_odds.py fair <sport> [--date today|tomorrow]    FanDuel prices vs multi-book fair odds
  python3 fd_odds.py token <sport> --boost 30 --stake 10 --legs 3 [--min 250] [--max 400] [--date today|tomorrow]
  python3 fd_odds.py earlywin [--date today|tomorrow] [--stake 5]    NBA Early Win token math
"""

import argparse
import csv
import hashlib
import json
import math
import os
import re
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone

try:
    import requests
except ModuleNotFoundError:
    # Plain `python3 fd_odds.py` on the Mac: requests lives in this folder's .venv, so re-run there.
    _venv = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".venv")
    _venv_py = os.path.join(_venv, "bin", "python")
    if __name__ != "__main__" or not os.path.exists(_venv_py) or os.path.realpath(sys.prefix) == os.path.realpath(_venv):
        raise
    os.execv(_venv_py, [_venv_py, os.path.abspath(__file__)] + sys.argv[1:])

API_BASE = "https://api.the-odds-api.com"
BASE_PARAMS = {"regions": "us", "bookmakers": "fanduel", "oddsFormat": "american"}
CACHE_MAX_AGE_SEC = 10 * 60

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "odds")
CACHE_DIR = os.path.join(OUT_DIR, "cache")
KEY_FILE = os.path.join(HERE, ".odds_api_key")

SPORTS = {
    "nfl": "americanfootball_nfl",
    "nba": "basketball_nba",
    "nhl": "icehockey_nhl",
    "ncaaf": "americanfootball_ncaaf",
    "ncaab": "basketball_ncaab",
    "wncaab": "basketball_wncaab",
    "mlb": "baseball_mlb",
    "epl": "soccer_epl",
    "boxing": "boxing_boxing",
}

FOOTBALL_PROPS = ["player_pass_yds", "player_rush_yds", "player_reception_yds",
                  "player_receptions", "player_anytime_td"]
BASKETBALL_PROPS = ["player_points", "player_rebounds", "player_assists"]
HOCKEY_PROPS = ["player_shots_on_goal", "player_points"]
PROP_MARKETS = {
    "nfl": FOOTBALL_PROPS, "ncaaf": FOOTBALL_PROPS,
    "nba": BASKETBALL_PROPS, "ncaab": BASKETBALL_PROPS,
    "nhl": HOCKEY_PROPS,
}


class OddsError(Exception):
    """A user-facing error with a clear message."""


# --------------------------------------------------------------------------- time
def _chicago_tz():
    """America/Chicago via zoneinfo; fall back to US DST rules if tzdata is missing."""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/Chicago")
    except Exception:
        return None


_CT = _chicago_tz()


def _nth_sunday(year, month, n):
    d = datetime(year, month, 1)
    d += timedelta(days=(6 - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def to_chicago(dt_utc):
    if _CT is not None:
        return dt_utc.astimezone(_CT)
    # Fallback: CDT (UTC-5) from 2nd Sun Mar 2am local to 1st Sun Nov 2am local, else CST (UTC-6).
    y = dt_utc.year
    dst_start = _nth_sunday(y, 3, 2).replace(hour=8, tzinfo=timezone.utc)   # 2am CST = 08Z
    dst_end = _nth_sunday(y, 11, 1).replace(hour=7, tzinfo=timezone.utc)    # 2am CDT = 07Z
    off = -5 if dst_start <= dt_utc < dst_end else -6
    return dt_utc.astimezone(timezone(timedelta(hours=off)))


def parse_utc(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def now_ct():
    return to_chicago(datetime.now(timezone.utc))


def stamp():
    return now_ct().strftime("%Y%m%d_%H%M")


# --------------------------------------------------------------------------- api
def load_key():
    key = os.environ.get("ODDS_API_KEY", "").strip()
    if not key and os.path.isfile(KEY_FILE):
        with open(KEY_FILE, encoding="utf-8") as f:
            key = f.read().strip()
    if not key:
        raise OddsError("No API key found. Set ODDS_API_KEY or put the key in "
                        f"{KEY_FILE} (see README.md).")
    return key


def _cache_key(path, params):
    p = {k: v for k, v in params.items() if k != "apiKey"}  # never write the key to disk
    raw = path + "?" + "&".join(f"{k}={p[k]}" for k in sorted(p))
    slug = re.sub(r"[^A-Za-z0-9]+", "_", path.strip("/"))[:80]
    return f"{slug}_{hashlib.sha1(raw.encode()).hexdigest()[:10]}"


def _find_cache(key):
    if not os.path.isdir(CACHE_DIR):
        return None
    best = None
    for name in os.listdir(CACHE_DIR):
        if name.startswith(key + "_") and name.endswith(".json"):
            full = os.path.join(CACHE_DIR, name)
            if best is None or os.path.getmtime(full) > os.path.getmtime(best):
                best = full
    if best and time.time() - os.path.getmtime(best) < CACHE_MAX_AGE_SEC:
        return best
    return None


def _print_budget(headers, cached=False, cached_age=None):
    rem = headers.get("x-requests-remaining", "?")
    used = headers.get("x-requests-used", "?")
    last = headers.get("x-requests-last", "?")
    if cached:
        print(f"[cache hit, {cached_age:.0f}s old - 0 requests spent] "
              f"remaining as of that call: {rem}")
    else:
        print(f"[requests] this call cost: {last} | used: {used} | remaining: {rem}")


def api_get(path, params=None, use_cache=True):
    params = dict(params or {})
    key = _cache_key(path, params)
    if use_cache and use_cache != "write":      # "write": always call the API, but still save the result
        hit = _find_cache(key)
        if hit:
            with open(hit, encoding="utf-8") as f:
                blob = json.load(f)
            _print_budget(blob.get("headers", {}), cached=True,
                          cached_age=time.time() - os.path.getmtime(hit))
            return blob["data"], blob.get("headers", {})

    params["apiKey"] = load_key()
    try:
        r = requests.get(API_BASE + path, params=params, timeout=20)
    except requests.RequestException as e:
        # Strip the URL (which contains the key) from the message.
        raise OddsError(f"Network error talking to The Odds API: {type(e).__name__}") from None

    headers = {k.lower(): v for k, v in r.headers.items() if k.lower().startswith("x-requests")}
    try:
        data = r.json()
    except ValueError:
        data = None

    if r.status_code != 200:
        msg = (data or {}).get("message", "") if isinstance(data, dict) else ""
        code = (data or {}).get("error_code", "") if isinstance(data, dict) else ""
        blob = f"{code} {msg}".upper()
        if "OUT_OF_USAGE" in blob or "QUOTA" in blob or headers.get("x-requests-remaining") == "0":
            raise OddsError("Quota exceeded: your monthly request budget is used up "
                            f"(API said: {msg or code}).")
        if r.status_code == 401:
            raise OddsError(f"Bad or inactive API key (401). API said: {msg or code or 'unauthorized'}")
        if r.status_code == 429:
            raise OddsError("Rate limited (429) - too many requests too fast. Wait a few seconds and retry.")
        if r.status_code == 422:
            raise OddsError(f"Request rejected (422): {msg or code}")
        if r.status_code == 404:
            raise OddsError(f"Not found (404): {msg or path}")
        raise OddsError(f"HTTP {r.status_code} from The Odds API: {msg or code}")

    _print_budget(headers)
    if use_cache:
        os.makedirs(CACHE_DIR, exist_ok=True)
        fname = os.path.join(CACHE_DIR, f"{key}_{datetime.now().strftime('%Y%m%d_%H%M')}.json")
        with open(fname, "w", encoding="utf-8") as f:
            json.dump({"path": path, "params": {k: v for k, v in params.items() if k != "apiKey"},
                       "headers": headers, "data": data}, f)
    return data, headers


# --------------------------------------------------------------------------- helpers
def sport_key(sport):
    s = sport.lower()
    if s not in SPORTS:
        raise OddsError(f"Unknown sport '{sport}'. Use one of: {', '.join(SPORTS)}")
    return SPORTS[s]


def fanduel(game):
    for b in game.get("bookmakers") or []:
        if b.get("key") == "fanduel":
            return b
    return None


def market(book, key):
    for m in (book or {}).get("markets", []):
        if m.get("key") == key:
            return m.get("outcomes", [])
    return []


def fmt_price(p):
    if p is None or p == "":
        return ""
    p = int(round(float(p)))
    return f"+{p}" if p > 0 else str(p)


def fmt_point(x, signed=False):
    if x is None or x == "":
        return ""
    x = float(x)
    s = f"{x:g}"
    return f"+{s}" if signed and x > 0 else s


def safe(s):
    return re.sub(r"[^A-Za-z0-9]+", "", s or "")[:20] or "x"


def write_csv(path, cols, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"\nWrote {len(rows)} rows -> {os.path.relpath(path)}")


def print_table(cols, rows, headers=None):
    headers = headers or cols
    data = [[str(r.get(c, "")) for c in cols] for r in rows]
    widths = [max([len(h)] + [len(d[i]) for d in data]) for i, h in enumerate(headers)]
    line = "  ".join(h.ljust(w) for h, w in zip(headers, widths))
    print(line)
    print("-" * len(line))
    for d in data:
        print("  ".join(v.ljust(w) for v, w in zip(d, widths)))


def ct_str(iso):
    return to_chicago(parse_utc(iso)).strftime("%Y-%m-%d %H:%M CT")


# Words that turn a school name into a *different* school ("Michigan" -> "Michigan St").
_QUALIFIERS = {"st", "st.", "state", "tech", "a&m", "a&t", "central", "southern", "christian",
               "(oh)", "(fl)", "(pa)", "(ny)", "-", "international", "baptist"}


def _tokens(s):
    return re.sub(r"[^a-z0-9&().' -]+", " ", s.lower()).split()


def _match_tier(query, team):
    """Lower is better. None = no match.
    0 exact full name; 1 team starts with the query as whole words ("Kentucky" -> Kentucky
    Wildcats); 2 same but the next word makes it another school ("Michigan" -> Michigan St
    Spartans); 3 query appears as whole words elsewhere
    ("Kentucky" -> Eastern Kentucky Colonels, "Giants" -> New York Giants); 4 plain substring."""
    q, t = _tokens(query), _tokens(team)
    if not q:
        return None
    if q == t:
        return 0
    if t[:len(q)] == q:
        nxt = t[len(q)] if len(t) > len(q) else ""
        return 2 if nxt in _QUALIFIERS else 1
    for i in range(len(t) - len(q) + 1):
        if t[i:i + len(q)] == q:
            return 3
    return 4 if query.lower() in team.lower() else None


def find_event(sk, needle, today_only=False):
    """Pick one game by team name using /events (costs no quota).
    Prefers exact / whole-name matches; if the best match is still more than one team,
    lists them all and stops before any paid request is made."""
    events, _ = api_get(f"/v4/sports/{sk}/events", {})
    if today_only:
        today = now_ct().date()
        events = [e for e in events if to_chicago(parse_utc(e["commence_time"])).date() == today]
    scored = []  # (tier, team, event)
    for e in events:
        tiers = [(_match_tier(needle, t), t) for t in (e["home_team"], e["away_team"])]
        tiers = [(tier, t) for tier, t in tiers if tier is not None]
        if tiers:
            tier, team = min(tiers)
            scored.append((tier, team, e))
    if not scored:
        teams = sorted({t for e in events for t in (e["home_team"], e["away_team"])})
        scope = " today (Chicago time)" if today_only else ""
        raise OddsError(f"No game{scope} matches '{needle}'. "
                        f"{len(events)} games listed; teams include: {', '.join(teams[:30])}"
                        + (" ..." if len(teams) > 30 else ""))
    best = min(t for t, _, _ in scored)
    top = sorted([x for x in scored if x[0] == best], key=lambda x: x[2]["commence_time"])
    teams = sorted({team for _, team, _ in top})
    if len(teams) > 1:
        lines = "\n".join(f"  - {e['away_team']} @ {e['home_team']}  ({ct_str(e['commence_time'])})"
                          for _, _, e in top)
        raise OddsError(f"'{needle}' is ambiguous - it matches {len(teams)} teams "
                        f"({', '.join(teams)}). No requests spent. Use more of the name.\n{lines}")
    ev = top[0][2]
    if len(top) > 1:
        others = "; ".join(f"{e['away_team']} @ {e['home_team']} ({ct_str(e['commence_time'])})"
                           for _, _, e in top[1:4])
        print(f"Note: {teams[0]} has {len(top)} games listed. Using the soonest. Others: {others}")
    weaker = [x for x in scored if x[0] > best]
    if weaker:
        print(f"Note: '{needle}' also loosely matches: "
              + ", ".join(sorted({team for _, team, _ in weaker})[:5]) + " (ignored)")
    live = " - IN PROGRESS, these are live in-game lines" if parse_utc(ev["commence_time"]) <= datetime.now(timezone.utc) else ""
    print(f"Game: {ev['away_team']} @ {ev['home_team']}  ({ct_str(ev['commence_time'])}){live}")
    return ev


def event_odds(sk, ev, markets):
    params = dict(BASE_PARAMS, markets=",".join(markets))
    data, _ = api_get(f"/v4/sports/{sk}/events/{ev['id']}/odds", params)
    book = fanduel(data)
    if not book:
        print(f"FanDuel has no odds posted for {ev['away_team']} @ {ev['home_team']} "
              f"in markets: {', '.join(markets)}")
    return book


# --------------------------------------------------------------------------- commands
BOARD_COLS = ["game_id", "commence_time_ct", "away", "home", "away_ml", "home_ml",
              "spread_home", "spread_home_price", "spread_away_price",
              "total", "over_price", "under_price", "live"]


def cmd_board(args):
    sk = sport_key(args.sport)
    params = dict(BASE_PARAMS, markets="h2h,spreads,totals")
    games, _ = api_get(f"/v4/sports/{sk}/odds", params)
    cols = BOARD_COLS + (["draw_ml"] if args.sport.lower() == "epl" else [])

    today = now_ct().date()
    now_utc = datetime.now(timezone.utc)
    rows, missing, skipped_live = [], [], 0
    for g in sorted(games, key=lambda g: g["commence_time"]):
        start = to_chicago(parse_utc(g["commence_time"]))
        if args.today and start.date() != today:
            continue
        is_live = parse_utc(g["commence_time"]) <= now_utc
        if args.upcoming and is_live:
            skipped_live += 1
            continue
        home, away = g["home_team"], g["away_team"]
        row = {"game_id": g["id"], "commence_time_ct": start.strftime("%Y-%m-%d %H:%M"),
               "away": away, "home": home, "live": "yes" if is_live else "no"}
        book = fanduel(g)
        if not book:
            missing.append(f"{away} @ {home} ({start:%a %H:%M} CT)")
        for o in market(book, "h2h"):
            if o["name"] == home:
                row["home_ml"] = fmt_price(o["price"])
            elif o["name"] == away:
                row["away_ml"] = fmt_price(o["price"])
            elif o["name"].lower() == "draw":
                row["draw_ml"] = fmt_price(o["price"])
        for o in market(book, "spreads"):
            if o["name"] == home:
                row["spread_home"] = fmt_point(o.get("point"), signed=True)
                row["spread_home_price"] = fmt_price(o["price"])
            elif o["name"] == away:
                row["spread_away_price"] = fmt_price(o["price"])
        for o in market(book, "totals"):
            if o["name"] == "Over":
                row["total"] = fmt_point(o.get("point"))
                row["over_price"] = fmt_price(o["price"])
            elif o["name"] == "Under":
                row["under_price"] = fmt_price(o["price"])
        rows.append(row)

    if skipped_live:
        print(f"Skipped {skipped_live} game(s) already in progress (--upcoming).")
    if not rows:
        scope = "today (Chicago time)" if args.today else "right now"
        extra = " that haven't started yet" if args.upcoming else ""
        print(f"No {args.sport.upper()} games{extra} listed {scope}.")
        return
    tag = ("_today" if args.today else "") + ("_upcoming" if args.upcoming else "")
    path = os.path.join(OUT_DIR, f"{args.sport.lower()}_board{tag}_{stamp()}.csv")
    print()
    tcols = ["live", "commence_time_ct", "away", "home", "away_ml", "home_ml", "spread_home",
             "spread_home_price", "spread_away_price", "total", "over_price", "under_price"]
    theads = ["live", "start CT", "away", "home", "a ML", "h ML", "h sprd", "h px", "a px",
              "total", "o px", "u px"]
    if "draw_ml" in cols:
        tcols.append("draw_ml"); theads.append("draw")
    print_table(tcols, rows, theads)
    if missing:
        print(f"\nFanDuel has NO odds for {len(missing)} game(s) (kept as blank rows):")
        for m in missing:
            print(f"  - {m}")
    write_csv(path, cols, rows)


PROP_COLS = ["game", "player", "market", "line", "over_price", "under_price"]


def cmd_props(args):
    sport = args.sport.lower()
    sk = sport_key(sport)
    if sport not in PROP_MARKETS:
        raise OddsError(f"Props aren't configured for {sport}. Supported: {', '.join(PROP_MARKETS)}")
    ev = find_event(sk, args.query, today_only=args.today)
    book = event_odds(sk, ev, PROP_MARKETS[sport])
    game = f"{ev['away_team']} @ {ev['home_team']}"
    grouped = {}
    for m in (book or {}).get("markets", []):
        for o in m.get("outcomes", []):
            player = o.get("description") or o.get("name")
            k = (player, m["key"], o.get("point"))
            row = grouped.setdefault(k, {"game": game, "player": player, "market": m["key"],
                                         "line": fmt_point(o.get("point"))})
            side = (o.get("name") or "").lower()
            if side in ("under", "no"):
                row["under_price"] = fmt_price(o["price"])
            else:  # Over / Yes (anytime TD has no line, just a Yes price)
                row["over_price"] = fmt_price(o["price"])
    rows = sorted(grouped.values(), key=lambda r: (r["market"], r["player"], float(r["line"] or 0)))
    if args.player:
        rows = [r for r in rows if args.player.lower() in r["player"].lower()]
    if not rows:
        print("No FanDuel player props found for this game"
              + (f" matching player '{args.player}'." if args.player else "."))
        return
    print()
    print_table(["player", "market", "line", "over_price", "under_price"], rows,
                ["player", "market", "line", "over/yes", "under/no"])
    path = os.path.join(OUT_DIR, f"{sport}_props_{safe(ev['away_team'])}_{safe(ev['home_team'])}_{stamp()}.csv")
    write_csv(path, PROP_COLS, rows)


ALT_COLS = ["game", "market", "line", "home_or_over_price", "away_or_under_price"]


def cmd_alts(args):
    sport = args.sport.lower()
    sk = sport_key(sport)
    ev = find_event(sk, args.query, today_only=args.today)
    book = event_odds(sk, ev, ["alternate_spreads", "alternate_totals"])
    home, away = ev["home_team"], ev["away_team"]
    game = f"{away} @ {home}"
    rows = {}
    # Spreads: one row per home line; the away price is the mirrored line (-point).
    sp = market(book, "alternate_spreads")
    away_px = {float(o["point"]): o["price"] for o in sp if o["name"] == away and o.get("point") is not None}
    for o in sp:
        if o["name"] == home and o.get("point") is not None:
            pt = float(o["point"])
            rows[("spread", pt)] = {"game": game, "market": f"alt_spread ({home})",
                                    "line": fmt_point(pt, signed=True),
                                    "home_or_over_price": fmt_price(o["price"]),
                                    "away_or_under_price": fmt_price(away_px.get(-pt))}
    for pt, px in away_px.items():  # away lines with no home mirror
        if ("spread", -pt) not in rows:
            rows[("spread", -pt)] = {"game": game, "market": f"alt_spread ({home})",
                                     "line": fmt_point(-pt, signed=True),
                                     "away_or_under_price": fmt_price(px)}
    for o in market(book, "alternate_totals"):
        if o.get("point") is None:
            continue
        pt = float(o["point"])
        r = rows.setdefault(("total", pt), {"game": game, "market": "alt_total",
                                            "line": fmt_point(pt)})
        if o["name"] == "Over":
            r["home_or_over_price"] = fmt_price(o["price"])
        elif o["name"] == "Under":
            r["away_or_under_price"] = fmt_price(o["price"])
    out = [rows[k] for k in sorted(rows)]
    if not out:
        print("No FanDuel alternate lines found for this game.")
        return
    print()
    print_table(["market", "line", "home_or_over_price", "away_or_under_price"], out,
                ["market", "line (home sprd / total)", "home/over", "away/under"])
    path = os.path.join(OUT_DIR, f"{sport}_alts_{safe(away)}_{safe(home)}_{stamp()}.csv")
    write_csv(path, ALT_COLS, out)


# --------------------------------------------------------------------------- fair odds (multi-book reference)
# PAPER ONLY. Up to 10 bookmakers in one call cost the same as one region: 1 request per market.
FAIR_BOOKS = ["fanduel", "pinnacle", "draftkings", "betmgm", "williamhill_us", "espnbet", "betrivers", "fanatics"]
FAIR_CACHE_SEC = 60 * 60
PINNACLE_FRESH_MIN = 30           # use Pinnacle if it updated within this many minutes of the pull
FAIR_MIN_BOOKS = 3                # otherwise the median of at least this many other books
FAIR_SPORTS = {"nba": "nba", "nhl": "nhl", "ncaab": "ncaab", "ncaaw": "wncaab", "nfl": "nfl", "ncaaf": "ncaaf"}


def _decimal(american):
    return 1 + (american / 100 if american > 0 else 100 / -american)


def _american(decimal):
    return (decimal - 1) * 100 if decimal >= 2 else -100 / (decimal - 1)


def devig_proportional(implied):
    total = sum(implied)
    return [q / total for q in implied]


def devig_power(implied):
    """Raise every implied probability to the one power k that makes them sum to 1."""
    lo, hi = 0.01, 100.0
    for _ in range(100):
        k = (lo + hi) / 2
        lo, hi = (k, hi) if sum(q ** k for q in implied) > 1 else (lo, k)
    return devig_proportional([q ** ((lo + hi) / 2) for q in implied])


def _day_start(date="today"):
    start = now_ct().replace(hour=0, minute=0, second=0, microsecond=0)
    return start + timedelta(days=1) if date == "tomorrow" else start


def multibook_pull(sport, day_start, markets, days=1):
    """Games on `days` Chicago dates from day_start with every FAIR_BOOKS price for `markets`.
    Reuses the newest pull in odds/cache under 60 minutes old that covers the dates, markets and books;
    otherwise 1 request per market. Returns (games, pull time in UTC)."""
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    lo = day_start.astimezone(timezone.utc).strftime(fmt)
    hi = (day_start + timedelta(days=days)).astimezone(timezone.utc).strftime(fmt)
    path = f"/v4/sports/{sport_key(sport)}/odds"
    prefix, best = re.sub(r"[^A-Za-z0-9]+", "_", path.strip("/")) + "_", None
    for name in os.listdir(CACHE_DIR) if os.path.isdir(CACHE_DIR) else []:
        full = os.path.join(CACHE_DIR, name)
        if not (name.startswith(prefix) and name.endswith(".json")):
            continue
        mtime = os.path.getmtime(full)
        if time.time() - mtime >= FAIR_CACHE_SEC or (best and mtime <= best[0]):
            continue
        try:
            with open(full, encoding="utf-8") as f:
                blob = json.load(f)
            q = blob["params"]
            if (blob["path"] == path and set(markets) <= set(q["markets"].split(","))
                    and set(FAIR_BOOKS) <= set(q["bookmakers"].split(","))
                    and q.get("commenceTimeFrom", lo) <= lo and q.get("commenceTimeTo", hi) >= hi):
                best = (mtime, blob["data"], blob.get("headers", {}))
        except (ValueError, KeyError, OSError):
            continue
    if best:
        pulled, games = best[0], best[1]
        _print_budget(best[2], cached=True, cached_age=time.time() - pulled)
    else:
        games, _ = api_get(path, {"bookmakers": ",".join(FAIR_BOOKS), "oddsFormat": "american",
                                  "markets": ",".join(markets), "commenceTimeFrom": lo, "commenceTimeTo": hi},
                           use_cache="write")
        pulled = time.time()
    last = (day_start + timedelta(days=days - 1)).date()
    games = sorted((g for g in games if day_start.date() <= to_chicago(parse_utc(g["commence_time"])).date() <= last),
                   key=lambda g: g["commence_time"])
    seen = {b["key"] for g in games for b in g.get("bookmakers") or []}
    if games:
        absent = [b for b in FAIR_BOOKS if b not in seen]
        print("Books with prices: " + (", ".join(b for b in FAIR_BOOKS if b in seen) or "none")
              + (f". Nothing from: {', '.join(absent)}." if absent else "."))
    return games, datetime.fromtimestamp(pulled, timezone.utc)


def _two_way(game, book, key):
    """One book's two-way market as {side: outcome}, or None unless both sides are posted on one line."""
    names = ("Over", "Under") if key == "totals" else (game["away_team"], game["home_team"])
    out = {o["name"]: o for o in market(book, key)}
    if set(out) != set(names):
        return None
    pts = [out[n].get("point") for n in names]
    if key != "h2h" and (None in pts or float(pts[0]) != float(pts[1]) * (1 if key == "totals" else -1)):
        return None
    return {n: out[n] for n in names}


def fair_lines(game, pulled):
    """Every FanDuel h2h / spreads / totals price in one game against the reference books.
    Returns {(market, side): {price, point, novig, fair, fair_prop, edge, edge_prop, flag, ref, books}}.
    fair is the power devig, fair_prop the proportional one, novig is FanDuel's own (proportional).
    Reference: Pinnacle if fresh, else the median of 3+ other books. For spreads and totals only books
    on FanDuel's exact line count. flag is "", "DISAGREE", "no reference" or "started" (no fair odds:
    in-game prices from different moments aren't comparable)."""
    out = {}
    started = parse_utc(game["commence_time"]) <= datetime.now(timezone.utc)
    for key in ("h2h", "spreads", "totals"):
        fd_side = _two_way(game, fanduel(game), key)
        if not fd_side:
            continue
        sides = list(fd_side)
        books = {}
        for b in game.get("bookmakers") or []:
            line = _two_way(game, b, key)
            if b["key"] == "fanduel" or not line:
                continue
            if key != "h2h" and float(line[sides[0]]["point"]) != float(fd_side[sides[0]]["point"]):
                continue
            implied = [1 / _decimal(float(line[s]["price"])) for s in sides]
            updated = next((m.get("last_update") for m in b["markets"] if m["key"] == key), None) or b.get("last_update")
            books[b["key"]] = {"power": devig_power(implied), "prop": devig_proportional(implied), "updated": updated}
        ref, use = None, []
        pin = books.get("pinnacle")
        if pin and pin["updated"]:
            age = abs((pulled - parse_utc(pin["updated"])).total_seconds()) / 60
            if age <= PINNACLE_FRESH_MIN:
                ref, use = f"pinnacle ({age:.0f}m)", [pin]
        if not ref:
            use = [v for k, v in books.items() if k != "pinnacle"]
            ref = f"median of {len(use)}" if len(use) >= FAIR_MIN_BOOKS else None
        nv = devig_proportional([1 / _decimal(float(fd_side[s]["price"])) for s in sides])
        for i, s in enumerate(sides):
            dec = _decimal(float(fd_side[s]["price"]))
            r = {"price": fd_side[s]["price"], "point": fd_side[s].get("point"), "novig": nv[i], "fair": None,
                 "fair_prop": None, "edge": None, "edge_prop": None, "ref": ref or "", "books": books,
                 "flag": "started" if started else "" if ref else "no reference"}
            if ref and not started:
                r["fair"] = statistics.median(b["power"][i] for b in use)
                r["fair_prop"] = statistics.median(b["prop"][i] for b in use)
                r["edge"], r["edge_prop"] = r["fair"] * dec - 1, r["fair_prop"] * dec - 1
                if r["edge"] * r["edge_prop"] < 0:
                    r["flag"] = "DISAGREE"
            out[(key, s)] = r
    return out


def _pct(x, signed=False):
    return "" if x is None else f"{x * 100:{'+' if signed else ''}.1f}%"


def _edge_cell(r):
    """Edge for a crowded table: '!' after it means the two devig methods disagree on its sign."""
    return "" if not r else _pct(r["edge"], True) + ("!" if r["flag"] == "DISAGREE" else "")


def _fair_cell(r):
    return "" if not r else {"no reference": "no ref", "started": "-"}.get(r["flag"], _pct(r["fair"]))


FAIR_COLS = ["game", "start_ct", "market", "side", "line", "price", "fair_power", "fair_proportional",
             "fanduel_novig", "edge", "edge_proportional", "flag", "reference"]


def cmd_fair(args):
    """Every FanDuel moneyline, spread and total for one date against multi-book fair odds. 3 requests
    (boxing: moneylines only, 1 request, plus the books that priced each bout)."""
    name = args.sport.lower()
    if name not in FAIR_SPORTS and name != "boxing":
        raise OddsError(f"fair doesn't support '{args.sport}'. Use one of: {', '.join(FAIR_SPORTS)}, boxing")
    day = _day_start(args.date)
    games, pulled = multibook_pull(FAIR_SPORTS.get(name, name), day,
                                   ["h2h"] if name == "boxing" else ["h2h", "spreads", "totals"])
    rows, started = [], 0
    for g in games:
        if name.startswith("ncaa") and (_is_illinois(g["away_team"]) or _is_illinois(g["home_team"])):
            continue
        if parse_utc(g["commence_time"]) <= datetime.now(timezone.utc):
            started += 1
            continue
        for (key, side), r in fair_lines(g, pulled).items():
            rows.append({"game": f"{g['away_team']} @ {g['home_team']}", "start_ct": _hhmm(g["commence_time"]),
                         "market": {"h2h": "ML", "spreads": "spread", "totals": "total"}[key], "side": side,
                         "line": fmt_point(r["point"], signed=key == "spreads"), "price": fmt_price(r["price"]),
                         "fair_power": _pct(r["fair"]), "fair_proportional": _pct(r["fair_prop"]),
                         "fanduel_novig": _pct(r["novig"]), "edge": _pct(r["edge"], True),
                         "edge_proportional": _pct(r["edge_prop"], True), "flag": r["flag"], "reference": r["ref"]})
    print(f"\n=== {name.upper()} fair odds, {day:%a %m/%d} (PAPER ONLY) ===")
    if started:
        print(f"{started} game(s) already started, not shown.")
    if name == "boxing":
        for g in games:
            print(f"  {_hhmm(g['commence_time'])}  {g['away_team']} @ {g['home_team']}: "
                  + (", ".join(b["key"] for b in g.get("bookmakers") or [] if market(b, "h2h")) or "no prices"))
        print()
    if not rows:
        print("No games with FanDuel odds that haven't started.")
        return
    shown = [dict(r, game="", start_ct="") if i and rows[i - 1]["game"] == r["game"] else r for i, r in enumerate(rows)]
    print_table(FAIR_COLS, shown, ["game", "CT", "mkt", "side", "line", "FD px", "fair pow", "fair prop", "FD no-vig",
                                   "edge", "edge prop", "flag", "reference"])
    write_csv(os.path.join(OUT_DIR, f"fair_{name}_{stamp()}.csv"), FAIR_COLS, rows)


# --------------------------------------------------------------------------- today (game-day pull)
TODAY_PROP_MARKETS = ["player_anytime_td", "player_pass_yds", "player_pass_tds", "player_rush_yds",
                      "player_reception_yds", "player_receptions"]


def _hhmm(iso):
    return to_chicago(parse_utc(iso)).strftime("%H:%M")


def _main_lines(game):
    """(away_ml, home_ml, fav_team, fav_point, fav_price, dog_team, dog_price, total, over, under)."""
    home, away = game["home_team"], game["away_team"]
    book = fanduel(game)
    ml = {o["name"]: o["price"] for o in market(book, "h2h")}
    sp = {o["name"]: o for o in market(book, "spreads")}
    tot = {o["name"]: o for o in market(book, "totals")}
    fav = dog = None
    if home in sp and away in sp:
        fav, dog = (home, away) if float(sp[home]["point"]) <= float(sp[away]["point"]) else (away, home)
    return {
        "away_ml": ml.get(away), "home_ml": ml.get(home),
        "fav": fav, "fav_point": sp[fav]["point"] if fav else None, "fav_price": sp[fav]["price"] if fav else None,
        "dog": dog, "dog_point": sp[dog]["point"] if dog else None, "dog_price": sp[dog]["price"] if dog else None,
        "total": tot.get("Over", {}).get("point"), "over": tot.get("Over", {}).get("price"),
        "under": tot.get("Under", {}).get("price"), "has_fd": book is not None,
    }


# Players whose alternate points lines `today` pulls, with their team (no game today = no request).
TODAY_STARS = {"Cooper Flagg": "Dallas Mavericks", "Shai Gilgeous-Alexander": "Oklahoma City Thunder"}
SLATE_COLS = ["sport", "game", "start_ct", "live", "team", "ml", "ml_fair", "ml_edge", "ml_ref",
              "spread", "spread_price", "spread_fair", "spread_edge", "spread_ref",
              "total", "total_price", "total_fair", "total_edge", "total_ref"]


def _is_illinois(team, _m=[]):
    """True for the Illinois schools in cbb_check.ILLINOIS (same strict name matching, no network)."""
    import cbb_check as cbb
    if not _m:
        _m.append(cbb.Matcher({}))
    return any(_m[0].aliases.get(c, c) in cbb.ILLINOIS_KEYS for c, _ in _m[0].candidates(team))


def _slate_rows(sport, games, pulled):
    """Two rows per game, away then home. The Over goes on the away row, the Under on the home row."""
    rows, missing = [], []
    for g in games:
        away, home = g["away_team"], g["home_team"]
        book = fanduel(g)
        if not book:
            missing.append(f"{away} @ {home}")
            continue
        fair = fair_lines(g, pulled)
        for team, side in ((away, "Over"), (home, "Under")):
            row = {"sport": sport.upper(), "game": f"{away} @ {home}",
                   "start_ct": to_chicago(parse_utc(g["commence_time"])).strftime("%a %m/%d %H:%M"),
                   "live": "LIVE" if parse_utc(g["commence_time"]) <= datetime.now(timezone.utc) else "",
                   "team": team}
            for key, name, tag in (("h2h", team, "ml"), ("spreads", team, "spread"), ("totals", side, "total")):
                o = next((o for o in market(book, key) if o["name"] == name), {})
                r = fair.get((key, name))
                row["ml" if tag == "ml" else tag + "_price"] = fmt_price(o.get("price"))
                if tag == "spread":
                    row["spread"] = fmt_point(o.get("point"), signed=True)
                elif tag == "total":
                    row["total"] = f"{side[0]} {fmt_point(o['point'])}" if o else ""
                row[tag + "_fair"], row[tag + "_edge"] = _fair_cell(r), _edge_cell(r)
                row[tag + "_ref"] = r["ref"] if r else ""
            rows.append(row)
    return rows, missing


def _star_lines(nba_games):
    """Alternate points lines for TODAY_STARS: one request per game with a star in it."""
    rows = []
    for g in nba_games:
        stars = [p for p, team in TODAY_STARS.items() if team in (g["away_team"], g["home_team"])]
        if not stars:
            continue
        book = event_odds(sport_key("nba"), g, ["player_points_alternate"])
        for star in stars:
            hits = [{"game": f"{g['away_team']} @ {g['home_team']}", "player": star,
                     "market": "player_points_alternate", "line": fmt_point(o.get("point")),
                     "side": o.get("name"), "price": fmt_price(o["price"])}
                    for o in market(book, "player_points_alternate")
                    if safe(o.get("description")).lower() == safe(star).lower()]
            if not hits:
                print(f"No FanDuel alternate points lines posted for {star}.")
            rows += sorted(hits, key=lambda r: (float(r["line"] or 0), r["side"] or ""))
    playing = {t for g in nba_games for t in (g["away_team"], g["home_team"])}
    for star, team in TODAY_STARS.items():
        if team not in playing:
            print(f"{star}: {team} have no game listed today.")
    return rows


def cmd_today_slate():
    """NBA and NHL today, NCAAB moneylines today + tomorrow (no Illinois schools), star points lines.
    Costs 3 (NBA) + 2 (NHL) + 1 (NCAAB) + 1 per NBA game with a TODAY_STARS player."""
    cols = ["game", "start_ct", "live", "team", "ml", "ml_fair", "ml_edge"]
    heads = ["game", "start CT", "live", "team", "ML", "fair", "edge"]
    spread = (["spread", "spread_price", "spread_fair", "spread_edge"], ["spread", "px", "fair", "edge"])
    total = (["total", "total_price", "total_fair", "total_edge"], ["total", "px", "fair", "edge"])
    all_rows, failed = [], False
    for sport, title, markets, days, extra in (
            ("nba", "NBA today: moneyline, spread, total", "h2h,spreads,totals", 1, [spread, total]),
            ("nhl", "NHL today: moneyline, puck line", "h2h,spreads", 1, [spread]),
            ("ncaab", "NCAAB today + tomorrow: moneyline (Illinois schools excluded)", "h2h", 2, [])):
        print(f"\n=== {title} ===")
        try:
            games, pulled = multibook_pull(sport, _day_start(), markets.split(","), days)
            if sport == "ncaab":
                kept = [g for g in games if not (_is_illinois(g["away_team"]) or _is_illinois(g["home_team"]))]
                print(f"{len(games) - len(kept)} game(s) with an Illinois school excluded.")
                games = kept
            rows, missing = _slate_rows(sport, games, pulled)
            if rows:
                shown = [r if i % 2 == 0 else dict(r, game="", start_ct="", live="") for i, r in enumerate(rows)]
                print_table(cols + [c for e in extra for c in e[0]], shown, heads + [h for e in extra for h in e[1]])
            else:
                print("No games with FanDuel odds.")
            if missing:
                print(f"FanDuel has NO odds for {len(missing)}: " + "; ".join(missing))
            all_rows += rows
            if sport == "nba":
                print("\n=== NBA alternate points lines ===")
                stars = _star_lines(games)
                if stars:
                    # one row per line, one column per player; FanDuel can post a line twice at two prices
                    grid = {}
                    for r in stars:
                        px = grid.setdefault((float(r["line"] or 0), r["side"]), {}).setdefault(r["player"], [])
                        if r["price"] not in px:
                            px.append(r["price"])
                    players = [p for p in TODAY_STARS if any(p in v for v in grid.values())]
                    print_table(["line"] + players,
                                [dict({p: " / ".join(v.get(p, [])) for p in players}, line=f"{side} {pt:g}")
                                 for (pt, side), v in sorted(grid.items(), key=lambda kv: kv[0][0])])
                    write_csv(os.path.join(OUT_DIR, f"today_points_{stamp()}.csv"),
                              ["game", "player", "market", "line", "side", "price"], stars)
        except OddsError as e:
            failed = True
            print(f"Error: {e}")
    if all_rows:
        print("\nfair = reference win probability (power devig); edge = fair x FanDuel decimal odds - 1. "
              "'!' = the two devig methods disagree on the sign. 'no ref' = no Pinnacle or 3 books on that line.")
        write_csv(os.path.join(OUT_DIR, f"today_{stamp()}.csv"), SLATE_COLS, all_rows)
    print()
    cmd_budget(None)
    if failed:
        raise OddsError("part of the slate failed; see above.")


def cmd_today(args):
    """No sport: the nightly slate (cmd_today_slate). With a sport, a game-day pull: one board call,
    favorite alt spreads for one kickoff slot, props for one game."""
    if not args.sport:
        if args.first or args.props or args.slot:
            raise OddsError("--slot, --first and --props need a sport, e.g. 'today nfl --slot 12:00'.")
        return cmd_today_slate()
    args.slot = args.slot or "12:00"
    sport = args.sport.lower()
    sk = sport_key(sport)
    games, _ = api_get(f"/v4/sports/{sk}/odds", dict(BASE_PARAMS, markets="h2h,spreads,totals"))
    today = now_ct().date()
    games = [g for g in games if to_chicago(parse_utc(g["commence_time"])).date() == today]
    if not games:
        print(f"No {sport.upper()} games listed today (Chicago time).")
        return
    first = [t.strip().lower() for t in (args.first or "").split(",") if t.strip()]

    def prio(g):
        names = (g["away_team"].lower(), g["home_team"].lower())
        hit = [i for i, t in enumerate(first) if t in names]
        return (hit[0] if hit else len(first), g["commence_time"])

    slot = sorted([g for g in games if _hhmm(g["commence_time"]) == args.slot], key=prio)
    print(f"\n=== {len(slot)} game(s) at {args.slot} CT: moneyline, main spread, favorite alt spreads ===")
    alt_rows = []
    for g in slot:
        L = _main_lines(g)
        title = f"{g['away_team']} @ {g['home_team']}  ({args.slot} CT)"
        print(f"\n{title}")
        if not L["has_fd"]:
            print("  FanDuel has no odds posted for this game.")
            continue
        print(f"  ML: {g['away_team']} {fmt_price(L['away_ml'])} | {g['home_team']} {fmt_price(L['home_ml'])}")
        if not L["fav"]:
            print("  No main spread posted.")
            continue
        print(f"  Spread: {L['fav']} {fmt_point(L['fav_point'], signed=True)} ({fmt_price(L['fav_price'])}) | "
              f"{L['dog']} {fmt_point(L['dog_point'], signed=True)} ({fmt_price(L['dog_price'])})")
        data, _ = api_get(f"/v4/sports/{sk}/events/{g['id']}/odds",
                          dict(BASE_PARAMS, markets="alternate_spreads"))
        main = float(L["fav_point"])
        ladder = sorted({float(o["point"]): o["price"] for o in market(fanduel(data), "alternate_spreads")
                         if o["name"] == L["fav"] and o.get("point") is not None
                         and main <= float(o["point"]) <= -0.5}.items(), reverse=True)
        if not ladder:
            print(f"  No {L['fav']} alt spreads between -0.5 and {fmt_point(main, signed=True)}.")
            continue
        print(f"  {L['fav']} alt spreads (-0.5 to main line):")
        for pt, px in ladder:
            mark = "  <- main" if pt == main else ""
            print(f"    {fmt_point(pt, signed=True):>6}  {fmt_price(px):>6}{mark}")
            alt_rows.append({"game": f"{g['away_team']} @ {g['home_team']}", "market": f"alt_spread ({L['fav']})",
                             "line": fmt_point(pt, signed=True), "home_or_over_price": fmt_price(px),
                             "away_or_under_price": ""})
    missing = [f"{g['away_team']} @ {g['home_team']}" for g in slot if not fanduel(g)]
    if alt_rows:
        write_csv(os.path.join(OUT_DIR, f"{sport}_today_alts_{stamp()}.csv"), ALT_COLS, alt_rows)

    if args.props:
        ev = find_event(sk, args.props, today_only=True)
        g = next((x for x in games if x["id"] == ev["id"]), ev)
        L = _main_lines(g)
        print(f"\n=== {ev['away_team']} @ {ev['home_team']} ({_hhmm(ev['commence_time'])} CT): lines + props ===")
        if L["has_fd"]:
            print(f"  ML: {ev['away_team']} {fmt_price(L['away_ml'])} | {ev['home_team']} {fmt_price(L['home_ml'])}")
            if L["fav"]:
                print(f"  Spread: {L['fav']} {fmt_point(L['fav_point'], signed=True)} ({fmt_price(L['fav_price'])}) | "
                      f"{L['dog']} {fmt_point(L['dog_point'], signed=True)} ({fmt_price(L['dog_price'])})")
            print(f"  Total: {fmt_point(L['total'])}  O {fmt_price(L['over'])} / U {fmt_price(L['under'])}")
        book = event_odds(sk, ev, TODAY_PROP_MARKETS)
        game = f"{ev['away_team']} @ {ev['home_team']}"
        grouped = {}
        for m in (book or {}).get("markets", []):
            for o in m.get("outcomes", []):
                player = o.get("description") or o.get("name")
                row = grouped.setdefault((m["key"], player, o.get("point")),
                                         {"game": game, "player": player, "market": m["key"],
                                          "line": fmt_point(o.get("point"))})
                side = (o.get("name") or "").lower()
                row["under_price" if side in ("under", "no") else "over_price"] = fmt_price(o["price"])
        for mk in TODAY_PROP_MARKETS:
            rows = sorted([r for r in grouped.values() if r["market"] == mk],
                          key=lambda r: (-float(r["line"] or 0), r["player"]) if mk != "player_anytime_td"
                          else (int(str(r.get("over_price", "0")).replace("+", "") or 0), r["player"]))
            if not rows:
                print(f"\n{mk}: not posted")
                continue
            print(f"\n{mk}")
            print_table(["player", "line", "over_price", "under_price"], rows,
                        ["player", "line", "over/yes", "under/no"])
        if grouped:
            write_csv(os.path.join(OUT_DIR, f"{sport}_today_props_{safe(ev['away_team'])}_"
                                            f"{safe(ev['home_team'])}_{stamp()}.csv"), PROP_COLS,
                      list(grouped.values()))
    if missing:
        print("\nFanDuel has NO odds for: " + "; ".join(missing))


# --------------------------------------------------------------------------- token (parlay boost math)
# PAPER ONLY: arithmetic on published prices. Nothing here places a bet.
TOKEN_MAX_HOLD = 0.06
TOKEN_LEG = (-250, -130)          # candidate leg prices, inclusive
TOKEN_RANGE = {4: (450, 700)}     # default combined base price by leg count, inclusive...
TOKEN_RANGE_DEFAULT = (250, 400)  # ...and for any other leg count
FEE = 0.50


def bet_fee(stake, legs=1):
    """$0.50 on straights under $50 and parlays under $10; otherwise free."""
    return FEE if stake < (50 if legs == 1 else 10) else 0.0


def _local_model(day):
    """cbb_check.py's win probabilities from Torvik files already in data/torvik (never downloads).
    Returns (prob(game) -> {FanDuel team: prob}, note); prob is None when there are no local files.
    The number is the one cbb_check.py prices with: the lower of its own model and Torvik's."""
    import cbb_check as cbb
    path = os.path.join(cbb.CACHE_DIR, f"{cbb.SEASON}_team_results.csv")
    sked = os.path.join(cbb.CACHE_DIR, f"{cbb.SEASON}_super_sked.csv")
    if not (os.path.exists(path) and os.path.exists(sked)):
        return None, "no local model files, so no model numbers"
    with open(path, encoding="utf-8") as f:
        ratings, _ = cbb.load_ratings(f.read())
    with open(sked, encoding="utf-8") as f:
        proj = cbb.load_projections(f.read())
    matcher = cbb.Matcher(ratings)
    age = (time.time() - min(os.path.getmtime(path), os.path.getmtime(sked))) / 3600

    def prob(g):
        e = cbb.evaluate_game({"away": g["away_team"], "home": g["home_team"], "away_price": 100,
                               "home_price": 100, "neutral": False}, ratings, proj, matcher, when=day)
        if e["skip"]:
            return {}
        ours, tv = e["p_home"], e["t_home"]     # for e["g"]["home"], which may be flipped
        tv = ours if tv is None else tv
        return {e["g"]["home"]: min(ours, tv), e["g"]["away"]: min(1 - ours, 1 - tv)}
    return prob, f"model files {age:.1f}h old"


def _token_combos(legs, n, boost, stake, lo, hi, top=5):
    """Best `top` n-leg combos (one leg per game) by fair-odds EV after the fee, combined decimal price
    lo to hi. A leg's p is its fair probability and nv its FanDuel no-vig probability."""
    fee = bet_fee(stake, n)
    legs = sorted(legs, key=lambda x: x["dec"])
    big = max((x["dec"] for x in legs), default=1)
    found, count = [], 0

    def walk(i, picked, dec, p):
        nonlocal count, found
        left = n - len(picked)
        if left == 0:
            if lo - 1e-9 <= dec <= hi + 1e-9:
                count += 1
                win = stake * (1 + (1 + boost / 100) * (dec - 1)) - stake
                nv = math.prod(x["nv"] for x in picked)
                found.append({"legs": picked, "dec": dec, "p": p, "nv": nv, "win": win,
                              "ev_fee": p * win - (1 - p) * stake - fee, "ev_nv": nv * win - (1 - nv) * stake - fee})
                if len(found) > 5000:
                    found = sorted(found, key=lambda c: -c["ev_fee"])[:top]
            return
        for j in range(i, len(legs) - left + 1):
            if dec * legs[j]["dec"] ** left > hi + 1e-9:
                break                             # legs are sorted, so every later one is too long as well
            if dec * legs[j]["dec"] * big ** (left - 1) < lo - 1e-9:
                continue
            if any(x["id"] == legs[j]["id"] for x in picked):
                continue
            walk(j + 1, picked + [legs[j]], dec * legs[j]["dec"], p * legs[j]["p"])

    walk(0, [], 1.0, 1.0)
    return sorted(found, key=lambda c: -c["ev_fee"])[:top], count


def cmd_token(args):
    """Paper math for a parlay profit-boost token: rank combos of short favorites by EV at multi-book fair odds."""
    name = args.sport.lower()
    if name not in FAIR_SPORTS:
        raise OddsError(f"token doesn't support '{args.sport}'. Use one of: {', '.join(FAIR_SPORTS)}")
    if args.boost < 0 or args.stake <= 0 or args.legs < 2:
        raise OddsError("--boost can't be negative, --stake must be above 0 and --legs at least 2.")
    lo, hi = TOKEN_RANGE.get(args.legs, TOKEN_RANGE_DEFAULT)
    lo, hi = lo if args.min is None else args.min, hi if args.max is None else args.max
    if min(abs(lo), abs(hi)) < 100 or _decimal(lo) > _decimal(hi):
        raise OddsError(f"Bad price range {fmt_price(lo)} to {fmt_price(hi)}: use American odds (100 or more), "
                        "--min no longer than --max.")
    span = f"{fmt_price(lo)} to {fmt_price(hi)}"
    day_start, fee = _day_start(args.date), bet_fee(args.stake, args.legs)
    games, pulled = multibook_pull(FAIR_SPORTS[name], day_start, ["h2h"])
    print(f"{name.upper()} parlay boost, {day_start:%a %m/%d}: {args.legs} legs, {args.boost:g}% boost, "
          f"${args.stake:g} stake. PAPER ONLY, no bets are placed.\n"
          f"Prices pulled {(datetime.now(timezone.utc) - pulled).total_seconds() / 60:.0f} min ago. "
          + (f"Fee ${fee:.2f}." if fee else "No fee (parlay of $10 or more)."))

    drop = {"already started": 0, "Illinois school": 0, "no two-way moneyline": 0,
            f"hold above {TOKEN_MAX_HOLD:.0%}": 0}
    legs, kept, unusable = [], 0, []
    for g in games:
        away, home = g["away_team"], g["home_team"]
        if parse_utc(g["commence_time"]) <= datetime.now(timezone.utc):
            drop["already started"] += 1
            continue
        if name.startswith("ncaa") and (_is_illinois(away) or _is_illinois(home)):
            drop["Illinois school"] += 1
            continue
        ml = {o["name"]: float(o["price"]) for o in market(fanduel(g), "h2h")}
        if set(ml) != {away, home}:
            drop["no two-way moneyline"] += 1
            continue
        implied = {t: 1 / _decimal(px) for t, px in ml.items()}
        book = sum(implied.values())
        if book - 1 > TOKEN_MAX_HOLD:
            drop[f"hold above {TOKEN_MAX_HOLD:.0%}"] += 1
            continue
        kept += 1
        fair = fair_lines(g, pulled)
        for t, px in ml.items():
            if TOKEN_LEG[0] <= px <= TOKEN_LEG[1]:
                r = fair[("h2h", t)]
                if r["flag"]:
                    unusable.append(f"{t} {fmt_price(px)} ({r['flag']})")
                    continue
                legs.append({"id": g["id"], "game": g, "team": t, "opp": home if t == away else away, "price": px,
                             "dec": _decimal(px), "p": r["fair"], "nv": r["novig"], "edge": r["edge"], "ref": r["ref"],
                             "hold": book - 1})
    print(f"Games: {len(games)} listed, {kept} usable. Dropped: "
          + (", ".join(f"{n} {why}" for why, n in drop.items() if n) or "none") + ".")

    if name == "ncaab":
        prob, note = _local_model(day_start.date())
        if prob:
            probs = {x["id"]: prob(x["game"]) for x in legs}
            for x in legs:
                x["model"] = probs[x["id"]].get(x["team"])
            unrated = [x["team"] for x in legs if x["model"] is None]
            note += "; shown next to each leg for information only"
            if unrated:
                note += "\n  no model number for: " + ", ".join(unrated)
        print(f"Model: {note}")

    if unusable:
        print("Legs not used: " + ", ".join(unusable))
    print(f"Candidate legs ({fmt_price(TOKEN_LEG[1])} to {fmt_price(TOKEN_LEG[0])}): {len(legs)}")
    best, count = _token_combos(legs, args.legs, args.boost, args.stake, _decimal(lo), _decimal(hi))
    if not best:
        short, long = (_decimal(px) ** args.legs for px in TOKEN_LEG)
        print(f"No {args.legs}-leg combo is priced {span}"
              + (f" ({args.legs} legs in this price range make {fmt_price(_american(short))} to "
                 f"{fmt_price(_american(long))})." if long < _decimal(lo) or short > _decimal(hi) else "."))
    else:
        print(f"{count} combo(s) priced {span}; top {len(best)} by fair-odds EV after fees:")
    for i, c in enumerate(best, 1):
        boosted = 1 + (1 + args.boost / 100) * (c["dec"] - 1)
        print(f"\n#{i}  base {fmt_price(_american(c['dec']))} -> boosted {fmt_price(_american(boosted))} "
              f"(wins ${c['win']:.2f})  |  hit {c['p']:.1%} fair, {c['nv']:.1%} no-vig  |  "
              f"EV ${c['ev_fee']:+.2f} fair, ${c['ev_nv']:+.2f} no-vig")
        for x in sorted(c["legs"], key=lambda x: x["game"]["commence_time"]):
            print(f"    {ct_str(x['game']['commence_time'])}  {x['team']} {fmt_price(x['price'])} vs {x['opp']}"
                  f"  (fair {x['p']:.1%} from {x['ref']}, no-vig {x['nv']:.1%}, edge {x['edge']:+.1%}"
                  + (f", model {x['model']:.1%}" if x.get("model") is not None else "") + ")")
    if best:
        print("\nEVs are after fees. 'fair' trusts the reference books, 'no-vig' trusts FanDuel's own odds; "
              "both assume the legs are independent.")
    print()
    cmd_budget(None)


# --------------------------------------------------------------------------- earlywin (NBA Early Win token math)
# PAPER ONLY. An Early Win token pays the moneyline if the team wins, or if it led by 10+ at any point.
# Rates from tools/research/early_win_replay.py, its 667-game closing sample (2023-24 to 2025-26 regular
# seasons, home favorites -250 to -150, lead trigger 10). "Rescue" = lost the game but led by 10+.
# Buckets are the road underdog's closing price; the favorite's rates are for the same games.
# (low, high, games, underdog won, underdog rescued, favorite rescued)
EARLYWIN_BUCKETS = [
    (100, 149, 230, 0.3870, 0.2217, 0.1304),
    (150, 174, 209, 0.3732, 0.1818, 0.1100),
    (175, 199, 153, 0.3791, 0.1373, 0.1242),
    (200, None, 75, 0.3467, 0.1867, 0.1467),
]
EARLYWIN_HOME = (-250, -150)      # FanDuel home moneyline, inclusive
EARLYWIN_LOG = os.path.join(HERE, "data", "earlywin_log.csv")
EARLYWIN_COLS = ["run_at_ct", "date", "start_ct", "game", "underdog", "underdog_ml", "underdog_fair",
                 "underdog_rescue", "underdog_est_hit", "underdog_ev", "favorite", "favorite_ml", "favorite_fair",
                 "favorite_rescue", "favorite_est_hit", "favorite_ev", "stake", "reference", "flag", "top_pick"]


def earlywin_side(price, fair, rescue, stake):
    """(estimated token hit rate, EV after the fee) for one straight Early Win ticket."""
    hit = min(1.0, fair + rescue)
    return hit, hit * stake * (_decimal(price) - 1) - (1 - hit) * stake - bet_fee(stake)


def cmd_earlywin(args):
    """Rank NBA road underdogs for an Early Win token, with the home favorite alongside."""
    if args.stake <= 0:
        raise OddsError("--stake must be above 0.")
    day = _day_start(args.date)
    games, pulled = multibook_pull("nba", day, ["h2h"])
    fee = bet_fee(args.stake)
    print(f"NBA Early Win token, {day:%a %m/%d}: ${args.stake:g} stake, "
          + (f"${fee:.2f} fee" if fee else "no fee") + ". PAPER ONLY, no bets are placed.\n"
          f"Prices pulled {(datetime.now(timezone.utc) - pulled).total_seconds() / 60:.0f} min ago.")
    rows, noref, started = [], [], 0
    for g in games:
        away, home = g["away_team"], g["home_team"]
        if parse_utc(g["commence_time"]) <= datetime.now(timezone.utc):
            started += 1
            continue
        fair = fair_lines(g, pulled)
        dog, fav = fair.get(("h2h", away)), fair.get(("h2h", home))
        if not dog or not EARLYWIN_HOME[0] <= fav["price"] <= EARLYWIN_HOME[1] or dog["price"] < 100:
            continue
        if dog["fair"] is None:
            noref.append(f"{away} @ {home}")
            continue
        b = next(b for b in EARLYWIN_BUCKETS if dog["price"] >= b[0] and (b[1] is None or dog["price"] < b[1] + 1))
        dhit, dev = earlywin_side(dog["price"], dog["fair"], b[4], args.stake)
        fhit, fev = earlywin_side(fav["price"], fav["fair"], b[5], args.stake)
        start = to_chicago(parse_utc(g["commence_time"]))
        rows.append({"run_at_ct": now_ct().strftime("%Y-%m-%d %H:%M"), "date": start.strftime("%Y-%m-%d"),
                     "start_ct": start.strftime("%H:%M"), "game": f"{away} @ {home}",
                     "underdog": away, "underdog_ml": fmt_price(dog["price"]), "underdog_fair": f"{dog['fair']:.4f}",
                     "underdog_rescue": f"{b[4]:.4f}", "underdog_est_hit": f"{dhit:.4f}", "underdog_ev": f"{dev:.2f}",
                     "favorite": home, "favorite_ml": fmt_price(fav["price"]), "favorite_fair": f"{fav['fair']:.4f}",
                     "favorite_rescue": f"{b[5]:.4f}", "favorite_est_hit": f"{fhit:.4f}", "favorite_ev": f"{fev:.2f}",
                     "stake": f"{args.stake:g}", "reference": dog["ref"], "flag": dog["flag"], "top_pick": "",
                     "_ev": dev, "_n": b[2]})
    rows.sort(key=lambda r: -r["_ev"])
    print(f"Games: {len(games)} listed, {started} already started, {len(rows)} eligible "
          f"(home favorite {fmt_price(EARLYWIN_HOME[1])} to {fmt_price(EARLYWIN_HOME[0])}).")
    if noref:
        print("No reference price, not ranked: " + "; ".join(noref))
    if not rows:
        print("Nothing to rank, nothing logged.")
        return
    rows[0]["top_pick"] = "yes"
    table = []
    for i, r in enumerate(rows, 1):
        for role, tag in (("underdog", "road dog"), ("favorite", "home fav")):
            dogrow = role == "underdog"
            table.append({"rank": f"{i}{' TOP' if i == 1 else ''}" if dogrow else "", "ct": r["start_ct"] if dogrow else "",
                          "side": tag, "team": r[role], "ml": r[role + "_ml"], "fair": _pct(float(r[role + "_fair"])),
                          "rescue": _pct(float(r[role + "_rescue"])), "hit": _pct(float(r[role + "_est_hit"])),
                          "ev": f"${float(r[role + '_ev']):+.2f}", "ref": r["reference"] if dogrow else "",
                          "n": str(r["_n"]) if dogrow else "", "flag": r["flag"] if dogrow else ""})
    print()
    print_table(["rank", "ct", "side", "team", "ml", "fair", "rescue", "hit", "ev", "ref", "n", "flag"], table,
                ["rank", "CT", "side", "team", "FD ML", "fair", "+ rescue", "= est hit", "EV", "fair from", "sample", "flag"])
    print("\nRescue = past share of such teams that lost after leading by 10+; sample = games in that price bucket. "
          "Ranked by underdog EV after the fee.")
    os.makedirs(os.path.dirname(EARLYWIN_LOG), exist_ok=True)
    new = not os.path.exists(EARLYWIN_LOG)
    with open(EARLYWIN_LOG, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=EARLYWIN_COLS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)
    print(f"Logged {len(rows)} game(s) -> {os.path.relpath(EARLYWIN_LOG)}")


def cmd_budget(args):
    _, headers = api_get("/v4/sports", {}, use_cache=False)
    print(f"Requests used: {headers.get('x-requests-used', '?')}  |  "
          f"remaining: {headers.get('x-requests-remaining', '?')}  (free tier = 500/month)")


# --------------------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(description="Read-only FanDuel odds -> CSV (The Odds API v4).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("board", help="moneyline / spread / total for every game")
    b.add_argument("sport", help=", ".join(SPORTS))
    b.add_argument("--today", action="store_true", help="only games starting today (Chicago)")
    b.add_argument("--upcoming", action="store_true", help="skip games already in progress")
    b.set_defaults(func=cmd_board)

    p = sub.add_parser("props", help="player props for one game")
    p.add_argument("sport")
    p.add_argument("query", help="team name (whole names win: 'Kentucky' = Kentucky Wildcats)")
    p.add_argument("--player", help="optional: keep only players matching this substring")
    p.add_argument("--today", action="store_true", help="only consider games starting today (Chicago)")
    p.set_defaults(func=cmd_props)

    a = sub.add_parser("alts", help="alternate spreads/totals for one game")
    a.add_argument("sport")
    a.add_argument("query", help="team name substring")
    a.add_argument("--today", action="store_true", help="only consider games starting today (Chicago)")
    a.set_defaults(func=cmd_alts)

    t = sub.add_parser("today", help="no sport: tonight's NBA/NHL/NCAAB slate; with a sport: slot alt spreads + one game's props")
    t.add_argument("sport", nargs="?", help="omit for the nightly slate")
    t.add_argument("--slot", help="kickoff time (CT, HH:MM) whose games get alt spreads (default 12:00)")
    t.add_argument("--first", help="comma-separated full team names to print first")
    t.add_argument("--props", help="full team name of the game to pull props for (today only)")
    t.set_defaults(func=cmd_today)

    f = sub.add_parser("fair", help="FanDuel ML/spread/total vs multi-book fair odds (3 requests)")
    f.add_argument("sport", help=", ".join(FAIR_SPORTS) + ", boxing")
    f.add_argument("--date", choices=["today", "tomorrow"], default="today", help="Chicago date (default today)")
    f.set_defaults(func=cmd_fair)

    k = sub.add_parser("token", help="paper math: best parlays for a profit-boost token (places no bets)")
    k.add_argument("sport", help=", ".join(FAIR_SPORTS))
    k.add_argument("--boost", type=float, required=True, help="profit boost in percent, e.g. 30")
    k.add_argument("--stake", type=float, required=True, help="stake in dollars")
    k.add_argument("--legs", type=int, default=3, help="legs per parlay (default 3)")
    k.add_argument("--min", type=int, help="shortest base price, American (default +250; +450 with 4 legs)")
    k.add_argument("--max", type=int, help="longest base price, American (default +400; +700 with 4 legs)")
    k.add_argument("--date", choices=["today", "tomorrow"], default="today", help="Chicago date (default today)")
    k.set_defaults(func=cmd_token)

    e = sub.add_parser("earlywin", help="paper math: NBA road underdogs for an Early Win token (places no bets)")
    e.add_argument("--date", choices=["today", "tomorrow"], default="today", help="Chicago date (default today)")
    e.add_argument("--stake", type=float, default=5, help="stake in dollars (default 5)")
    e.set_defaults(func=cmd_earlywin)

    g = sub.add_parser("budget", help="show requests used/remaining (free call)")
    g.set_defaults(func=cmd_budget)

    args = ap.parse_args(argv)
    os.makedirs(OUT_DIR, exist_ok=True)
    try:
        args.func(args)
    except OddsError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
