#!/usr/bin/env python3
"""
cbb_check.py  --  college basketball moneyline check built on Bart Torvik's published data.

Data (bulk files Torvik publishes for download; one fetch per file per day, cached locally):
  ({SEASON} = the year the season ends, e.g. 2027 for 2026-27; see _season_label below)
  https://barttorvik.com/{SEASON}_team_results.csv   team ratings (AdjOE, AdjDE, AdjTempo, Barthag)
  https://barttorvik.com/{SEASON}_super_sked.csv     full schedule: Torvik's pre-game win prob + neutral flag

Three numbers per game:
  ours    : efficiency-margin model from the ratings (tempo-adjusted, 3.5 pt home court, N(0, 10.5))
  torvik  : Torvik's pre-game win prob from super_sked if the game is listed, otherwise a Barthag log5 estimate
  (feed)  : the sports-feed probability is added by Claude in chat, not by this script

Site: when the game is in super_sked, its neutral flag overrides the N column in games.txt, and if
FanDuel lists a true road team as home the sides are flipped. The N column is only a fallback.

Usage:
  python3 cbb_check.py --inspect                    # show what the rating file looks like / what matched
  python3 cbb_check.py games.txt                    # evaluate a slate
  python3 cbb_check.py games.txt --refresh          # force re-download of Torvik files
  python3 cbb_check.py "Oklahoma Sooners @ Purdue Boilermakers" +200 -250

games.txt, one game per line (FanDuel team names are fine, mascots get stripped):
  Away Team @ Home Team, awayPrice, homePrice[, N]       N = neutral site
  Oklahoma Sooners @ Purdue Boilermakers, +200, -250
  Arkansas Razorbacks @ Michigan State Spartans, +120, -142, N

Rules baked in (from the tracker):
  - Illinois schools are excluded outright.
  - Parlay-eligible leg: price -170 or heavier, model prob >= implied + 3 pts,
    ours and torvik within 10 pts of each other, both teams rated.
  - Early season: ratings are part preseason prior through roughly mid-December. Printed every run.
"""

import argparse
import csv
import io
import json
import math
import os
import re
import sys
import time
import unicodedata
from datetime import date

def _season_label(d=None):
    """Torvik labels a season by the year it ends: Nov 2026 games are season 2027."""
    d = d or date.today()
    return d.year + 1 if d.month >= 10 else d.year


SEASON = _season_label()
BASE = "https://barttorvik.com"
CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "torvik")
CACHE_HOURS = 20
_LAST_FETCH = 0.0

HOME_COURT = 3.5      # points, full HCA (Torvik/KenPom-style values run 3.0 to 3.75)
MARGIN_SD = 10.5      # points, std dev of CBB margin around the projection
EDGE_MIN = 0.03       # model prob must beat implied prob by this much
AGREE_MAX = 0.10      # ours vs torvik disagreement that kills a leg
PARLAY_MAX_PRICE = -170

ILLINOIS = {
    # exact Torvik spellings (matched after normalization, so "Illinois St." == "Illinois State")
    "illinois", "northwestern", "depaul", "loyola chicago", "illinois st.", "bradley",
    "southern illinois", "siu edwardsville", "siue", "northern illinois", "illinois chicago",
    "uic", "chicago st.", "eastern illinois", "western illinois", "illinois-chicago",
}
# Northwestern St. (Louisiana) is NOT on this list and must not be caught by it.

