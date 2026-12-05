#!/usr/bin/env python3
"""
probe_oddspedia.py - Oddspedia (Uganda) -> Cloudflare D1 (database: odds-feed)

Football and basketball. Oddspedia is the PRIORITY source: its rows are written with
source = 'oddspedia_ug' and replace SureBetAfrica rows for the same match/bookmaker/market.
Anything Oddspedia does not have is left alone, so SureBetAfrica (scrape_odds.py) fills the gaps.

What it does each run:
  1. Finds upcoming matches from the Oddspedia listing pages (or from FB_MATCHES / BB_MATCHES).
  2. Reads team names, kickoff and logos from each match page (cached in D1 for basketball).
  3. Football: looks for the same match among the SureBetAfrica matches already in D1
     (kickoff within 30 minutes + similar team names) and reuses its id and logos.
  4. Fetches odds from getMatchOdds, one group per request. Cloudflare is handled like the
     working probe_basketball.py: fast request first, StealthySession when blocked.
  5. Keeps FULL-GAME rows only:
       football   1X2 (odds table), Over/Under 1.5-4.5, BTTS, Double Chance
       basketball Moneyline (odds table), Spread (main line), Total Points (main line)
     Missing prices are never written as 0. A row needs every price of its market.
  6. Writes to D1 in batches and removes only its own stale rows.

Everything it learns is saved to PROBE_DEBUG_DIR (summary.json, listing pages, sample match
pages, first raw payload per group) so a dry run shows exactly what Oddspedia returned.

Environment variables (GitHub secrets):
  CF_API_TOKEN, CF_ACCOUNT_ID, D1_DATABASE_ID   -> D1 access
  CLOUDINARY_URL                                -> team logo uploads
Optional:
  DRY_RUN=1            scrape and print only, write nothing (also automatic without D1 secrets)
  SPORTS=both          both | football | basketball
  GEO=UG
  DAYS_AHEAD=4
  MAX_MATCHES=40
  MAX_RUN_SECONDS=1200
  FB_MATCHES / BB_MATCHES   comma-separated Oddspedia match URLs (skips the listing page)
  ODDSPEDIA_COOKIE, ODDSPEDIA_PROXY
  PROBE_DEBUG_DIR=out/probe_oddspedia
"""
import difflib
import io
import json
import os
import re
import sys
import time
import unicodedata
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import requests

BASE = "https://oddspedia.com"
SOURCE = "oddspedia_ug"


