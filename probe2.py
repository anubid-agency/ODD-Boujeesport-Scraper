#!/usr/bin/env python3
"""
Probe round 3.1 (standalone, Scrapling based).

Part "sba"       SureBetAfrica: region pages (kenya, nigeria, ghana), league pages,
                 and fixture pages across kenya, nigeria, and ghana. Extracts
                 bookmaker table container HTML (scripts/styles/head stripped),
                 row counts, ordered bookmaker names, market tab hooks, and
                 SportsEvent ld+json offers.
Part "oddspedia" Opens Oddspedia once on /odds in StealthySession, captures
                 getMaxOddsWithPagination, replays inside the page for UG, KE, NG
                 over now..now+48h (perPage=150, popularLeaguesOnly=0 and 1,
                 pages 1..5 until <perPage), extracts match objects (removing
                 affiliate "link" fields), and tests plain Fetcher cookie reuse
                 immediately and after a 5-minute wait.

Report order in out/probe2/report.md (< ~20 KB):
  1. Oddspedia results
  2. SureBetAfrica summary & fixture tables
  3. Bookmaker table HTML snippets (1 per region, ~1500 chars, row count & ordered books)
  4. ld+json SportsEvent blocks (1 full per region, compact offer lines for others; truncated first if >20 KB)

Output under out/probe2/:
  report.md    compact summary (paste into chat)
  report.json  full results
  sba/, oddspedia/   saved pages and responses

A block or failure is recorded as a result and never fails the workflow.

Environment variables:
  PROBE2_OUT    output dir (default out/probe2)
  PROBE2_PARTS  all | sba | oddspedia (comma list allowed)
"""
import html as html_lib
import json
import os
import re
import sys
import time
import traceback
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

OUT = Path(os.environ.get("PROBE2_OUT", "out/probe2"))
PARTS = {p.strip().lower() for p in os.environ.get("PROBE2_PARTS", "all").split(",") if p.strip()}

SBA_BASE = "https://www.surebetafrica.com"
SBA_REGIONS = ["kenya", "nigeria", "ghana"]
SBA_DETAIL_REGIONS = ["kenya", "nigeria", "ghana"]
SBA_LEAGUES = [
    ("kenya", "premier-league"),
    ("nigeria", "premier-league"),
    ("kenya", "la-liga"),
    ("ghana", "premier-league"),
]
FIXTURES_PER_REGION = 3
POLITE_SLEEP_S = 1.0

ODDSPEDIA_ODDS_URL = "https://oddspedia.com/odds"
GEOS = ["UG", "KE", "NG"]
POPULAR_FLAGS = [0, 1]
MAX_PAGES_PER_COMBO = 5
PER_PAGE = 150
COOKIE_WAIT_S = 300
ODDS_ENDPOINT = "getMaxOddsWithPagination"

TARGET_BOOKS_CHECK = [
    "Betika", "22Bet", "1xBet", "BetPawa", "SportyBet",
    "MSport", "BetWay", "SportPesa", "Melbet", "Mozzart", "Odibets",
]

HTTP_TIMEOUT_S = 30
BROWSER_TIMEOUT_MS = 90_000
MAX_SAVE_BYTES = 3_000_000
REPORT_BYTE_BUDGET = 19_800

BOOKS = {
    "BetPawa": r"bet\s?-?pawa", "22Bet": r"\b22\s?-?bet\b", "1xBet": r"\b1\s?-?x\s?-?bet\b",
    "Betika": r"\bbetika\b", "ForteBet": r"forte\s?-?bet", "ChampionBet": r"champion\s?-?bet",
    "AbaBet": r"\baba\s?-?bet\b", "BangBet": r"bang\s?-?bet", "GSB": r"\bgsb\b|gal\s?-?sport",
    "Kagwirawo": r"kagwirawo|\bkbet\b", "SaharaGames": r"sahara\s?-?games",
    "BongoBongo": r"bongo\s?-?bongo", "BetVita": r"bet\s?-?vita", "Forzza": r"\bforzza\b",
    "PremierBet": r"premier\s?-?bet", "SportyBet": r"sporty\s?-?bet", "Melbet": r"\bmel\s?-?bet\b",
    "MSport": r"\bmsport\b", "BetWay": r"\bbet\s?-?way\b", "SportPesa": r"sport\s?-?pesa",
    "Mozzart": r"mozzart", "Odibets": r"odi\s?-?bets?\b", "BetKing": r"bet\s?-?king",
    "Bet9ja": r"bet\s?-?9ja", "Stake": r"\bstake\b", "FanDuel": r"fan\s?-?duel",
}
ALLOWLIST = {
    "BetPawa", "22Bet", "1xBet", "Betika", "ForteBet", "ChampionBet", "AbaBet", "BangBet",
    "GSB", "Kagwirawo", "SaharaGames", "BongoBongo", "BetVita", "Forzza", "PremierBet",
    "SportyBet", "Melbet", "MSport", "BetWay", "SportPesa",
}

FIX_RE = re.compile(
    r'href=["\'](/(?:kenya|nigeria|ghana)/leagues/([a-z0-9-]+)/(\d{4}-\d{2}-\d{2})/([a-z0-9-]+))["\']', re.I
)
ODDS_NUM_RE = re.compile(r"(?<![\d.])\d{1,3}\.\d{2}(?![\d.])")


# ---------------------------------------------------------------- helpers
def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def to_text(value):
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