# FanDuel / feed spellings -> Torvik spellings (normalized form). Extend as mismatches show up.
ALIASES = {
    "uconn": "connecticut",
    "connecticut huskies": "connecticut",
    "nc state": "n.c. state", "north carolina state": "n.c. state",
    "ole miss": "mississippi",
    "pitt": "pittsburgh",
    "miami fl": "miami fl", "miami (fl)": "miami fl", "miami florida": "miami fl",
    "miami hurricanes": "miami fl",
    "uic": "illinois chicago", "uic flames": "illinois chicago",
    "loyola chi": "loyola chicago", "loyola (chi)": "loyola chicago",
    # exact-or-alias matching (Dec 2026): FanDuel and ESPN spellings that need an explicit entry
    "south carolina upstate": "usc upstate", "sc upstate": "usc upstate", "usc upstate": "usc upstate",
    "florida intl": "fiu", "florida international": "fiu",
    "n colorado": "northern colorado", "northern colorado": "northern colorado",
    "texas a&m-cc": "texas a&m corpus chris", "texas a&m-corpus christi": "texas a&m corpus chris",
    "texas a&m corpus christi": "texas a&m corpus chris",
    "fort wayne": "purdue fort wayne", "purdue fw": "purdue fort wayne", "purdue fort wayne": "purdue fort wayne",
    "gw": "george washington", "g washington": "george washington", "george washington": "george washington",
    "ul monroe": "louisiana monroe", "louisiana monroe": "louisiana monroe",
    "iupui": "iu indy", "iu indianapolis": "iu indy", "iu indy": "iu indy",
    "se louisiana": "southeastern louisiana", "southeastern louisiana": "southeastern louisiana",
    "boston univ.": "boston university", "boston u": "boston university", "boston university": "boston university",
    "pennsylvania": "penn", "penn": "penn",
    "mcneese": "mcneese st.", "mcneese state": "mcneese st.",
    "tennessee state": "tennessee st.", "tennessee st": "tennessee st.",
    "grambling": "grambling st.", "grambling state": "grambling st.",
    "sam houston": "sam houston st.", "sam houston state": "sam houston st.",
    "mt. st. mary's": "mount st. mary's", "queens university": "queens", "st. thomas (mn)": "st. thomas",
    "kansas city": "umkc", "california baptist": "cal baptist", "lsu new orleans": "new orleans",
    "long island university": "liu", "long island": "liu", "nicholls": "nicholls st.", "seattle u": "seattle",
    "ualbany": "albany", "ut martin": "tennessee martin",
    "central connecticut st": "central connecticut", "central connecticut state": "central connecticut",
    "arkansas little rock": "little rock",
    "miami oh": "miami oh", "miami (oh)": "miami oh", "miami ohio": "miami oh",
    "saint marys": "saint mary's", "st marys": "saint mary's",
    "st johns": "st. john's", "saint johns": "st. john's",
    "st josephs": "saint joseph's", "saint josephs": "saint joseph's",
    "st bonaventure": "st. bonaventure",
    "lsu": "lsu", "smu": "smu", "tcu": "tcu", "ucf": "ucf", "vcu": "vcu", "byu": "byu",
    "unlv": "unlv", "utep": "utep", "usc": "usc", "ucla": "ucla", "utsa": "utsa",
    "fgcu": "florida gulf coast", "fiu": "fiu", "lmu": "loyola marymount",
    "uc davis": "uc davis", "uc irvine": "uc irvine", "uc riverside": "uc riverside",
    "cal state bakersfield": "cal st. bakersfield", "cal state northridge": "cal st. northridge",
    "csu bakersfield": "cal st. bakersfield", "csu northridge": "cal st. northridge",
    "csu fullerton": "cal st. fullerton", "omaha": "nebraska omaha", "nebraska omaha": "nebraska omaha",
    "east texas a&m": "east texas a&m", "queens": "queens", "ut arlington": "ut arlington",
    "cal state fullerton": "cal st. fullerton", "long beach state": "long beach st.",
    "grand canyon": "grand canyon", "hawaii": "hawaii", "hawai'i": "hawaii",
    "texas a&m": "texas a&m", "texas am": "texas a&m",
    "umass": "massachusetts", "umbc": "umbc", "unc": "north carolina",
    "unc wilmington": "unc wilmington", "unc asheville": "unc asheville",
    "unc greensboro": "unc greensboro", "charleston": "college of charleston",
    "appalachian state": "appalachian st.", "app state": "appalachian st.",
    "mississippi state": "mississippi st.", "michigan state": "michigan st.",
    "ohio state": "ohio st.", "penn state": "penn st.", "iowa state": "iowa st.",
    "kansas state": "kansas st.", "oklahoma state": "oklahoma st.", "arizona state": "arizona st.",
    "florida state": "florida st.", "colorado state": "colorado st.", "utah state": "utah st.",
    "san diego state": "san diego st.", "boise state": "boise st.", "fresno state": "fresno st.",
    "nc state wolfpack": "n.c. state",
}