def env_int(name, default):
    raw = (os.environ.get(name) or "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


GEO = (os.environ.get("GEO") or "UG").strip().upper() or "UG"
DAYS_AHEAD = max(1, env_int("DAYS_AHEAD", 4))
MAX_MATCHES = max(1, env_int("MAX_MATCHES", 40))
MAX_RUN_SECONDS = max(60, env_int("MAX_RUN_SECONDS", 1200))
MAX_LOGO_UPLOADS = 60
SLEEP_S = 0.5
TIMEOUT_S = 30
COOKIE = (os.environ.get("ODDSPEDIA_COOKIE") or "").strip()
PROXY = (os.environ.get("ODDSPEDIA_PROXY") or "").strip() or None
DEBUG_DIR = (os.environ.get("PROBE_DEBUG_DIR") or "out/probe_oddspedia").strip()
UA = ("Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Mobile Safari/537.36")

FOOTBALL_OU_LINES = {1.5, 2.5, 3.5, 4.5}   # same lines scrape_odds.py stores
FULL_GAME_IDS = {"football": {100}, "basketball": {200}}   # ot_id of the full-game period
FULL_GAME_NAME = re.compile(r"^(ft\b|full[\s-]*time|full[\s-]*game|regular[\s-]*time)", re.I)

EAT = timedelta(hours=3)   # Kampala = UTC+3
NOW = datetime.now(timezone.utc)
RUN_TS = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
_eat_now = NOW + EAT
END_WINDOW = (datetime(_eat_now.year, _eat_now.month, _eat_now.day, tzinfo=timezone.utc)
              + timedelta(days=DAYS_AHEAD + 1, seconds=-1) - EAT)

# Oddspedia names -> the names scrape_odds.py uses, so one bookmaker is never shown twice.
SUREBET_NAMES = ["Betika", "SportPesa", "BetPawa", "22Bet", "Odibets", "Mozzart", "1xBet",
                 "MSport", "Melbet", "SportyBet", "BetWay", "Bet9ja", "BetKing", "Stake"]
BOOK_CANON = {re.sub(r"[^a-z0-9]", "", n.lower()): n for n in SUREBET_NAMES}
BOOK_CANON.update({"stakecom": "Stake", "betwaycom": "BetWay", "sportybetcom": "SportyBet"})


def log(*args):
    print(*args, flush=True)


# ------------------------------------------------------------------ small helpers
def to_text(value):
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


def canon_book(name):
    clean = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    return BOOK_CANON.get(clean, (name or "").strip())


def to_price(value):
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if 1.01 <= f <= 1000 else None


def to_line(value):
    if value is None or isinstance(value, bool):
        return None
    s = str(value).strip()
    return float(s) if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", s) else None


def to_utc_iso(value):
    """Epoch or ISO string WITH a timezone -> 'YYYY-MM-DDTHH:MM:SSZ'. No timezone = None (never guess)."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        if re.fullmatch(r"\d{13}", s):
            d = datetime.fromtimestamp(int(s) / 1000.0, tz=timezone.utc)
        elif re.fullmatch(r"\d{10}(?:\.\d+)?", s):
            d = datetime.fromtimestamp(float(s), tz=timezone.utc)
        else:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if d.tzinfo is None:
                return None
            d = d.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value):
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def in_window(kickoff):
    k = parse_iso(kickoff)
    return NOW < k <= END_WINDOW


def slug_team(name):
    s = re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")
    return s[:40] if s else "team"


def save_debug(name, content, limit=600000):
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        text = content if isinstance(content, str) else json.dumps(content, indent=2, default=str)
        with open(os.path.join(DEBUG_DIR, name), "w", encoding="utf-8") as fh:
            fh.write(text[:limit])
    except Exception as exc:
        log(f"   (could not save debug file {name}: {exc})")


# ------------------------------------------------------------------ http (same method as the working probe)
CF_MARKERS = ("just a moment...", "checking your browser", "cf-browser-verification",
              "/cdn-cgi/challenge-platform")


def is_cloudflare_block(status, body):
    low = to_text(body).lower()
    if status in (403, 429, 503):
        return True
    return any(m in low for m in CF_MARKERS)


def unwrap_pre(body):
    m = re.search(r"<pre[^>]*>(.*?)</pre>", body, flags=re.S | re.I)
    return (m.group(1) if m else body).strip()


class Web:
    """Fast request first. After the first Cloudflare block, everything goes through one StealthySession."""

    def __init__(self):
        self.stealth = None
        self.stealth_cm = None
        self.stealth_failed = False
        self.force_stealth = False
        self.stats = Counter()

    def close(self):
        if self.stealth_cm is not None:
            try:
                self.stealth_cm.__exit__(None, None, None)
            except Exception:
                pass
            self.stealth_cm = self.stealth = None

    def _fast(self, url, referer):
        try:
            from scrapling.fetchers import Fetcher
            kwargs = {"impersonate": "chrome", "timeout": TIMEOUT_S}
            headers = {}
            if referer:
                headers["Referer"] = referer
            if COOKIE:
                headers["Cookie"] = COOKIE
            if headers:
                kwargs["headers"] = headers
            if PROXY:
                kwargs["proxy"] = PROXY
            try:
                resp = Fetcher.get(url, **kwargs)
            except TypeError:
                kwargs.pop("proxy", None)
                resp = Fetcher.get(url, **kwargs)
            return getattr(resp, "status", None), to_text(getattr(resp, "body", b""))
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"

    def _open_stealth(self, warmup):
        if self.stealth is not None:
            return True
        if self.stealth_failed:
            return False
        try:
            from scrapling.fetchers import StealthySession
        except ImportError as exc:
            log(f"   StealthySession unavailable: {exc}")
            self.stealth_failed = True
            return False
        kwargs = {"solve_cloudflare": True, "headless": True}
        if PROXY:
            kwargs["proxy"] = PROXY
        try:
            cm = StealthySession(**kwargs)
            self.stealth = cm.__enter__()
            self.stealth_cm = cm
            try:
                try:
                    self.stealth.fetch(warmup, solve_cloudflare=True)
                except TypeError:
                    self.stealth.fetch(warmup)
            except Exception:
                pass
            return True
        except Exception as exc:
            log(f"   StealthySession failed to start: {exc}")
            self.stealth_failed = True
            self.stealth = self.stealth_cm = None
            return False

    def _stealth_get(self, url, kind):
        try:
            try:
                resp = self.stealth.fetch(url, solve_cloudflare=True)
            except TypeError:
                resp = self.stealth.fetch(url)
            body = to_text(getattr(resp, "body", b""))
            if not body:
                html_attr = getattr(resp, "html_content", None)
                body = to_text(html_attr() if callable(html_attr) else html_attr)
            if kind == "json":
                body = unwrap_pre(body)
            return getattr(resp, "status", 200 if body else None), body
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"

    def get(self, url, referer=None, kind="html"):
        """Returns (status, body, via). kind='json' unwraps the <pre> a browser puts around JSON."""
        if not self.force_stealth:
            status, body = self._fast(url, referer)
            if status is not None and not is_cloudflare_block(status, body):
                self.stats["fast_ok"] += 1
                return status, body, "fast"
            self.stats["blocked"] += 1
            self.force_stealth = True
        if not self._open_stealth(referer or f"{BASE}/"):
            return None, "no browser session", "none"
        status, body = self._stealth_get(url, kind)
        self.stats["stealth_ok" if status == 200 else "stealth_fail"] += 1
        return status, body, "stealth"


# ------------------------------------------------------------------ discovery
def extract_match_links(markup, sport):
    text = markup.replace("\\u002F", "/").replace("\\/", "/")
    pat = re.compile(
        rf"(?:https?://oddspedia\.com)?(/{sport}/[a-z0-9][a-z0-9\-/]*?-(\d{{5,}}))(?=[\"'?#\s<\\]|$)", re.I)
    out = {}
    for m in pat.finditer(text):
        out.setdefault(m.group(2), BASE + m.group(1))
    return out


def parse_specs(raw, sport):
    out = {}
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        m = re.search(r"-(\d{5,})/?(?:[?#].*)?$", item)
        if not m:
            log(f"   skipped '{item}': give the full Oddspedia match URL (it must end with -<matchKey>)")
            continue
        url = item if item.startswith("http") else BASE + "/" + item.lstrip("/")
        out[m.group(1)] = url
    return out


def discover(web, sports, summary):
    found = {}
    for sport in sports:
        explicit = parse_specs(os.environ.get("FB_MATCHES" if sport == "football" else "BB_MATCHES"), sport)
        links = dict(explicit)
        if not explicit:
            for path in (f"/{sport}/odds", f"/{sport}"):
                status, body, via = web.get(BASE + path, referer=f"{BASE}/", kind="html")
                summary["listing"].append({"sport": sport, "path": path, "status": status,
                                           "via": via, "bytes": len(body or "")})
                log(f"   listing {path}: status={status} via={via} bytes={len(body or '')}")
                if body:
                    save_debug(f"listing_{sport}_{path.strip('/').replace('/', '_')}.html", body, 400000)
                if status == 200 and body:
                    links.update(extract_match_links(body, sport))
                if links:
                    break
                time.sleep(SLEEP_S)
        log(f"   {sport}: {len(links)} match links")
        for key, url in links.items():
            found[(sport, key)] = {"sport": sport, "key": key, "url": url}
    # interleave sports so a time limit never starves one of them
    by_sport = {s: [v for (sp, _), v in found.items() if sp == s] for s in sports}
    out = []
    while any(by_sport.values()):
        for s in sports:
            if by_sport[s]:
                out.append(by_sport[s].pop(0))
    return out


# ------------------------------------------------------------------ match page (teams, kickoff, logos)
def iter_ld_events(markup):
    for m in re.finditer(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', markup, re.S | re.I):
        try:
            data = json.loads(m.group(1).strip())
        except Exception:
            continue
        stack = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                t = item.get("@type")
                types = t if isinstance(t, list) else [t]
                if any("SportsEvent" in str(x) for x in types):
                    yield item
                stack.extend(v for v in item.values() if isinstance(v, (dict, list)))


def team_field(ev, key):
    t = ev.get(key)
    if isinstance(t, dict):
        logo = t.get("logo") or t.get("image")
        if isinstance(logo, dict):
            logo = logo.get("url")
        return (t.get("name") or "").strip(), (logo or None)
    return "", None


def parse_match_page(markup):
    """Best effort. Returns dict(home, away, kickoff, league, home_logo_url, away_logo_url, method)."""
    info = {"home": "", "away": "", "kickoff": None, "league": None,
            "home_logo_url": None, "away_logo_url": None, "method": None}
    for ev in iter_ld_events(markup):
        home, hl = team_field(ev, "homeTeam")
        away, al = team_field(ev, "awayTeam")
        if home and away:
            info.update(home=home, away=away, home_logo_url=hl, away_logo_url=al, method="ld+json")
            info["kickoff"] = to_utc_iso(ev.get("startDate"))
            sup = ev.get("superEvent")
            if isinstance(sup, dict) and sup.get("name"):
                info["league"] = str(sup["name"]).strip()
            break
    if not info["home"]:
        t = re.search(r"<title[^>]*>(.*?)</title>", markup, re.S | re.I)
        og = re.search(r'property=["\']og:title["\'][^>]*content=["\']([^"\']+)', markup, re.I)
        for title in (og.group(1) if og else "", t.group(1) if t else ""):
            m = re.match(r"\s*(.+?)\s+(?:vs\.?|v)\s+(.+?)(?:\s+[-–|:]|\s+Odds|\s+Predictions?|\s*$)", title, re.I)
            if m:
                info.update(home=m.group(1).strip(), away=m.group(2).strip(), method="title")
                break
    if not info["kickoff"]:
        for pat in (r'"(?:startDate|startTime|start_time|matchstart|date_start|kickoff)"\s*:\s*"?([^",}\s]+)',
                    r'<time[^>]*datetime=["\']([^"\']+)'):
            m = re.search(pat, markup)
            if m and to_utc_iso(m.group(1)):
                info["kickoff"] = to_utc_iso(m.group(1))
                info["method"] = (info["method"] or "") + "+kickoff-regex"
                break
    return info


# ------------------------------------------------------------------ football: match against SureBetAfrica
STOP_WORDS = {"fc", "cf", "sc", "ac", "afc", "fk", "sk", "club", "the", "de", "cd", "ud", "sv", "as", "ss"}
ABBREV = {"utd": "united", "man": "manchester", "st": "saint", "intl": "international"}


def norm_team(name):
    s = unicodedata.normalize("NFKD", name or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower().replace("&", " and ")
    tokens = [ABBREV.get(t, t) for t in re.split(r"[^a-z0-9]+", s) if t and t not in STOP_WORDS]
    return "".join(tokens)


def team_sim(a, b):
    na, nb = norm_team(a), norm_team(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if min(len(na), len(nb)) >= 4 and (na in nb or nb in na):
        return 0.9
    return difflib.SequenceMatcher(None, na, nb).ratio()


def find_surebet_match(cands, home, away, kickoff, used):
    ko = parse_iso(kickoff)
    best = None
    for c in cands:
        if c["id"] in used:
            continue
        try:
            ck = parse_iso(c["kickoff"])
        except Exception:
            continue
        if abs((ck - ko).total_seconds()) > 1800:
            continue
        score = min(team_sim(home, c["home"]), team_sim(away, c["away"]))
        if score >= 0.85 and (best is None or score > best[0]):
            best = (score, c)
    return best


# ------------------------------------------------------------------ odds payload
SLOTS = {"1x2": ("h", "d", "a"), "ml": ("h", "a"), "spread": ("h", "a"),
         "ou": ("over", "under"), "btts": ("yes", "no"), "dc": ("x1", "x12", "x2")}
SLOT_PATTERNS = {
    "h": r"^(home|1)$", "d": r"^(draw|x)$", "a": r"^(away|2)$",
    "over": r"^over", "under": r"^under", "yes": r"^yes$", "no": r"^no$",
    "x1": r"^(1x|home or draw|home/draw)$", "x12": r"^(12|home or away|home/away)$",
    "x2": r"^(x2|draw or away|draw/away)$",
}
SUM_RANGE = {"1x2": (0.90, 1.60), "ml": (0.95, 1.35), "spread": (0.95, 1.35),
             "ou": (0.95, 1.35), "btts": (0.95, 1.35), "dc": (1.85, 2.60)}
MARKET_CODE = {"ou": "ou", "btts": "btts", "dc": "dc", "spread": "spread"}
LINE_KEYS = ("handicap", "hcp", "total", "line", "value", "points", "spread", "h")


def odds_url(match_key, group_id):
    query = urlencode({
        "wettsteuer": "0", "geoCode": GEO, "bookmakerGeoCode": GEO, "bookmakerGeoState": "",
        "matchKey": match_key, "oddGroupId": group_id, "inplay": "0", "language": "en",
    })
    return f"{BASE}/api/v1/getMatchOdds?{query}"


def group_list(payload):
    pm = ((payload or {}).get("data") or {}).get("prematch")
    return [g for g in pm if isinstance(g, dict)] if isinstance(pm, list) else []


def resolve_groups(groups, sport):
    """kind -> group id, decided by the group NAMES Oddspedia returns, with fixed fallbacks."""
    out = {}
    bad = re.compile(r"half|1st|2nd|quarter|team|corner|card|exact|odd|even|asian|handicap|draw no bet|"
                     r"htft|half time", re.I)
    for g in groups:
        name = str(g.get("name") or "").strip().lower()
        gid = g.get("id")
        if gid is None or not name:
            continue
        if sport == "basketball":
            if name == "moneyline":
                out.setdefault("ml", gid)
            elif name == "spread":
                out.setdefault("spread", gid)
            elif name in ("total points", "total", "totals"):
                out.setdefault("ou", gid)
        else:
            if bad.search(name) and not re.search(r"double chance", name):
                continue
            if re.search(r"3-?way|1x2|full.?time result|match result|match winner", name):
                out.setdefault("1x2", gid)
            elif re.search(r"over\s*/?\s*under|total goals|^totals?$", name):
                out.setdefault("ou", gid)
            elif re.search(r"both teams to score|btts", name):
                out.setdefault("btts", gid)
            elif re.search(r"double chance", name):
                out.setdefault("dc", gid)
    defaults = {"basketball": {"ml": 2, "spread": 3, "ou": 4}, "football": {"1x2": 1}}[sport]
    for kind, gid in defaults.items():
        out.setdefault(kind, gid)
    return out


def assign_slots(names, kind):
    slots = SLOTS[kind]
    low = [str(n or "").strip().lower() for n in (names or [])[:3]]
    mapping = {}
    for slot in slots:
        pat = re.compile(SLOT_PATTERNS[slot])
        for i, n in enumerate(low):
            if pat.search(n) and i not in mapping.values():
                mapping[slot] = i
                break
    if len(mapping) == len(slots):
        return mapping
    if len(low) == len(slots):
        return {s: i for i, s in enumerate(slots)}   # positional fallback
    return None


def pick_full_period(periods, sport):
    for p in periods:
        if p.get("ot_id") in FULL_GAME_IDS[sport] or FULL_GAME_NAME.search(str(p.get("name") or "")):
            return p, False
    return (periods[0], True) if periods else (None, False)


def iter_items(period):
    odds = period.get("odds")
    if isinstance(odds, list):
        yield "list", None, [r for r in odds if isinstance(r, dict)]
    elif isinstance(odds, dict):
        for tag in ("main", "alternative"):
            for item in odds.get(tag) or []:
                if not isinstance(item, dict):
                    continue
                inner = item.get("odds")
                rows = list(inner.values()) if isinstance(inner, dict) else (inner if isinstance(inner, list) else [])
                yield tag, item, [r for r in rows if isinstance(r, dict)]


def extract_line(item):
    for k in LINE_KEYS:
        v = to_line(item.get(k))
        if v is not None:
            return v
    inner = item.get("odds")
    if isinstance(inner, dict):
        for r in inner.values():
            if isinstance(r, dict):
                for k in LINE_KEYS:
                    v = to_line(r.get(k))
                    if v is not None:
                        return v
    return None


def parse_group(group, kind, sport, summary):
    """Full-game rows of one group -> list of dicts. Returns None when the group has no periods."""
    periods = group.get("periods")
    if not isinstance(periods, list) or not periods:
        return None
    mapping = assign_slots(group.get("oddsnames"), kind)
    if mapping is None:
        summary["problems"].append(f"{sport}/{kind}: cannot map oddsnames {group.get('oddsnames')}")
        return []
    period, fallback = pick_full_period(periods, sport)
    if period is None:
        return []
    if fallback:
        summary["period_fallback"].append(f"{sport}/{kind}: first period used ({period.get('name')!r})")
    needs_line = kind in ("ou", "spread")
    lo, hi = SUM_RANGE[kind]
    slots = SLOTS[kind]
    out, seen = [], set()
    for tag, item, rows in iter_items(period):
        line = None
        if needs_line:
            line = extract_line(item or {})
            if line is None:
                if len(summary["line_probe"]) < 6:
                    summary["line_probe"].append({
                        "sport": sport, "kind": kind, "tag": tag,
                        "item_keys": {k: (v if isinstance(v, (str, int, float, type(None))) else type(v).__name__)
                                      for k, v in (item or {}).items() if k != "odds"}})
                summary["counts"]["no_line"] += 1
                continue
            if tag == "alternative" and not (sport == "football" and kind == "ou" and line in FOOTBALL_OU_LINES):
                continue
            if sport == "football" and kind == "ou" and line not in FOOTBALL_OU_LINES:
                continue
        elif tag == "alternative":
            continue
        for r in rows:
            book = canon_book(r.get("bookie_name") or r.get("bookmaker_name"))
            if not book:
                continue
            prices = {s: to_price(r.get(f"o{mapping[s] + 1}")) for s in slots}
            if any(v is None for v in prices.values()):
                summary["counts"]["partial_rows_skipped"] += 1
                continue
            total = sum(1 / v for v in prices.values())
            if not (lo <= total <= hi):
                summary["counts"]["suspect_rows_skipped"] += 1
                continue
            key = (book, line)
            if key in seen:
                continue
            seen.add(key)
            summary["bookmakers"][book] += 1
            out.append({"bookmaker": book, "line": line, "prices": prices, "name": group.get("name")})
    return out


def fetch_group(web, m, gid, summary):
    url = odds_url(m["key"], gid)
    status, body, via = web.get(url, referer=m["url"], kind="json")
    time.sleep(SLEEP_S)
    try:
        payload = json.loads(body)
    except Exception:
        summary["fetch_errors"].append({"match": m["key"], "group": gid, "status": status, "via": via,
                                        "head": to_text(body)[:200]})
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        summary["fetch_errors"].append({"match": m["key"], "group": gid, "status": status,
                                        "head": "unexpected JSON shape"})
        return None
    tag = f"{m['sport']}_g{gid}"
    if tag not in summary["raw_saved"]:
        summary["raw_saved"].append(tag)
        save_debug(f"raw_{tag}_{m['key']}.json", body)
    return payload


def scrape_odds(web, m, summary):
    """Fills m['odds_rows'], m['market_rows'], m['ok_odds'], m['ok_markets']."""
    sport = m["sport"]
    first = 1 if sport == "football" else 2
    payload = fetch_group(web, m, first, summary)
    m["odds_rows"], m["market_rows"], m["ok_markets"], m["ok_odds"] = [], [], set(), False
    if payload is None:
        return
    groups = group_list(payload)
    if sport not in summary["groups_seen"]:
        summary["groups_seen"][sport] = [{"id": g.get("id"), "name": g.get("name"), "oddsnames": g.get("oddsnames")}
                                         for g in groups]
    wanted = resolve_groups(groups, sport)
    summary["group_map"][sport] = wanted
    for kind, gid in wanted.items():
        pl = payload if gid == first else fetch_group(web, m, gid, summary)
        if pl is None:
            continue
        group = next((g for g in group_list(pl) if g.get("id") == gid), None)
        rows = parse_group(group, kind, sport, summary) if group else None
        if rows is None:
            continue
        if kind in ("1x2", "ml"):
            m["ok_odds"] = True
            for r in rows:
                p = r["prices"]
                m["odds_rows"].append({"bookmaker": r["bookmaker"], "h": p["h"], "d": p.get("d"), "a": p["a"]})
        else:
            code = MARKET_CODE[kind]
            m["ok_markets"].add(code)
            for r in rows:
                p = r["prices"]
                vals = [p[s] for s in SLOTS[kind]]
                m["market_rows"].append({
                    "market": code, "line": r["line"] if r["line"] is not None else 0, "gid": gid,
                    "name": r["name"], "bookmaker": r["bookmaker"],
                    "p1": vals[0], "p2": vals[1], "p3": vals[2] if len(vals) > 2 else None})


# ------------------------------------------------------------------ Cloudinary logos
def download_image(url):
    try:
        r = requests.get(url, headers={"User-Agent": UA, "Referer": BASE + "/"}, timeout=TIMEOUT_S)
        if r.status_code == 200 and r.headers.get("content-type", "").startswith("image") and len(r.content) >= 100:
            return r.content
    except Exception:
        pass
    try:
        from scrapling.fetchers import Fetcher
        page = Fetcher.get(url, impersonate="chrome", timeout=TIMEOUT_S)
        body = bytes(getattr(page, "body", b"") or b"")
        return body if len(body) >= 100 else None
    except Exception:
        return None


def upload_logo(code, url):
    data = download_image(url)
    if not data:
        return None
    import cloudinary
    import cloudinary.uploader
    cloudinary.config(secure=True)   # reads CLOUDINARY_URL
    res = cloudinary.uploader.upload(io.BytesIO(data), public_id=f"teams/{code}",
                                     overwrite=True, resource_type="image")
    return res.get("secure_url")


def attach_logos(final, d1, dry):
    """Only for matches this script owns (new ones). SureBetAfrica matches keep their own logos."""
    needed = {}
    for m in final:
        if m.get("reuse_id"):
            continue
        for side in ("home", "away"):
            url = m.get(f"{side}_logo_url")
            if url:
                code = f"{m['sport'][:2]}-{slug_team(m[side])}"
                m[f"{side}_code"] = code
                needed.setdefault(code, (m[side], url))
    cache = {}
    if d1 and needed:
        codes = list(needed)
        for i in range(0, len(codes), 50):
            part = codes[i:i + 50]
            q = "SELECT code, logo_url FROM teams WHERE code IN (%s)" % ",".join("?" * len(part))
            for r in d1.rows(q, part):
                if r.get("logo_url"):
                    cache[r["code"]] = r["logo_url"]
    new_teams, uploads = [], 0
    if needed and not dry and not os.environ.get("CLOUDINARY_URL"):
        log("   CLOUDINARY_URL missing: new team logos will be skipped")
    for code, (name, url) in needed.items():
        if code in cache or dry or not os.environ.get("CLOUDINARY_URL") or uploads >= MAX_LOGO_UPLOADS:
            continue
        uploads += 1
        try:
            logo = upload_logo(code, url)
        except Exception as exc:
            log(f"   logo upload failed for {code}: {type(exc).__name__}: {exc}")
            continue
        if logo:
            cache[code] = logo
            new_teams.append((code, name, logo))
    for m in final:
        if m.get("reuse_id"):
            continue
        m["home_logo"] = cache.get(m.get("home_code")) or m.get("home_logo")
        m["away_logo"] = cache.get(m.get("away_code")) or m.get("away_logo")
    return new_teams, uploads


# ------------------------------------------------------------------ D1
class D1:
    def __init__(self, account, database, token):
        self.url = f"https://api.cloudflare.com/client/v4/accounts/{account}/d1/database/{database}/query"
        self.headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        self.batch_ok = True

    def _post(self, body):
        last = None
        for attempt in range(3):
            r = requests.post(self.url, headers=self.headers, json=body, timeout=60)
            if r.status_code in (429, 500, 502, 503, 504):
                last = f"HTTP {r.status_code}"
                time.sleep(2 * (attempt + 1))
                continue
            try:
                data = r.json()
            except Exception:
                raise RuntimeError(f"D1 bad response HTTP {r.status_code}")
            if not data.get("success"):
                raise RuntimeError(f"D1 error HTTP {r.status_code}: {data.get('errors')}")
            return data.get("result") or []
        raise RuntimeError(f"D1 unavailable: {last}")

    def rows(self, sql, params=None):
        result = self._post({"sql": sql, "params": params or []})
        return (result[0].get("results") or []) if result else []

    def batch(self, statements, size=25):
        """statements = [(sql, params), ...]"""
        for i in range(0, len(statements), size):
            chunk = statements[i:i + size]
            if self.batch_ok:
                try:
                    self._post({"batch": [{"sql": s, "params": p} for s, p in chunk]})
                    continue
                except RuntimeError as exc:
                    log(f"   D1 batch failed ({exc}); switching to one statement at a time")
                    self.batch_ok = False
            for s, p in chunk:
                self._post({"sql": s, "params": p})


def write_to_d1(d1, final, new_teams):
    stmts = []
    for code, name, url in new_teams:
        stmts.append((
            "INSERT INTO teams (code, name, logo_url, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(code) DO UPDATE SET name = excluded.name, logo_url = excluded.logo_url, "
            "updated_at = excluded.updated_at",
            [code, name, url, RUN_TS]))
    for m in final:
        mid = m["id"]
        if not m.get("reuse_id"):
            stmts.append((
                "INSERT INTO matches (id, sport, home, away, league, kickoff, home_logo, away_logo, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                "sport = excluded.sport, home = excluded.home, away = excluded.away, "
                "league = COALESCE(excluded.league, matches.league), kickoff = excluded.kickoff, "
                "home_logo = COALESCE(excluded.home_logo, matches.home_logo), "
                "away_logo = COALESCE(excluded.away_logo, matches.away_logo), "
                "updated_at = excluded.updated_at",
                [mid, m["sport"], m["home"], m["away"], m.get("league"), m["kickoff"],
                 m.get("home_logo"), m.get("away_logo"), RUN_TS]))
        for r in m["odds_rows"]:
            stmts.append((
                "INSERT INTO odds (match_id, bookmaker, sport, source, h, d, a, region, updated_at) "
                "VALUES (?, ?, ?, 'oddspedia_ug', ?, ?, ?, ?, ?) ON CONFLICT(match_id, bookmaker) DO UPDATE SET "
                "sport = excluded.sport, source = 'oddspedia_ug', h = excluded.h, d = excluded.d, "
                "a = excluded.a, region = excluded.region, updated_at = excluded.updated_at",
                [mid, r["bookmaker"], m["sport"], r["h"], r["d"], r["a"], GEO, RUN_TS]))
        if m["ok_odds"]:
            stmts.append(("DELETE FROM odds WHERE match_id = ? AND source = 'oddspedia_ug' AND updated_at < ?",
                          [mid, RUN_TS]))
        for r in m["market_rows"]:
            stmts.append((
                "INSERT INTO market_odds (match_id, bookmaker, market, line, sport, source, period, odd_group_id, "
                "market_name, p1, p2, p3, region, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'oddspedia_ug', '', ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(match_id, bookmaker, market, line) DO UPDATE SET "
                "sport = excluded.sport, source = 'oddspedia_ug', period = '', "
                "odd_group_id = excluded.odd_group_id, market_name = excluded.market_name, "
                "p1 = excluded.p1, p2 = excluded.p2, p3 = excluded.p3, region = excluded.region, "
                "updated_at = excluded.updated_at",
                [mid, r["bookmaker"], r["market"], r["line"], m["sport"], r["gid"], r["name"],
                 r["p1"], r["p2"], r["p3"], GEO, RUN_TS]))
        for code in sorted(m["ok_markets"]):
            stmts.append((
                "DELETE FROM market_odds WHERE match_id = ? AND market = ? AND source = 'oddspedia_ug' "
                "AND updated_at < ?", [mid, code, RUN_TS]))
    d1.batch(stmts)
    return len(stmts)


def cleanup_old(d1):
    cutoff = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-2 days')"
    sub = f"SELECT id FROM matches WHERE id LIKE 'od_%' AND kickoff < {cutoff}"
    d1.batch([
        (f"DELETE FROM odds WHERE match_id IN ({sub})", []),
        (f"DELETE FROM market_odds WHERE match_id IN ({sub})", []),
        (f"DELETE FROM matches WHERE id LIKE 'od_%' AND kickoff < {cutoff}", []),
    ])


# ------------------------------------------------------------------ main
def new_summary():
    return {"run": RUN_TS, "listing": [], "groups_seen": {}, "group_map": {}, "period_fallback": [],
            "line_probe": [], "problems": [], "fetch_errors": [], "raw_saved": [],
            "bookmakers": Counter(), "counts": Counter(), "football_matches": [], "no_meta": []}


def parse_sports():
    raw = (os.environ.get("SPORTS") or "both").strip().lower()
    out = []
    for p in re.split(r"[,\s]+", raw):
        if p in ("both", "all"):
            return ["football", "basketball"]
        if p in ("football", "soccer", "fb") and "football" not in out:
            out.append("football")
        if p in ("basketball", "bb", "nba") and "basketball" not in out:
            out.append("basketball")
    return out or ["football", "basketball"]


def main():
    start = time.monotonic()
    need = ("CF_API_TOKEN", "CF_ACCOUNT_ID", "D1_DATABASE_ID")
    have_d1 = all(os.environ.get(k) for k in need)
    dry = os.environ.get("DRY_RUN") == "1" or not have_d1
    d1 = D1(os.environ["CF_ACCOUNT_ID"], os.environ["D1_DATABASE_ID"], os.environ["CF_API_TOKEN"]) if have_d1 else None
    sports = parse_sports()
    summary = new_summary()
    log(f"== probe_oddspedia {RUN_TS} | sports={sports} geo={GEO} | "
        f"{'DRY RUN (nothing is written)' if dry else 'LIVE'} | D1 {'connected' if d1 else 'not connected'}")

    web = Web()
    try:
        log("== discover")
        found = discover(web, sports, summary)
        if not found:
            save_debug("summary.json", summary)
            log("ERROR: no matches found. Check the saved listing pages in the debug folder.")
            return 1
        log(f"   {len(found)} candidate matches")

        sb_cands, cached, used_sb = [], {}, set()
        if d1:
            try:
                lo = (NOW - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
                hi = (END_WINDOW + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
                sb_cands = d1.rows(
                    "SELECT id, home, away, kickoff FROM matches WHERE sport = 'football' AND kickoff >= ? "
                    "AND kickoff <= ? AND id NOT LIKE 'od_%'", [lo, hi])
                for r in d1.rows("SELECT id, home, away, league, kickoff, home_logo, away_logo FROM matches "
                                 "WHERE id LIKE 'od_%' AND kickoff > ?", [RUN_TS]):
                    cached[r["id"]] = r
                log(f"   D1: {len(sb_cands)} SureBetAfrica football matches, {len(cached)} cached Oddspedia matches")
            except Exception as exc:
                log(f"   D1 read failed ({exc}); matching and caching skipped")
        else:
            log("   no D1 connection: football matching against SureBetAfrica skipped")

        log("== scrape matches")
        final, pages_saved = [], 0
        for m in found:
            if time.monotonic() - start >= MAX_RUN_SECONDS or len(final) >= MAX_MATCHES:
                log(f"limit reached: {len(final)} matches scraped")
                break
            sport, key = m["sport"], m["key"]
            own_id = f"od_{sport}_{key}"
            c = cached.get(own_id)
            if c:
                m.update(home=c["home"], away=c["away"], league=c["league"], kickoff=c["kickoff"],
                         home_logo=c["home_logo"], away_logo=c["away_logo"])
            else:
                status, body, via = web.get(m["url"], referer=f"{BASE}/", kind="html")
                time.sleep(SLEEP_S)
                if body and pages_saved < 3:
                    pages_saved += 1
                    save_debug(f"matchpage_{sport}_{key}.html", body, 300000)
                info = parse_match_page(body) if status == 200 and body else {}
                if not (info.get("home") and info.get("away") and info.get("kickoff")):
                    log(f"   {sport} {key}: no team names/kickoff found (status={status}); skipped")
                    summary["no_meta"].append({"match": key, "url": m["url"], "status": status,
                                               "found": {k: v for k, v in info.items() if k.endswith(('home', 'away', 'kickoff', 'method'))}})
                    continue
                m.update(home=info["home"], away=info["away"], league=info.get("league"),
                         kickoff=info["kickoff"], home_logo_url=info.get("home_logo_url"),
                         away_logo_url=info.get("away_logo_url"))
            if not in_window(m["kickoff"]):
                continue
            m["id"] = own_id
            if sport == "football" and sb_cands:
                best = find_surebet_match(sb_cands, m["home"], m["away"], m["kickoff"], used_sb)
                if best:
                    m["id"], m["reuse_id"] = best[1]["id"], True
                    used_sb.add(best[1]["id"])
                    summary["football_matches"].append({"oddspedia": f"{m['home']} v {m['away']}",
                                                        "surebet": f"{best[1]['home']} v {best[1]['away']}",
                                                        "score": round(best[0], 2)})
                else:
                    summary["football_matches"].append({"oddspedia": f"{m['home']} v {m['away']}",
                                                        "surebet": None})
            scrape_odds(web, m, summary)
            if not m["odds_rows"] and not m["market_rows"]:
                log(f"   {sport} {key} {m['home']} v {m['away']}: no odds, skipped")
                continue
            summary["counts"][f"{sport}_matches"] += 1
            summary["counts"]["odds_rows"] += len(m["odds_rows"])
            summary["counts"]["market_rows"] += len(m["market_rows"])
            final.append(m)
            log(f"   {m['id']} {m['kickoff']} {m['home']} v {m['away']}: "
                f"{len(m['odds_rows'])} 1X2/ML rows, {len(m['market_rows'])} market rows"
                f"{' [matched SureBet]' if m.get('reuse_id') else ''}")

        log("== logos")
        new_teams, uploads = attach_logos(final, d1, dry)
        log(f"   {uploads} uploads, {len(new_teams)} new logos saved")

        statements = 0
        if not dry:
            log("== write to D1")
            try:
                if final:
                    statements = write_to_d1(d1, final, new_teams)
                cleanup_old(d1)
            except Exception as exc:
                log(f"ERROR writing to D1: {exc}")
                save_debug("summary.json", summary)
                return 1
    finally:
        web.close()

    summary["fetch_stats"] = dict(web.stats)
    summary["bookmakers"] = dict(summary["bookmakers"].most_common())
    summary["counts"] = dict(summary["counts"])
    summary["statements_written"] = statements
    summary["dry_run"] = dry
    save_debug("summary.json", summary)

    line = (f"Oddspedia run {RUN_TS}: {len(found)} found, {len(final)} scraped "
            f"({summary['counts'].get('football_matches', 0)} football, "
            f"{summary['counts'].get('basketball_matches', 0)} basketball), "
            f"{summary['counts'].get('odds_rows', 0)} 1X2/ML rows, {summary['counts'].get('market_rows', 0)} market rows, "
            f"{len(summary['bookmakers'])} bookmakers, no_line={summary['counts'].get('no_line', 0)}, "
            f"no_meta={len(summary['no_meta'])}, fetch_errors={len(summary['fetch_errors'])}, "
            f"{len(new_teams)} new logos{' [dry run]' if dry else ''}")
    log("== done\n" + line)
    gh = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh:
        with open(gh, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