def page_html(page):
    value = getattr(page, "html_content", None)
    if value:
        return to_text(value)
    return to_text(getattr(page, "body", b""))


def strip_head_script_style(markup):
    cleaned = re.sub(r"(?is)<head\b[^>]*>.*?</head>", " ", markup)
    cleaned = re.sub(r"(?is)<(script|style|noscript)\b[^>]*>.*?</\1>", " ", cleaned)
    return cleaned


def strip_tags(markup):
    cleaned = strip_head_script_style(markup)
    cleaned = re.sub(r"(?s)<[^>]+>", " ", cleaned)
    return re.sub(r"\s+", " ", html_lib.unescape(cleaned)).strip()


def save_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8", "replace")[:MAX_SAVE_BYTES])


def books_in(text):
    return sorted(n for n, pat in BOOKS.items() if re.search(pat, text, re.I))


def ordered_books_in(text):
    hits = []
    for name, pat in BOOKS.items():
        m = re.search(pat, text, re.I)
        if m:
            hits.append((m.start(), name))
    hits.sort(key=lambda pair: pair[0])
    ordered = []
    for _, name in hits:
        if name not in ordered:
            ordered.append(name)
    return ordered


def scrub_links(obj):
    """Recursively remove any affiliate 'link' fields from parsed structures."""
    if isinstance(obj, dict):
        return {k: scrub_links(v) for k, v in obj.items() if str(k).lower() != "link"}
    if isinstance(obj, list):
        return [scrub_links(x) for x in obj]
    return obj


# ---------------------------------------------------------------- fetching
def fetch(url):
    """Plain fast HTTP first; one-off stealth browser fetch if that fails."""
    res = {"url": url, "via": "http", "status": None, "html": "", "error": None}
    t0 = time.time()
    try:
        from scrapling.fetchers import Fetcher
        try:
            page = Fetcher.get(url, stealthy_headers=True, impersonate="chrome", timeout=HTTP_TIMEOUT_S)
        except Exception:
            page = Fetcher.get(url, timeout=HTTP_TIMEOUT_S)
        res["status"] = getattr(page, "status", None)
        res["html"] = page_html(page)
    except Exception as exc:
        res["error"] = f"{type(exc).__name__}: {exc}"
    if res["status"] != 200 or len(res["html"]) < 2000:
        try:
            from scrapling.fetchers import StealthyFetcher
            page = StealthyFetcher.fetch(url, headless=True, network_idle=True, timeout=BROWSER_TIMEOUT_MS)
            res["via"] = "browser"
            res["status"] = getattr(page, "status", None)
            res["html"] = page_html(page)
            res["error"] = None
        except Exception as exc:
            res["error"] = (res["error"] or "") + f" | browser: {type(exc).__name__}: {exc}"
    res["seconds"] = round(time.time() - t0, 1)
    return res


# ---------------------------------------------------------------- SureBetAfrica parsing
def extract_fixtures(markup):
    seen, out = set(), []
    for m in FIX_RE.finditer(markup):
        path = m.group(1)
        if path in seen:
            continue
        seen.add(path)
        out.append({"path": path, "league": m.group(2), "date": m.group(3), "slug": m.group(4)})
    return out


def date_info(fixtures, today):
    dates = sorted({f["date"] for f in fixtures})
    if not dates:
        return {"min": None, "max": None, "past": 0, "future": 0, "stale": None}
    t = today.isoformat()
    past = sum(1 for f in fixtures if f["date"] < t)
    return {
        "min": dates[0], "max": dates[-1], "past": past, "future": len(fixtures) - past,
        "stale": dates[-1] < t,
    }


def extract_ld_json_blocks(markup):
    blocks = []
    for m in re.finditer(r'<script([^>]*type=["\']application/ld\+json["\'][^>]*)>(.*?)</script>', markup, re.S | re.I):
        raw = m.group(2).strip()
        parsed = None
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
        blocks.append({
            "bytes": len(raw),
            "raw": raw,
            "parsed": parsed,
        })
    return blocks


def embedded_json(markup):
    found = []
    markers = ("__NUXT__", "__NEXT_DATA__", "self.__next_f", "__INITIAL_STATE__", "__remixContext", "window.__data")
    for m in re.finditer(r"<script([^>]*)>(.*?)</script>", markup, re.S | re.I):
        attrs, body = m.group(1), m.group(2)
        kind = None
        if "ld+json" in attrs:
            kind = "ld+json"
        elif "application/json" in attrs:
            kind = "application/json"
        else:
            for mk in markers:
                if mk in body[:400] or mk in attrs:
                    kind = mk
                    break
        if kind:
            found.append({"kind": kind, "bytes": len(body), "has_book_names": books_in(body)[:8], "body": body})
    return found