# Team nicknames, from ESPN's team list (its mascot field) plus FanDuel's variants. A name may be
# tried without ONE of these as a trailing phrase; nothing else is ever dropped (see Matcher).
MASCOTS = [
    "49ers", "Aggies", "Anteaters", "Antelopes", "Argonauts", "Aztecs", "Badgers", "Beach", "Beacons",
    "Bearcats", "Bearkats", "Bears", "Beavers", "Bengals", "Big Green", "Big Red", "Billikens", "Bison",
    "Bisons", "Black Bears", "Black Knights", "Blazers", "Blue Demons", "Blue Devils", "Blue Hens",
    "Blue Hose", "Blue Raiders", "Bluejays", "Bobcats", "Boilermakers", "Bonnies", "Braves", "Broncos",
    "Broncs", "Bruins", "Buccaneers", "Buckeyes", "Buffaloes", "Bulldogs", "Bulls", "Cardinal",
    "Cardinals", "Catamounts", "Cavaliers", "Chanticleers", "Chargers", "Chippewas", "Colonels",
    "Colonials", "Commodores", "Cornhuskers", "Cougars", "Cowboys", "Coyotes", "Crimson", "Crimson Tide",
    "Crusaders", "Cyclones", "Delta Devils", "Demon Deacons", "Demons", "Dolphins", "Dons", "Dragons",
    "Ducks", "Dukes", "Eagles", "Explorers", "Falcons", "Fighting Camels", "Fighting Hawks",
    "Fighting Illini", "Fighting Irish", "Flames", "Flyers", "Friars", "Gaels", "Gamecocks", "Gators",
    "Gauchos", "Golden Bears", "Golden Eagles", "Golden Flashes", "Golden Gophers", "Golden Griffins",
    "Golden Grizzlies", "Golden Hurricane", "Golden Lions", "Golden Panthers", "Governors", "Great Danes",
    "Green Wave", "Greyhounds", "Grizzlies", "Hatters", "Hawkeyes", "Hawks", "Highlanders", "Hilltoppers",
    "Hokies", "Hoosiers", "Horned Frogs", "Hornets", "Hoyas", "Hurricanes", "Huskies", "Islanders",
    "Jackrabbits", "Jaguars", "Jaspers", "Jayhawks", "Kangaroos", "Keydets", "Knights", "Lakers",
    "Lancers", "Leathernecks", "Leopards", "Lions", "Lobos", "Longhorns", "Lopes", "Lumberjacks",
    "Mastodons", "Matadors", "Mavericks", "Mean Green", "Midshipmen", "Miners", "Minutemen", "Mocs",
    "Monarchs", "Mountain Hawks", "Mountaineers", "Musketeers", "Mustangs", "Nittany Lions", "Norse",
    "Orange", "Ospreys", "Owls", "Paladins", "Panthers", "Patriots", "Peacocks", "Penguins", "Phoenix",
    "Pilots", "Pioneers", "Pirates", "Pride", "Privateers", "Purple Aces", "Purple Eagles", "Quakers",
    "Racers", "Ragin' Cajuns", "Raiders", "Rainbow Warriors", "Ramblers", "Rams", "Rattlers",
    "Razorbacks", "Rebels", "Red Foxes", "Red Raiders", "Red Storm", "Red Wolves", "RedHawks", "Redbirds",
    "Redhawks", "Retrievers", "Revolutionaries", "River Hawks", "Roadrunners", "Rockets", "Roos",
    "Royals", "Runnin' Bulldogs", "Saints", "Salukis", "Scarlet Knights", "Screaming Eagles", "Seahawks",
    "Seawolves", "Seminoles", "Sharks", "Shockers", "Skyhawks", "Sooners", "Spartans", "Spiders", "Stags",
    "Sun Devils", "Sycamores", "Tar Heels", "Terrapins", "Terriers", "Texans", "Thunderbirds",
    "Thundering Herd", "Tigers", "Titans", "Tommies", "Toreros", "Trailblazers", "Tribe", "Tritons",
    "Trojans", "Utes", "Vandals", "Vaqueros", "Vikings", "Volunteers", "Warhawks", "Warriors", "Waves",
    "Wildcats", "Wolf Pack", "Wolfpack", "Wolverines", "Wolves", "Yellow Jackets", "Zips",
]


# ----------------------------------------------------------------------------- helpers
def norm(s):
    s = s.lower().strip()
    s = s.replace("&amp;", "&")
    s = re.sub(r"[’`]", "'", s)
    s = re.sub(r"\s+", " ", s)
    return s


def key(s):
    """Normalized key: accents folded, hyphens as spaces, punctuation dropped, 'St.'/'St' -> 'state',
    'Saint' -> 'st'. Both FanDuel/ESPN names and Torvik names go through this."""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = norm(s)
    s = re.sub(r"[-\u2010-\u2015]", " ", s)
    s = s.replace("st.", "state").replace(" st ", " state ")
    s = re.sub(r"[^a-z0-9 ]", "", s)
    s = re.sub(r"\bsaint\b", "st", s)
    return re.sub(r"\s+", " ", s).strip()


ILLINOIS_KEYS = {key(t) for t in ILLINOIS}