def extract_bookmaker_table_info(markup, max_len=1500):
    """
    Strip <head>, <script>, <style>, collapse whitespace, and locate the container
    holding all bookmaker rows with their 1/X/2 decimal prices.
    """
    clean = strip_head_script_style(markup)
    collapsed_full = re.sub(r"\s+", " ", clean).strip()

    best_container = ""
    best_score = (-1, -1)  # (book_count, odds_count)

    # Search candidate containers (table, tbody, section, div) that hold multiple books & odds
    for tag in ("table", "tbody", "section", "div"):
        for m in re.finditer(rf"(?is)<{tag}\b[^>]*>.*?</{tag}>", collapsed_full):
            chunk = m.group(0)
            if len(chunk) < 200 or len(chunk) > 25000:
                continue
            b_list = ordered_books_in(chunk)
            o_list = ODDS_NUM_RE.findall(chunk)
            if len(b_list) >= 2 and len(o_list) >= 3 * len(b_list):
                score = (len(b_list), len(o_list))
                # Prefer tighter containers when book count ties
                if score[0] > best_score[0] or (
                    score[0] == best_score[0] and (not best_container or len(chunk) < len(best_container))
                ):
                    best_score = score
                    best_container = chunk

    if not best_container:
        positions = [m.start() for pat in BOOKS.values() if (m := re.search(pat, collapsed_full, re.I))]
        if positions:
            p0, p1 = min(positions), max(positions)
            start = max(0, p0 - 250)
            end = min(len(collapsed_full), max(p0 + max_len, p1 + 350))
            best_container = collapsed_full[start:end]

    ordered_books = ordered_books_in(best_container)
    tr_count = len(re.findall(r"(?i)<tr\b", best_container))
    row_count = tr_count if tr_count > 0 else len(ordered_books)

    return {
        "snippet": best_container[:max_len],
        "full_container_len": len(best_container),
        "row_count": row_count,
        "ordered_books": ordered_books,
    }


def extract_league_card_snippet(markup, max_len=1500):
    clean = strip_head_script_style(markup)
    collapsed_full = re.sub(r"\s+", " ", clean).strip()
    m = FIX_RE.search(collapsed_full)
    if m:
        start = max(0, m.start() - 200)
        end = min(len(collapsed_full), m.end() + 1300)
        return collapsed_full[start:end][:max_len]
    return ""


def analyze_market_hooks(markup):
    clean = strip_head_script_style(markup)
    targets = {
        "1X2": r"1\s*x\s*2|full\s*time",
        "Over/Under": r"over\s*/\s*under|o/u|\bover\b.*\bunder\b",
        "GG/NG": r"gg\s*/\s*ng|both\s*teams\s*to\s*score|btts",
        "Double Chance": r"double\s*chance|\bdc\b",
    }
    hooks = {}
    for label, pat in targets.items():
        found_attrs = []
        for match in re.finditer(pat, clean, re.I):
            win_start = max(0, match.start() - 220)
            win_end = min(len(clean), match.end() + 220)
            window = clean[win_start:win_end]
            tags = re.findall(r"<([a-z0-9-]+)([^>]*)>", window, re.I)
            for tag_name, attrs in tags[-6:]:
                attr_pairs = []
                for ak in ("id", "class", "role", "aria-selected", "data-tab", "data-market", "data-target", "data-bookmaker", "data-odds"):
                    am = re.search(rf'\b{ak}=["\']([^"\']+)["\']', attrs, re.I)
                    if am:
                        attr_pairs.append(f"{ak}={am.group(1)}")
                if attr_pairs:
                    sig = f"<{tag_name} {' '.join(attr_pairs)}>"
                    if sig not in found_attrs:
                        found_attrs.append(sig)
        hooks[label] = {
            "matched_in_html": bool(re.search(pat, clean, re.I)),
            "sample_hooks": found_attrs[:5],
        }
    return hooks


def analyze_list_page(url, label, today):
    info = {
        "label": label, "url": url, "via": None, "status": None, "seconds": None,
        "error": None, "fixtures": [], "fixture_count": 0,
        "dates": {"min": None, "max": None, "past": 0, "future": 0, "stale": None},
        "books": [], "today_times": [], "datetime_attrs": [], "odds_numbers": 0,
        "card_snippet": "",
    }
    try:
        r = fetch(url)
        markup = r["html"]
        fx = extract_fixtures(markup)
        text = strip_tags(markup)
        info.update({
            "via": r["via"], "status": r["status"], "seconds": r.get("seconds"),
            "error": r["error"], "fixtures": fx, "fixture_count": len(fx),
            "dates": date_info(fx, today), "books": books_in(markup),
            "today_times": re.findall(r"Today\s+\d{1,2}:\d{2}", text)[:12],
            "datetime_attrs": re.findall(r'datetime=["\']([^"\']+)["\']', markup)[:6],
            "odds_numbers": len(ODDS_NUM_RE.findall(text)),
            "card_snippet": extract_league_card_snippet(markup),
        })
        save_text(OUT / "sba" / f"{label}.html", markup)
    except Exception as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
    return info


def analyze_fixture_page(region, fx):
    url = SBA_BASE + fx["path"]
    slug = fx["slug"]
    info = {
        "region": region, "url": url, "slug": slug, "date": fx["date"], "via": None,
        "status": None, "seconds": None, "error": None, "books": [],
        "last_movement": None, "kickoff_text": [], "datetime_attrs": [],
        "market_tabs_seen": [], "market_hooks": {}, "related_hrefs": [],
        "ld_json_blocks": [], "embedded_json": [],
        "table_info": {"snippet": "", "full_container_len": 0, "row_count": 0, "ordered_books": []},
        "odds_numbers": 0,
    }
    try:
        r = fetch(url)
        markup = r["html"]
        text = strip_tags(markup)
        hrefs = []
        for h in re.findall(r'href=["\'](/[^"\']+)["\']', markup):
            h = html_lib.unescape(h)
            if (slug in h or "?" in h or "market" in h or "over" in h) and h not in hrefs:
                hrefs.append(h)
        ld_blocks = extract_ld_json_blocks(markup)
        emb = embedded_json(markup)
        hooks = analyze_market_hooks(markup)
        tabs_seen = [t for t, h in hooks.items() if h.get("matched_in_html")]
        table_info = extract_bookmaker_table_info(markup, max_len=1500)
        info.update({
            "via": r["via"], "status": r["status"], "seconds": r.get("seconds"),
            "error": r["error"], "books": books_in(markup),
            "last_movement": (re.search(r"Last odds movement[^.<]{0,40}", text) or [None])[0],
            "kickoff_text": re.findall(r"(?:Today|Tomorrow|\d{1,2}\s\w{3})\s+\d{1,2}:\d{2}", text)[:4],
            "datetime_attrs": re.findall(r'datetime=["\']([^"\']+)["\']', markup)[:5],
            "market_tabs_seen": tabs_seen,
            "market_hooks": hooks,
            "related_hrefs": hrefs[:30],
            "ld_json_blocks": ld_blocks,
            "embedded_json": [{k: v for k, v in e.items() if k != "body"} for e in emb],
            "table_info": table_info,
            "odds_numbers": len(ODDS_NUM_RE.findall(text)),
        })
        name = f"fixture_{region}_{slug}"
        save_text(OUT / "sba" / f"{name}.html", markup)
        save_text(OUT / "sba" / f"{name}_table_snippet.html", table_info["snippet"])
        for i, e in enumerate(emb):
            if e["has_book_names"] or e["bytes"] > 5000:
                save_text(OUT / "sba" / f"{name}_embedded{i + 1}.txt", e["body"][:400_000])
    except Exception as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
    return info


def sba_part(report):
    today = datetime.now(timezone.utc).date()
    part = {"today_utc": today.isoformat(), "region_pages": {}, "league_pages": [], "fixture_pages": []}
    report["sba"] = part
    for region in SBA_REGIONS:
        part["region_pages"][region] = analyze_list_page(f"{SBA_BASE}/{region}", f"region_{region}", today)
        print(
            f"   sba region {region}: {part['region_pages'][region]['status']} "
            f"fixtures={part['region_pages'][region]['fixture_count']}",
            flush=True,
        )
        time.sleep(POLITE_SLEEP_S)
    for region, league in SBA_LEAGUES:
        info = analyze_list_page(f"{SBA_BASE}/{region}/leagues/{league}", f"league_{region}_{league}", today)
        part["league_pages"].append(info)
        print(f"   sba league {region}/{league}: {info['status']} fixtures={info['fixture_count']}", flush=True)
        time.sleep(POLITE_SLEEP_S)
    for region in SBA_DETAIL_REGIONS:
        fixtures = part["region_pages"][region]["fixtures"]
        upcoming = [f for f in fixtures if f["date"] >= today.isoformat()] or fixtures
        for fx in upcoming[:FIXTURES_PER_REGION]:
            info = analyze_fixture_page(region, fx)
            part["fixture_pages"].append(info)
            print(f"   sba fixture {region}/{fx['slug']}: {info['status']} books={info['books']}", flush=True)
            time.sleep(POLITE_SLEEP_S)