def phi(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def american_to_implied(price):
    p = int(price)
    return 100.0 / (p + 100.0) if p > 0 else (-p) / (-p + 100.0)


def american_profit(price, stake=10.0):
    p = int(price)
    return stake * p / 100.0 if p > 0 else stake * 100.0 / (-p)


def fmt_price(price):
    p = int(price)
    return f"+{p}" if p > 0 else str(p)


USER_AGENT = "cbb_check/1.0 (personal use, one pull per day)"
CRAWL_DELAY = 10.0    # seconds between barttorvik.com downloads (robots.txt Crawl-Delay)


class RobotsDisallowed(Exception):
    """barttorvik.com's robots.txt does not allow this script's user agent to fetch the URL."""


def _download(url):
    """One polite GET: waits out the crawl delay since the previous download, then fetches."""
    global _LAST_FETCH
    wait = CRAWL_DELAY - (time.time() - _LAST_FETCH)
    if wait > 0:
        time.sleep(wait)
    _LAST_FETCH = time.time()
    try:
        import requests  # type: ignore
        r = requests.get(url, timeout=30, headers={"User-Agent": USER_AGENT})
        r.raise_for_status()
        return r.text
    except ImportError:
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read().decode("utf-8", errors="replace")


def _cached(path, max_age_hours):
    if os.path.exists(path):
        age_h = (time.time() - os.path.getmtime(path)) / 3600.0
        if age_h < max_age_hours:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                return f.read(), age_h
    return None, None


def _robots_allows(url, max_age_hours):
    """Check barttorvik.com/robots.txt (cached like the data files) for this script's user agent."""
    import urllib.robotparser
    path = os.path.join(CACHE_DIR, "robots.txt")
    text, _ = _cached(path, max_age_hours)
    if text is None:
        text = _download(f"{BASE}/robots.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(text.splitlines())
    return rp.can_fetch(USER_AGENT, url)


def fetch(url, cache_name, refresh=False, max_age_hours=None):
    """Cached download from barttorvik.com. A cached copy younger than max_age_hours (default
    CACHE_HOURS) is reused; otherwise robots.txt is checked and the file is downloaded once,
    at least CRAWL_DELAY seconds after the previous download."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    max_age = CACHE_HOURS if max_age_hours is None else max_age_hours
    path = os.path.join(CACHE_DIR, cache_name)
    if not refresh:
        text, age_h = _cached(path, max_age)
        if text is not None:
            return text, f"cache ({age_h:.1f}h old)"
    if not _robots_allows(url, max_age):
        raise RobotsDisallowed(f"robots.txt disallows {url} for user agent {USER_AGENT!r}")
    text = _download(url)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return text, "downloaded"


# ----------------------------------------------------------------------------- ratings loader
def _is_num(x):
    try:
        float(x)
        return True
    except (TypeError, ValueError):
        return False


def load_ratings(text):
    """
    Returns (ratings dict keyed by Torvik team name -> {oe, de, tempo, barthag, conf}, info string).
    Column detection: header names first, value ranges second.
    """
    rows = list(csv.reader(io.StringIO(text)))
    rows = [r for r in rows if r and any(c.strip() for c in r)]
    if not rows:
        raise ValueError("ratings file is empty")

    header = rows[0]
    has_header = sum(1 for c in header if not _is_num(c)) >= len(header) * 0.6 and \
        any(re.search(r"adj|barthag|team|tempo", c, re.I) for c in header)
    data = rows[1:] if has_header else rows

    idx = {}
    if has_header:
        hn = [key(c) for c in header]
        def find(*pats):
            for i, h in enumerate(hn):
                for p in pats:
                    if re.fullmatch(p, h):
                        return i
            return None
        idx["team"] = find(r"team", r"teamname", r"school")
        idx["conf"] = find(r"conf", r"conference")
        idx["oe"] = find(r"adjoe", r"adj o", r"adjo", r"adj oe", r"adj_o", r"adjusted offense")
        idx["de"] = find(r"adjde", r"adj d", r"adjd", r"adj de", r"adj_d", r"adjusted defense")
        idx["tempo"] = find(r"adjt", r"adj t", r"adjtempo", r"adj tempo", r"adj_t", r"tempo")
        idx["barthag"] = find(r"barthag")

    # value-range fallback for anything missing
    sample = data[: min(60, len(data))]
    ncol = max(len(r) for r in sample)

    def col_vals(i):
        out = []
        for r in sample:
            if i < len(r) and _is_num(r[i]):
                out.append(float(r[i]))
        return out

    def col_in(lo, hi, exclude=()):
        for i in range(ncol):
            if i in exclude:
                continue
            v = col_vals(i)
            if len(v) >= len(sample) * 0.9 and all(lo <= x <= hi for x in v) and (max(v) - min(v)) > 2:
                return i
        return None

    if idx.get("team") is None:
        for i in range(ncol):
            v = [r[i] for r in sample if i < len(r)]
            if v and all(re.search(r"[A-Za-z]", x) for x in v) and len(set(v)) == len(v):
                idx["team"] = i
                break
    used = {idx.get("team")}
    if idx.get("oe") is None:
        idx["oe"] = col_in(85, 135, exclude=used)
    used.add(idx.get("oe"))
    if idx.get("de") is None:
        idx["de"] = col_in(85, 135, exclude=used)
    used.add(idx.get("de"))
    if idx.get("tempo") is None:
        idx["tempo"] = col_in(55, 82, exclude=used)
    used.add(idx.get("tempo"))
    if idx.get("barthag") is None:
        for i in range(ncol):
            if i in used:
                continue
            v = col_vals(i)
            if len(v) >= len(sample) * 0.9 and all(0.0 <= x <= 1.0 for x in v) and (max(v) - min(v)) > 0.3:
                idx["barthag"] = i
                break
    if idx.get("conf") is None and has_header is False:
        for i in range(ncol):
            if i in used:
                continue
            v = [r[i] for r in sample if i < len(r)]
            if v and all(re.fullmatch(r"[A-Za-z0-9 .\-]{2,8}", x) for x in v) and len(set(v)) < len(v) * 0.6:
                idx["conf"] = i
                break

    missing = [k for k in ("team", "oe", "de", "tempo") if idx.get(k) is None]
    if missing:
        raise ValueError(f"could not identify columns {missing}; run --inspect and set them by hand "
                         f"(detected: {idx}, header={'yes' if has_header else 'no'})")

    ratings = {}
    for r in data:
        try:
            team = r[idx["team"]].strip()
            oe, de, tempo = float(r[idx["oe"]]), float(r[idx["de"]]), float(r[idx["tempo"]])
        except (IndexError, ValueError):
            continue
        if not team:
            continue
        barthag = None
        if idx.get("barthag") is not None and idx["barthag"] < len(r) and _is_num(r[idx["barthag"]]):
            barthag = float(r[idx["barthag"]])
        conf = r[idx["conf"]].strip() if idx.get("conf") is not None and idx["conf"] < len(r) else ""
        ratings[team] = {"oe": oe, "de": de, "tempo": tempo, "barthag": barthag, "conf": conf}

    # sanity: offense should correlate with Barthag; defense inversely. If reversed, swap.
    if len(ratings) > 50 and any(v["barthag"] is not None for v in ratings.values()):
        pairs = [(v["oe"], v["de"], v["barthag"]) for v in ratings.values() if v["barthag"] is not None]
        top = sorted(pairs, key=lambda t: -t[2])[:25]
        bot = sorted(pairs, key=lambda t: t[2])[:25]
        oe_gap = sum(t[0] for t in top) / 25 - sum(t[0] for t in bot) / 25
        de_gap = sum(t[1] for t in top) / 25 - sum(t[1] for t in bot) / 25
        if oe_gap < 0 and de_gap > 0:
            for v in ratings.values():
                v["oe"], v["de"] = v["de"], v["oe"]
            idx["oe"], idx["de"] = idx["de"], idx["oe"]

    info = (f"{len(ratings)} teams; header={'yes' if has_header else 'no'}; columns used: "
            f"team={idx['team']} oe={idx['oe']} de={idx['de']} tempo={idx['tempo']} "
            f"barthag={idx.get('barthag')} conf={idx.get('conf')}")
    return ratings, info


# ----------------------------------------------------------------------------- team matching
class Matcher:
    """
    FanDuel / ESPN name -> Torvik team, by exact normalized match or an explicit ALIASES entry only.
    Each name is tried as given and with one trailing nickname from MASCOTS removed
    ("Duke Blue Devils" -> "duke"). There is no prefix, substring or fuzzy matching: a name that
    resolves no other way is reported unmatched, never guessed.
    """
    def __init__(self, ratings, extra_aliases=None, extra_mascots=None):
        self.ratings = ratings
        self.keys = {key(t): t for t in ratings}
        self.aliases = {key(k): key(v) for k, v in {**ALIASES, **(extra_aliases or {})}.items()}
        self.mascots = {key(m) for m in [*MASCOTS, *(extra_mascots or [])]}

    def candidates(self, name):
        k = key(name)
        out = [(k, "exact")]
        words = k.split()
        for n in (3, 2, 1):
            if len(words) > n and " ".join(words[-n:]) in self.mascots:
                out.append((" ".join(words[:-n]), "exact-mascot"))
        return out

    def match(self, name):
        """Returns (torvik_name, how) or (None, reason)."""
        for cand, how in self.candidates(name):
            if cand in self.aliases and self.aliases[cand] in self.keys:
                return self.keys[self.aliases[cand]], "alias"
            if cand in self.keys:
                return self.keys[cand], how
        return None, "no match (non-D1, or add to ALIASES)"


# ----------------------------------------------------------------------------- the model
def our_prob(home, away, ratings, neutral=False, hca=None, sd=None):
    """Home win probability from efficiency margin. hca/sd default to HOME_COURT/MARGIN_SD."""
    hca = HOME_COURT if hca is None else hca
    sd = MARGIN_SD if sd is None else sd
    avg_oe = sum(v["oe"] for v in ratings.values()) / len(ratings)
    avg_t = sum(v["tempo"] for v in ratings.values()) / len(ratings)
    h, a = ratings[home], ratings[away]
    poss = h["tempo"] * a["tempo"] / avg_t
    home_pts = (h["oe"] * a["de"] / avg_oe) * poss / 100.0
    away_pts = (a["oe"] * h["de"] / avg_oe) * poss / 100.0
    margin = home_pts - away_pts + (0.0 if neutral else hca)
    return phi(margin / sd), margin, home_pts, away_pts


def log5(pa, pb):
    if pa is None or pb is None:
        return None
    return (pa - pa * pb) / (pa + pb - 2 * pa * pb) if (pa + pb - 2 * pa * pb) else 0.5


def torvik_barthag_prob(home, away, ratings, neutral=False, hca=None, sd=None):
    """Torvik-style estimate: Barthag log5, then home court applied in margin space."""
    hca = HOME_COURT if hca is None else hca
    sd = MARGIN_SD if sd is None else sd
    hb, ab = ratings[home]["barthag"], ratings[away]["barthag"]
    p = log5(hb, ab)
    if p is None:
        return None
    if neutral:
        return p
    # convert to margin, add HCA, convert back
    p = min(max(p, 1e-4), 1 - 1e-4)
    z = math.sqrt(2) * _erfinv(2 * p - 1)
    return phi((z * sd + hca) / sd)


def _erfinv(y):
    # Winitzki approximation, good to ~1e-3, plenty for this
    a = 0.147
    ln = math.log(1 - y * y)
    t = 2 / (math.pi * a) + ln / 2
    return math.copysign(math.sqrt(math.sqrt(t * t - ln / a) - t), y)


# ----------------------------------------------------------------------------- Torvik's own projections (optional)
_PROJ_RE = re.compile(r"^(?P<fav>.+?)(?: -(?P<spread>[\d.]+), (?P<s1>\d+)-(?P<s2>\d+))? \((?P<pct>\d+)%\)$")


def _float(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def load_projections(text):
    """
    Parse YEAR_super_sked.csv (whole-season schedule, past and upcoming games; no header).
    Columns used (checked against the 2027 file on 2026-11-26):
      col1   date 'M/D/YY'
      col3   '359 Army at 178 UTSA' (true road game) or '63 Georgetown vs. 19 Texas' (neutral)
      col4   pre-game line: 'Favorite -spread, proj-proj (win%)' or 'Favorite (100%)' vs non-D1
      col7   neutral flag: 1 = neutral, 0 = team2 at home (matched 'at'/'vs.' on all 6,056 rows)
      col8   team1 (Torvik spelling)  col12 team1 win prob  col13 team1 projected points
      col14  team2 (Torvik spelling)  col18 team2 win prob  col19 team2 projected points
    For finished games cols 12/18 are overwritten after the fact, so the col4 percentage is the
    reference: the precise columns are used only when they agree with it to within 1.5 points.
    Returns {('M/D/YY', team1, team2): {"neutral": bool, "home": team or None, "p1": prob team1,
             "pts1": float or None, "pts2": float or None}}
    """
    out = {}
    for r in csv.reader(io.StringIO(text)):
        if len(r) < 20 or not re.fullmatch(r"\d{1,2}/\d{1,2}/\d{2}", r[1].strip()) or r[7] not in ("0", "1"):
            continue
        m = _PROJ_RE.match(r[4].strip())
        if not m:
            continue
        t1, t2 = r[8].strip(), r[14].strip()
        fav = m.group("fav").strip()
        if fav == t1:
            p1 = int(m.group("pct")) / 100.0
        elif fav == t2:
            p1 = 1 - int(m.group("pct")) / 100.0
        else:
            continue
        c1, c2 = _float(r[12]), _float(r[18])
        if c1 is not None and c2 is not None and abs(c1 - p1) <= 0.015 and abs(c1 + c2 - 1) <= 0.01:
            p1 = c1
        neutral = r[7] == "1"
        out[(r[1].strip(), t1, t2)] = {"neutral": neutral, "home": None if neutral else t2, "p1": p1,
                                       "pts1": _float(r[13]), "pts2": _float(r[19])}
    return out


def torvik_lookup(home, away, proj, when=None):
    """
    Torvik's pre-game row for this pairing on the given date (default today), or None.
    Returns {"p_home": Torvik's win prob for our `home`, "neutral": bool, "torvik_home": team or None}.
    """
    if not proj:
        return None
    when = when or date.today()
    dstr = f"{when.month}/{when.day}/{when.year % 100}"
    for t1, t2 in ((away, home), (home, away)):
        hit = proj.get((dstr, t1, t2))
        if hit:
            p_home = hit["p1"] if t1 == home else 1 - hit["p1"]
            return {"p_home": p_home, "neutral": hit["neutral"], "torvik_home": hit["home"]}
    return None


# ----------------------------------------------------------------------------- games input
def parse_games(args_games, path):
    games = []
    lines = []
    if path:
        with open(path, "r", encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
    elif args_games:
        lines = [", ".join(args_games)]
    for ln in lines:
        parts = [p.strip() for p in ln.split(",")]
        if len(parts) < 3 or "@" not in parts[0]:
            print(f"  skip line (need 'Away @ Home, awayPrice, homePrice[, N]'): {ln}")
            continue
        away, home = [x.strip() for x in parts[0].split("@", 1)]
        try:
            ap, hp = int(parts[1].replace("+", "")), int(parts[2].replace("+", ""))
        except ValueError:
            print(f"  skip line (bad prices): {ln}")
            continue
        neutral = len(parts) > 3 and parts[3].upper().startswith("N")
        games.append({"away": away, "home": home, "away_price": ap, "home_price": hp, "neutral": neutral})
    return games


# ----------------------------------------------------------------------------- importable pieces
def load_torvik(refresh=False, max_age_hours=None, prefix="", cache_prefix="", label=""):
    """
    Ratings plus Torvik's schedule/projections, from cache or barttorvik.com (see fetch()).
    Returns (ratings, proj, lines, ratings_text): `lines` are the status lines main() prints.
    proj is {} if super_sked is unavailable; ratings failing raises.
    prefix/cache_prefix/label select another league, e.g. women's: "ncaaw/", "ncaaw_", "women's ".
    """
    lines = []
    text, how = fetch(f"{BASE}/{prefix}{SEASON}_team_results.csv", f"{cache_prefix}{SEASON}_team_results.csv",
                      refresh, max_age_hours)
    ratings, info = load_ratings(text)
    lines.append(f"Torvik {label}season {SEASON} ratings: {how}; {info}")
    proj = {}
    try:
        ptext, phow = fetch(f"{BASE}/{prefix}{SEASON}_super_sked.csv", f"{cache_prefix}{SEASON}_super_sked.csv",
                            refresh, max_age_hours)
        proj = load_projections(ptext)
        dstr = f"{date.today().month}/{date.today().day}/{date.today().year % 100}"
        n_today = sum(1 for k in proj if k[0] == dstr)
        n_neu = sum(1 for k, v in proj.items() if k[0] == dstr and v["neutral"])
        lines.append(f"Torvik {label}schedule (super_sked): {phow}; {len(proj)} game rows parsed, {n_today} today "
                     f"({n_neu} neutral). Site and Torvik number come from here; unlisted games use games.txt N "
                     f"and Barthag log5")
    except Exception as e:  # noqa: BLE001
        lines.append(f"Torvik {label}schedule (super_sked): unavailable ({e}); using games.txt N flags and Barthag log5")
    return ratings, proj, lines, text


def evaluate_game(g, ratings, proj, matcher, when=None, allow_illinois=False, hca=None, sd=None):
    """
    Run the model on one game dict {"away","home","away_price","home_price","neutral"}.
    Site comes from Torvik's schedule when the game is listed there (see torvik_lookup); a true
    home team that FanDuel listed as away is flipped, prices included.
    Returns a dict. On skip: {"skip": reason, "label": ...}. Otherwise keys:
      g (possibly flipped copy), label, h, aw, hhow, ahow, neutral, site_note,
      p_home (ours), t_home (Torvik), src ("super_sked" or "barthag"), margin, hp, apts.
    """
    h, hhow = matcher.match(g["home"])
    aw, ahow = matcher.match(g["away"])
    g = dict(g)
    tsk = torvik_lookup(h, aw, proj, when) if (h and aw) else None
    site_note = ""
    if tsk:
        if tsk["neutral"] != g["neutral"]:
            site_note = (f"; site from Torvik: {'neutral' if tsk['neutral'] else 'home game'} "
                         f"(games.txt said {'N' if g['neutral'] else 'home'})")
        g["neutral"] = tsk["neutral"]
        if not tsk["neutral"] and tsk["torvik_home"] == aw:
            # FanDuel listed the true home team as away: flip so home court goes to the right side
            g = {**g, "home": g["away"], "away": g["home"],
                 "home_price": g["away_price"], "away_price": g["home_price"]}
            h, aw, hhow, ahow = aw, h, ahow, hhow
            tsk = {**tsk, "p_home": 1 - tsk["p_home"]}
            site_note += f"; home/away flipped to match Torvik ({h} at home)"
    label = f"{g['away']} @ {g['home']}" + (" (N)" if g["neutral"] else "")
    if h is None or aw is None:
        reason = (f"{'home ' + hhow if h is None else ''}{' / ' if h is None and aw is None else ''}"
                  f"{'away ' + ahow if aw is None else ''}")
        return {"skip": reason, "label": label, "g": g}
    illinois = key(h) in ILLINOIS_KEYS or key(aw) in ILLINOIS_KEYS
    if illinois and not allow_illinois:
        return {"skip": "Illinois school (house rule)", "illinois": True, "label": label, "g": g,
                "h": h, "aw": aw}

    p_home, margin, hp, apts = our_prob(h, aw, ratings, g["neutral"], hca, sd)
    t_home = tsk["p_home"] if tsk else None
    src = "super_sked"
    if t_home is None:
        t_home = torvik_barthag_prob(h, aw, ratings, g["neutral"], hca, sd)
        src = "barthag"
    return {"skip": None, "illinois": illinois, "g": g, "label": label, "h": h, "aw": aw,
            "hhow": hhow, "ahow": ahow,
            "neutral": g["neutral"], "site_note": site_note, "p_home": p_home, "t_home": t_home,
            "src": src, "margin": margin, "hp": hp, "apts": apts}


def price_side(p_side, t_side, price, stake=10.0):
    """cbb_check's per-side numbers: (implied, p_use, ev, agree, verdict)."""
    impl = american_to_implied(price)
    p_use = p_side if t_side is None else min(p_side, t_side)   # conservative: the lower of the two
    ev = p_use * american_profit(price, stake) - (1 - p_use) * stake - 0.50
    agree = t_side is None or abs(p_side - t_side) <= AGREE_MAX
    if price <= PARLAY_MAX_PRICE:
        if not agree:
            verdict = "models disagree 10+"
        elif p_use >= impl + EDGE_MIN:
            verdict = "PARLAY LEG OK"
        else:
            verdict = "no edge vs price"
    else:
        verdict = "+EV straight (not a parlay leg)" if (p_use >= impl + EDGE_MIN and agree) else ""
    return impl, p_use, ev, agree, verdict


# ----------------------------------------------------------------------------- main
def main():
    global HOME_COURT
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("games", nargs="*", help="games.txt path, or: 'Away @ Home' awayPrice homePrice")
    ap.add_argument("--refresh", action="store_true", help="re-download Torvik files")
    ap.add_argument("--inspect", action="store_true", help="print file shape and matched columns, then exit")
    ap.add_argument("--stake", type=float, default=10.0)
    ap.add_argument("--hca", type=float, default=HOME_COURT)
    ap.add_argument("--json", action="store_true", help="also dump results as JSON")
    a = ap.parse_args()
    HOME_COURT = a.hca

    ratings, proj, lines, text = load_torvik(a.refresh)
    for ln in lines:
        print(ln)

    if a.inspect:
        print("\nFirst 3 raw rows of the ratings file:")
        for r in list(csv.reader(io.StringIO(text)))[:3]:
            print("  ", [(i, c) for i, c in enumerate(r)])
        top = sorted(ratings.items(), key=lambda kv: -(kv[1]["oe"] - kv[1]["de"]))[:10]
        print("\nTop 10 by efficiency margin (should look like a real top 10):")
        for t, v in top:
            print(f"  {t:28s} OE {v['oe']:6.1f}  DE {v['de']:6.1f}  T {v['tempo']:5.1f}  Barthag {v['barthag']}")
        return

    games_path = a.games[0] if len(a.games) == 1 and os.path.exists(a.games[0]) else None
    games = parse_games(a.games if not games_path else None, games_path)
    if not games:
        print("No games given. See --help.")
        return

    m = Matcher(ratings)
    today = date.today().strftime("%a %b %d")
    print(f"\nEARLY-SEASON NOTE: through mid-December these ratings are part preseason prior. "
          f"Treat the first weeks as a test of the model, not a license.\n")
    print(f"{'Game (' + today + ')':52s} {'side':6s} {'price':6s} {'impl':6s} {'ours':6s} {'torvik':7s} {'EV$':6s}  verdict")
    print("-" * 110)

    results = []
    for g in games:
        ev_ = evaluate_game(g, ratings, proj, m)
        label = ev_["label"]
        if ev_["skip"]:
            print(f"{label[:52]:52s} {'':6s} {'':6s} {'':6s} {'':6s} {'':7s} {'':6s}  SKIP: {ev_['skip']}")
            continue
        g, h, aw, p_home, t_home = ev_["g"], ev_["h"], ev_["aw"], ev_["p_home"], ev_["t_home"]
        src, margin, hp, apts = ev_["src"], ev_["margin"], ev_["hp"], ev_["apts"]

        for side, team, p_side, t_side, price in (
            ("home", h, p_home, t_home, g["home_price"]),
            ("away", aw, 1 - p_home, (1 - t_home) if t_home is not None else None, g["away_price"]),
        ):
            impl, p_use, ev, agree, verdict = price_side(p_side, t_side, price, a.stake)
            tv = f"{t_side*100:5.1f}%" if t_side is not None else "  n/a "
            print(f"{(label if side == 'home' else '')[:52]:52s} {side:6s} {fmt_price(price):6s} "
                  f"{impl*100:5.1f}% {p_side*100:5.1f}% {tv:7s} {ev:6.2f}  {verdict}")
            results.append({"game": label, "side": side, "team": team, "price": price, "implied": round(impl, 4),
                            "ours": round(p_side, 4), "torvik": None if t_side is None else round(t_side, 4),
                            "torvik_source": src, "ev_at_stake": round(ev, 2), "verdict": verdict,
                            "proj_margin_home": round(margin, 1), "proj_score": f"{hp:.0f}-{apts:.0f}"})
        print(f"{'':52s} proj {h} {hp:.0f}, {aw} {apts:.0f}  (home margin {margin:+.1f}; "
              f"matched home={h!r} [{ev_['hhow']}], away={aw!r} [{ev_['ahow']}]; torvik via {src}{ev_['site_note']})")

    if a.json:
        print("\n" + json.dumps(results, indent=1))

    # EV note for the parlay rule (30% token, $5 cap, +$1 floor at $10)
    oks = [r for r in results if r["verdict"] == "PARLAY LEG OK"]
    print(f"\n{len(oks)} parlay-eligible leg(s).", end=" ")
    if len(oks) >= 3:
        best = sorted(oks, key=lambda r: -min(r["ours"], r["torvik"] or r["ours"]))[:3]
        p = 1.0
        dec = 1.0
        for r in best:
            p *= min(r["ours"], r["torvik"] or r["ours"])
            dec *= (1 + american_profit(r["price"], 1.0))
        boosted = 1 + (dec - 1) * 1.30
        ev10 = p * (boosted - 1) * 10 - (1 - p) * 10
        print(f"Best three: {', '.join(r['team'] for r in best)}; joint prob {p*100:.1f}%, "
              f"pays about {fmt_price(round((boosted-1)*100))} with the 30% boost, EV at $10 = {ev10:+.2f} "
              f"({'clears' if ev10 >= 1.0 else 'FAILS'} the +$1 floor; $5 cap applies either way).")
    else:
        print("Fewer than three; no parlay token today.")


if __name__ == "__main__":
    main()