# ---------------------------------------------------------------- Oddspedia
def build_odds_url(base_url, geo, popular_flag, page_num, start_iso, end_iso):
    parts = urlparse(base_url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    overrides = {
        "geoCode": geo,
        "bookmakerGeoCode": geo,
        "startDate": start_iso,
        "endDate": end_iso,
        "perPage": str(PER_PAGE),
        "popularLeaguesOnly": str(popular_flag),
        "page": str(page_num),
    }
    out, seen = [], set()
    for k, v in pairs:
        if k in overrides:
            out.append((k, overrides[k]))
            seen.add(k)
        else:
            out.append((k, v))
    for k, val in overrides.items():
        if k not in seen:
            out.append((k, val))
    return urlunparse(parts._replace(query=urlencode(out)))


def is_match_object(obj):
    if not isinstance(obj, dict):
        return False
    keys_low = {str(k).lower() for k in obj.keys()}
    has_home = any(h in keys_low for h in ("home", "home_team", "hometeam", "team1", "home_name", "ht"))
    has_away = any(a in keys_low for a in ("away", "away_team", "awayteam", "team2", "away_name", "at"))
    has_odds = any(o in keys_low for o in ("odds", "odd", "markets", "max_odds", "bookmakers", "offers", "match_id", "id"))
    return (has_home and has_away) or ("home_team" in keys_low and has_odds) or ("away_team" in keys_low and has_odds)


def find_match_list(obj, depth=0):
    if depth > 8:
        return []
    if isinstance(obj, list):
        if obj and any(is_match_object(x) for x in obj[:10]):
            return [x for x in obj if isinstance(x, dict)]
        best = []
        for x in obj[:50]:
            sub = find_match_list(x, depth + 1)
            if len(sub) > len(best):
                best = sub
        return best
    if isinstance(obj, dict):
        priority_keys = sorted(
            obj.keys(),
            key=lambda k: 0 if any(w in str(k).lower() for w in ("match", "event", "fixture", "data", "items")) else 1,
        )
        best = []
        for k in priority_keys:
            sub = find_match_list(obj[k], depth + 1)
            if len(sub) > len(best):
                best = sub
        return best
    return []


def collect_books_and_odd_names(obj, book_counts, odd_names, idmap, depth=0):
    if depth > 14:
        return
    if isinstance(obj, dict):
        if "odd_name" in obj and isinstance(obj["odd_name"], str):
            odd_names[obj["odd_name"]] += 1
        for k, v in obj.items():
            if str(k).lower() == "link":
                continue
            lk = str(k).lower()
            if "bookmaker" in lk or "bookie" in lk or lk in ("bid", "bookmaker_id", "bookie_id"):
                if isinstance(v, str):
                    mapped = idmap.get(v, v)
                    book_counts[mapped] += 1
                elif isinstance(v, (int, float)) and not isinstance(v, bool):
                    b_id = str(int(v))
                    book_counts[idmap.get(b_id, f"id:{b_id}")] += 1
                elif isinstance(v, dict):
                    for nk in ("name", "bookmaker_name", "title", "slug"):
                        if isinstance(v.get(nk), str):
                            book_counts[v[nk]] += 1
                            break
            collect_books_and_odd_names(v, book_counts, odd_names, idmap, depth + 1)
    elif isinstance(obj, list):
        for x in obj:
            collect_books_and_odd_names(x, book_counts, odd_names, idmap, depth + 1)


def build_idmap(data):
    idmap = {}

    def walk(o, depth=0):
        if depth > 8:
            return
        if isinstance(o, dict):
            if "id" in o:
                for nk in ("name", "bookmaker_name", "title"):
                    if isinstance(o.get(nk), str):
                        idmap[str(o["id"])] = o[nk]
                        break
            for k, v in o.items():
                if str(k).lower() != "link":
                    walk(v, depth + 1)
        elif isinstance(o, list):
            for x in o:
                walk(x, depth + 1)

    walk(scrub_links(data))
    return idmap


def extract_odd_value_bookie_bid_paths(obj, prefix="", found=None, depth=0):
    if found is None:
        found = {}
    if depth > 8:
        return found
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() == "link":
                continue
            p = f"{prefix}.{k}" if prefix else str(k)
            kl = str(k).lower()
            if kl in ("value", "odd", "odds", "price", "bookie", "bookmaker", "bookmaker_id", "bid", "odd_name"):
                found.setdefault(kl, [])
                if p not in found[kl] and len(found[kl]) < 5:
                    found[kl].append(p)
            extract_odd_value_bookie_bid_paths(v, p, found, depth + 1)
    elif isinstance(obj, list):
        for x in obj[:3]:
            extract_odd_value_bookie_bid_paths(x, f"{prefix}[]", found, depth + 1)
    return found


def analyze_matches_payload(matches, idmap):
    book_freq = Counter()
    odd_names = Counter()
    for m in matches:
        collect_books_and_odd_names(scrub_links(m), book_freq, odd_names, idmap)
    present_names_lower = {k.lower() for k in book_freq.keys()}
    targets_found = {}
    for tb in TARGET_BOOKS_CHECK:
        pat = BOOKS.get(tb, rf"\b{re.escape(tb)}\b")
        matched = any(re.search(pat, k, re.I) for k in book_freq.keys()) or (tb.lower() in present_names_lower)
        targets_found[tb] = matched
    sample_clean = scrub_links(matches[0]) if matches else {}
    structure = {
        "match_keys": sorted(sample_clean.keys())[:45] if isinstance(sample_clean, dict) else [],
        "odd_names_top": dict(odd_names.most_common(25)),
        "field_paths": extract_odd_value_bookie_bid_paths(sample_clean),
        "sample_match": json.dumps(sample_clean, ensure_ascii=False)[:1800] if sample_clean else "",
    }
    return {
        "match_count": len(matches),
        "book_frequency": dict(book_freq.most_common(40)),
        "target_books_present": targets_found,
        "structure": structure,
    }


def js_fetch(page, url):
    try:
        r = page.evaluate(
            "async (u) => { const r = await fetch(u, {credentials: 'include'});"
            " const t = await r.text(); return {status: r.status, text: t}; }",
            url,
        )
        return r["status"], r["text"]
    except Exception as exc:
        try:
            r = page.context.request.get(url, timeout=30000)
            return r.status, r.text()
        except Exception as exc2:
            return None, f"{type(exc).__name__}: {exc}; fallback {type(exc2).__name__}: {exc2}"


def oddspedia_part(report):
    part = {
        "pages": [],
        "odds_url": None,
        "odds_params": None,
        "window_utc": {},
        "geo_combos": {},
        "calls_seen": [],
        "cookie_reuse": {"immediate": None, "after_5m": None},
        "log": [],
    }
    report["oddspedia"] = part
    try:
        from scrapling.fetchers import StealthySession
    except Exception as exc:
        part["error"] = f"scrapling import failed: {exc}"
        return

    now_dt = datetime.now(timezone.utc)
    end_dt = now_dt + timedelta(hours=48)
    start_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    end_iso = end_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    part["window_utc"] = {"start": start_iso, "end": end_iso}

    state = {"seen": [], "cookies": [], "ua": None}

    def setup(page):
        def on_response(resp):
            try:
                if "/api/v1/" in resp.url:
                    ctype = (resp.headers or {}).get("content-type", "")
                    body = resp.text() if "json" in ctype.lower() else ""
                    state["seen"].append({"url": resp.url, "status": resp.status, "body": body[:3_000_000]})
            except Exception:
                pass
        page.on("response", on_response)
        return page

    def action(page):
        log = part["log"]
        try:
            for name in ("Accept all", "Accept", "I agree", "Agree"):
                try:
                    page.get_by_role("button", name=re.compile(rf"^\s*{re.escape(name)}\s*$", re.I)).first.click(timeout=1500)
                    log.append(f"consent clicked '{name}'")
                    break
                except Exception:
                    continue
            for _ in range(10):
                page.wait_for_timeout(1500)
                if any(ODDS_ENDPOINT in s["url"] for s in state["seen"]):
                    break
            for _ in range(3):
                try:
                    page.mouse.wheel(0, 2000)
                    page.wait_for_timeout(600)
                except Exception:
                    break

            idmap = {}
            for s in state["seen"]:
                if "getBookmakers" in s["url"] and s["body"]:
                    try:
                        idmap.update(build_idmap(json.loads(s["body"])))
                    except Exception:
                        pass
            part["idmap_size"] = len(idmap)

            base = next((s for s in state["seen"] if ODDS_ENDPOINT in s["url"] and s["body"]), None)
            if not base:
                log.append(f"{ODDS_ENDPOINT} not seen on /odds")
                return page

            part["odds_url"] = base["url"]
            part["odds_params"] = dict(parse_qsl(urlparse(base["url"]).query, keep_blank_values=True))
            save_text(OUT / "oddspedia" / "odds_call_url.txt", base["url"])

            for geo in GEOS:
                for pop in POPULAR_FLAGS:
                    combo_key = f"{geo}_pop{pop}"
                    combo_records = []
                    agg_matches = []
                    for page_num in range(1, MAX_PAGES_PER_COMBO + 1):
                        req_url = build_odds_url(base["url"], geo, pop, page_num, start_iso, end_iso)
                        status, text = js_fetch(page, req_url)
                        page_matches = []
                        parse_err = None
                        try:
                            parsed = json.loads(text)
                            page_matches = find_match_list(scrub_links(parsed))
                        except Exception as exc:
                            parse_err = f"{type(exc).__name__}: {exc}"
                        combo_records.append({
                            "page": page_num,
                            "status": status,
                            "bytes": len(text or ""),
                            "page_matches": len(page_matches),
                            "error": parse_err,
                        })
                        agg_matches.extend(page_matches)
                        save_text(
                            OUT / "oddspedia" / f"odds_{geo}_pop{pop}_p{page_num}.json",
                            json.dumps(scrub_links(json.loads(text)), ensure_ascii=False) if not parse_err else to_text(text),
                        )
                        page.wait_for_timeout(600)
                        if parse_err or len(page_matches) < PER_PAGE:
                            break

                    summary = analyze_matches_payload(agg_matches, idmap)
                    summary["pages_fetched"] = combo_records
                    part["geo_combos"][combo_key] = summary
                    print(
                        f"   oddspedia {combo_key}: matches={summary['match_count']} "
                        f"pages={len(combo_records)}",
                        flush=True,
                    )

            try:
                state["cookies"] = page.context.cookies()
                state["ua"] = page.evaluate("navigator.userAgent")
            except Exception as exc:
                log.append(f"cookie capture failed: {type(exc).__name__}")
        except Exception as exc:
            log.append(f"action error: {type(exc).__name__}: {exc}")
        return page

    try:
        session_cm = StealthySession(headless=True, record_requests=True, solve_cloudflare=True)
    except Exception:
        session_cm = StealthySession(headless=True, solve_cloudflare=True)

    with session_cm as session:
        t0 = time.time()
        entry = {"url": ODDSPEDIA_ODDS_URL}
        try:
            kwargs = dict(network_idle=True, timeout=BROWSER_TIMEOUT_MS, wait=2000, page_action=action)
            try:
                page = session.fetch(ODDSPEDIA_ODDS_URL, page_setup=setup, **kwargs)
            except TypeError:
                page = session.fetch(ODDSPEDIA_ODDS_URL, **kwargs)
            entry["status"] = getattr(page, "status", None)
        except Exception as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
            entry["trace"] = traceback.format_exc()[-800:]
        entry["seconds"] = round(time.time() - t0, 1)
        part["pages"].append(entry)

    part["calls_seen"] = sorted({urlparse(s["url"]).path.rsplit("/", 1)[-1] for s in state["seen"]})

    def run_plain_cookie_check():
        t_start = time.time()
        if not part.get("odds_url") or not state.get("cookies"):
            return {"status": None, "seconds": 0.0, "error": "missing odds_url or browser cookies"}
        try:
            from scrapling.fetchers import Fetcher
            test_url = build_odds_url(part["odds_url"], "UG", 0, 1, start_iso, end_iso)
            cookies = {c["name"]: c["value"] for c in state["cookies"]}
            headers = {"User-Agent": state["ua"]} if state.get("ua") else {}
            r = Fetcher.get(test_url, cookies=cookies, headers=headers, impersonate="chrome", timeout=HTTP_TIMEOUT_S)
            body = to_text(getattr(r, "body", b""))
            return {
                "status": getattr(r, "status", None),
                "seconds": round(time.time() - t_start, 2),
                "bytes": len(body),
                "json": body.lstrip()[:1] in ("{", "["),
                "error": None,
            }
        except Exception as exc:
            return {
                "status": None,
                "seconds": round(time.time() - t_start, 2),
                "error": f"{type(exc).__name__}: {exc}",
            }

    part["cookie_reuse"]["immediate"] = run_plain_cookie_check()
    print(f"   oddspedia cookie reuse immediate: {part['cookie_reuse']['immediate']}", flush=True)
    time.sleep(COOKIE_WAIT_S)
    part["cookie_reuse"]["after_5m"] = run_plain_cookie_check()
    print(f"   oddspedia cookie reuse after 5m: {part['cookie_reuse']['after_5m']}", flush=True)


# ---------------------------------------------------------------- report helpers
def extract_sports_event(ld_blocks):
    for blk in ld_blocks or []:
        parsed = blk.get("parsed")
        if isinstance(parsed, dict) and parsed.get("@type") == "SportsEvent":
            return parsed
        if isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, dict) and item.get("@type") == "SportsEvent":
                    return item
    return None


def format_offer_line(offer):
    name = str(offer.get("name", ""))
    bookie = ""
    offered_by = offer.get("offeredBy")
    if isinstance(offered_by, dict):
        bookie = str(offered_by.get("name", ""))
    # Parse e.g. "1X2 Full Time - Chelsea Win - 1.65 Odds" -> "Home 1.65 Betika"
    parts = [p.strip() for p in name.split(" - ")]
    outcome_label = parts[1] if len(parts) >= 2 else name
    odds_val = ""
    for p in parts:
        m = re.search(r"(\d+(?:\.\d+)?)\s*Odds", p, re.I)
        if m:
            odds_val = m.group(1)
            break
    low_out = outcome_label.lower()
    if "draw" in low_out:
        short_side = "Draw"
    elif len(parts) >= 2:
        short_side = outcome_label
    else:
        short_side = name
    return f"{short_side} {odds_val} {bookie}".strip()


def render_md(report):
    head_lines = ["# Probe round 3.1", "", f"Run at {utcnow()} UTC", ""]

    # 1. Oddspedia FIRST
    op_lines = []
    op = report.get("oddspedia")
    if op:
        op_lines += ["## 1. Oddspedia", ""]
        if op.get("error"):
            op_lines.append(f"ERROR: {op['error']}")
        win = op.get("window_utc") or {}
        op_lines.append(
            f"- odds call captured: **{bool(op.get('odds_url'))}**; window UTC: {win.get('start')} -> {win.get('end')}; calls seen: {op.get('calls_seen')}"
        )
        if op.get("odds_url"):
            op_lines.append(f"- FULL URL: `{op['odds_url']}`")
        op_lines += [
            "", "| geo_pop | matches | pages | top bookmakers (count) | target books present |",
            "|---|---|---|---|---|",
        ]
        for combo_key, g in (op.get("geo_combos") or {}).items():
            bf = g.get("book_frequency") or {}
            top_b = ", ".join(f"{k}:{v}" for k, v in list(bf.items())[:10]) or "-"
            tbp = g.get("target_books_present") or {}
            found_targets = ", ".join(k for k, v in tbp.items() if v) or "-"
            op_lines.append(
                f"| {combo_key} | {g.get('match_count', 0)} | {len(g.get('pages_fetched') or [])} | {top_b} | {found_targets} |"
            )

        struct_shown = False
        for combo_key, g in (op.get("geo_combos") or {}).items():
            st = g.get("structure") or {}
            if st.get("match_keys") or st.get("odd_names_top"):
                op_lines += [
                    "", f"### Match object structure ({combo_key})",
                    f"- keys: `{st.get('match_keys')}`",
                    f"- odd_name values: `{st.get('odd_names_top')}`",
                    f"- field paths (value/bookie/bid): `{st.get('field_paths')}`",
                ]
                if st.get("sample_match"):
                    op_lines += ["```json", st["sample_match"][:1200], "```"]
                struct_shown = True
                break
        if not struct_shown:
            op_lines.append("- No match object structure extracted.")

        cr = op.get("cookie_reuse") or {}
        op_lines += [
            "",
            f"- cookie reuse immediate: `{cr.get('immediate')}`",
            f"- cookie reuse after 5m: `{cr.get('after_5m')}`",
            f"- browser attempts: `{op.get('pages')}`",
            f"- log: `{op.get('log')}`",
            "",
        ]

    # 2. SureBetAfrica tables SECOND
    sba_table_lines = []
    # 3. Bookmaker table HTML snippets THIRD
    sba_snippet_lines = []
    # 4. ld+json SportsEvent LAST (truncated first if needed)
    sba_ld_lines = []

    sba = report.get("sba")
    if sba:
        sba_table_lines += [
            f"## 2. SureBetAfrica (today UTC {sba['today_utc']})", "",
            "| page | via | status | fixtures | dates | stale? | books | today times |",
            "|---|---|---|---|---|---|---|---|",
        ]
        rows = list(sba["region_pages"].values()) + sba["league_pages"]
        for p in rows:
            d = p["dates"]
            sba_table_lines.append("| {l} | {v} | {s} | {n} | {a}..{b} | {st} | {bk} | {tt} |".format(
                l=p["label"], v=p["via"], s=p["status"], n=p["fixture_count"], a=d["min"], b=d["max"],
                st=d["stale"], bk=", ".join(p["books"]) or "-", tt=len(p["today_times"]),
            ))
        sba_table_lines += [
            "", "### Fixture pages", "",
            "| region | fixture | status | books | allowlisted | last movement | tabs |",
            "|---|---|---|---|---|---|---|",
        ]
        for f in sba["fixture_pages"]:
            allow = [b for b in f["books"] if b in ALLOWLIST]
            sba_table_lines.append("| {r} | {sl} {d} | {s} | {bk} | {al} | {lm} | {tb} |".format(
                r=f["region"], sl=f["slug"], d=f["date"], s=f["status"],
                bk=", ".join(f["books"]) or "-", al=", ".join(allow) or "-",
                lm=f["last_movement"] or "-", tb=", ".join(f["market_tabs_seen"]) or "-",
            ))

        sba_table_lines += ["", "### Market tab hooks (Over/Under, GG/NG, Double Chance)", ""]
        for f in sba["fixture_pages"]:
            hooks = f.get("market_hooks") or {}
            summary_parts = []
            for mkt, hinfo in hooks.items():
                h_str = "; ".join(hinfo.get("sample_hooks") or []) or "no tag attrs matched"
                summary_parts.append(f"{mkt} [seen={hinfo.get('matched_in_html')}]: {h_str}")
            sba_table_lines.append(f"- **{f['region']} / {f['slug']}**: " + " | ".join(summary_parts))

        for p in rows:
            if p.get("error"):
                sba_table_lines.append(f"- ERROR {p['label']}: {p['error']}")
        sba_table_lines.append("")

        # 3. Bookmaker table HTML snippets (1 per region: Kenya, Nigeria, Ghana)
        sba_snippet_lines += ["## 3. Bookmaker Table HTML (1 fixture per region, ~1500 chars)", ""]
        shown_regions = set()
        for f in sba["fixture_pages"]:
            reg = f["region"]
            if reg in shown_regions:
                continue
            shown_regions.add(reg)
            tinfo = f.get("table_info") or {}
            sba_snippet_lines += [
                f"**{reg.upper()} — {f['slug']} ({f['date']})**",
                f"- row count: **{tinfo.get('row_count', 0)}** | full container len: {tinfo.get('full_container_len', 0)} chars",
                f"- bookmaker names in order: `{tinfo.get('ordered_books', [])}`",
                "```html",
                (tinfo.get("snippet") or "")[:1500],
                "```",
                "",
            ]

        # 4. ld+json SportsEvent (skip Organization; full SportsEvent for 1 fixture per region; summary for others)
        sba_ld_lines += ["## 4. ld+json SportsEvent (1 full per region, offers summary for others)", ""]
        full_ld_regions = set()
        for f in sba["fixture_pages"]:
            reg = f["region"]
            ev = extract_sports_event(f.get("ld_json_blocks"))
            if reg not in full_ld_regions:
                full_ld_regions.add(reg)
                sba_ld_lines.append(f"**[FULL] {reg} / {f['slug']} ({f['date']})**")
                if ev:
                    sba_ld_lines += ["```json", json.dumps(ev, indent=2, ensure_ascii=False), "```", ""]
                else:
                    sba_ld_lines += ["- No SportsEvent ld+json found.", ""]
            else:
                sba_ld_lines.append(f"**{reg} / {f['slug']} ({f['date']})**")
                if ev:
                    sba_ld_lines.append(f"- startDate: `{ev.get('startDate')}`")
                    offers = ev.get("offers") or []
                    if offers:
                        for off in offers:
                            if isinstance(off, dict):
                                sba_ld_lines.append(f"  - {format_offer_line(off)}")
                    else:
                        sba_ld_lines.append("  - no offers")
                else:
                    sba_ld_lines.append("- No SportsEvent ld+json found.")
                sba_ld_lines.append("")

    err_lines = []
    if report.get("errors"):
        err_lines += ["## Errors", ""] + [f"- {e}" for e in report["errors"]] + [""]

    # Assemble priority sections (never truncated) + ld+json section (truncated first if needed)
    priority_text = "\n".join(head_lines + op_lines + sba_table_lines + sba_snippet_lines + err_lines)
    ld_text = "\n".join(sba_ld_lines)

    priority_bytes = len(priority_text.encode("utf-8"))
    remaining_budget = REPORT_BYTE_BUDGET - priority_bytes

    if remaining_budget <= 200:
        final_md = priority_text + "\n_(ld+json section omitted to keep report.md under 20 KB; see report.json)_\n"
    elif len(ld_text.encode("utf-8")) > remaining_budget:
        # Truncate ld+json safely on character boundary
        encoded_ld = ld_text.encode("utf-8")[: max(0, remaining_budget - 120)]
        trimmed_ld = encoded_ld.decode("utf-8", "ignore")
        final_md = priority_text + trimmed_ld + "\n\n_(ld+json truncated to keep report.md under 20 KB; see report.json)_\n"
    else:
        final_md = priority_text + ld_text

    return final_md


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    report = {"started": utcnow(), "errors": []}
    run_all = "all" in PARTS
    if run_all or "sba" in PARTS:
        print("== SureBetAfrica", flush=True)
        try:
            sba_part(report)
        except Exception as exc:
            report["errors"].append(f"sba: {type(exc).__name__}: {exc}\n{traceback.format_exc()[-800:]}")
    if run_all or "oddspedia" in PARTS:
        print("== Oddspedia", flush=True)
        try:
            oddspedia_part(report)
        except Exception as exc:
            report["errors"].append(f"oddspedia: {type(exc).__name__}: {exc}\n{traceback.format_exc()[-800:]}")
    report["finished"] = utcnow()
    (OUT / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    md = render_md(report)
    (OUT / "report.md").write_text(md)
    print("\n" + md)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
