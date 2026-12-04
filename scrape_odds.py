#!/usr/bin/env python3
"""
scrape_odds.py - SureBetAfrica -> Cloudflare D1 (database: odds-feed)

What it does each run:
  1. Reads the Kenya, Nigeria and Ghana pages (plus the league pages they list)
     to find football matches kicking off from now until the end of the configured
     window (Kampala time).
  2. Opens each match page in every region and reads the 1X2 and secondary market tables.
  3. Keeps only the allowlisted bookmakers and ONE row per (match, bookmaker)
     (and per (match, bookmaker, market, line)). If two regions list the same
     bookmaker, the more complete row wins, then kenya > nigeria > ghana.
  4. Uploads any new team logos to Cloudinary (once per team, remembered in D1).
  5. Writes matches/odds/market_odds to D1, removes odds that disappeared, and
     deletes everything that kicked off more than 2 days ago.

Environment variables (GitHub secrets):
  CF_API_TOKEN, CF_ACCOUNT_ID, D1_DATABASE_ID   -> D1 access
  CLOUDINARY_URL                                -> team logo uploads
Optional:
  DRY_RUN=1   scrape and print only, write nothing (also automatic if D1 secrets are missing)
  WINDOW_DAYS=4 (default 4)
  MAX_LEAGUE_PAGES=24 (default 24)
  MAX_MATCHES=80 (default 80)
  MAX_RUN_SECONDS=1500 (default 1500)
"""
from collections import Counter
import io
import json
import os
import re
import sys
import time
import html as html_lib
from datetime import datetime, timedelta, timezone

import requests

BASE = "https://www.surebetafrica.com"
REGIONS = ["kenya", "nigeria", "ghana"]
REGION_PRIORITY = {r: i for i, r in enumerate(REGIONS)}

EAT = timedelta(hours=3)          # Kampala = UTC+3
WINDOW_DAYS = int(os.environ.get("WINDOW_DAYS", "4"))
MAX_LEAGUE_PAGES = int(os.environ.get("MAX_LEAGUE_PAGES", "24"))  # extra league pages to read per run
MAX_MATCHES = int(os.environ.get("MAX_MATCHES", "80"))            # matches to scrape per run
MAX_RUN_SECONDS = int(os.environ.get("MAX_RUN_SECONDS", "1500"))  # max runtime before stopping match loop
MAX_LOGO_UPLOADS = 60             # new team logos per run
SLEEP_S = 0.8                     # pause between requests to SureBetAfrica
TIMEOUT_S = 30
MIN_SUM, MAX_SUM = 0.90, 1.60     # sanity range for 1/h + 1/d + 1/a on a full row
UA = ("Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Mobile Safari/537.36")

# canonical name, text to look for in the logo alt / file name (letters and digits only)
BOOK_KEYS = [
    ("Betika", "betika"), ("SportPesa", "sportpesa"), ("BetPawa", "betpawa"),
    ("22Bet", "22bet"), ("Odibets", "odibet"), ("Mozzart", "mozzart"),
    ("1xBet", "1xbet"), ("MSport", "msport"), ("Melbet", "melbet"),
    ("SportyBet", "sporty"), ("BetWay", "betway"), ("Bet9ja", "bet9ja"),
    ("BetKing", "betking"), ("Stake", "stake"),
]
# headers that mean the table is NOT the 1X2 market
BAD_HEADERS = {"1X", "X2", "12", "OVER", "UNDER", "GG", "NG", "YES", "NO"}

MARKET_KEYS = [
    ("ou", 1.5),
    ("ou", 2.5),
    ("ou", 3.5),
    ("ou", 4.5),
    ("btts", 0),
    ("dc", 0),
]


def log(*args):
    print(*args, flush=True)


# ------------------------------------------------------------------ time
NOW = datetime.now(timezone.utc)
RUN_TS = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
_eat_now = NOW + EAT
END_WINDOW = (datetime(_eat_now.year, _eat_now.month, _eat_now.day, tzinfo=timezone.utc)
              + timedelta(days=WINDOW_DAYS + 1, seconds=-1) - EAT)


def norm_utc(value):
    m = re.match(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})", value or "")
    return m.group(1) + "Z" if m else None


def in_window(kickoff):
    if not kickoff:
        return True  # unknown for now, re-checked once the match page is read
    k = datetime.strptime(kickoff, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return NOW < k <= END_WINDOW


# ------------------------------------------------------------------ http
def to_text(value):
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


def page_html(page):
    value = getattr(page, "html_content", None)
    return to_text(value) if value else to_text(getattr(page, "body", b""))


def http_get(url):
    """Returns (page, status). page is None if every attempt failed."""
    from scrapling.fetchers import Fetcher
    last = None
    for _ in range(2):
        try:
            try:
                page = Fetcher.get(url, stealthy_headers=True, impersonate="chrome", timeout=TIMEOUT_S)
            except Exception:
                page = Fetcher.get(url, timeout=TIMEOUT_S)
            status = getattr(page, "status", None)
            if status in (200, 404):
                return page, status
            last = status
        except Exception as exc:
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(2)
    return None, last


def strip_tags(markup):
    markup = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", markup)
    markup = re.sub(r"(?s)<[^>]+>", " ", markup)
    return re.sub(r"\s+", " ", html_lib.unescape(markup)).strip()


# ------------------------------------------------------------------ list pages
CARD_RE = re.compile(
    r'<a\s[^>]*?href=["\'](/(kenya|nigeria|ghana)/leagues/([a-z0-9-]+)/(\d{4}-\d{2}-\d{2})/([a-z0-9-]+))["\'][^>]*>',
    re.I,
)


def team_imgs(chunk):
    out = []
    for tag in re.findall(r"<img[^>]*>", chunk, re.I):
        sm = re.search(r'src=["\'](/images/teams/([^"\']+))["\']', tag)
        if not sm:
            continue
        am = re.search(r'alt=["\']([^"\']*)["\']', tag)
        parts = sm.group(2).split("/")
        stem = parts[-1].rsplit(".", 1)[0]
        code = f"{parts[0]}-{stem}" if len(parts) > 1 else stem
        out.append({"code": code, "name": html_lib.unescape(am.group(1)).strip() if am else "", "src": sm.group(1)})
    return out


def parse_cards(markup):
    """Match cards on a region or league page, keyed by match path."""
    cards = {}
    hits = list(CARD_RE.finditer(markup))
    for i, m in enumerate(hits):
        path = m.group(1)
        if path in cards:
            continue
        end = hits[i + 1].start() if i + 1 < len(hits) else len(markup)
        chunk = markup[m.start():min(end, m.start() + 8000)]
        t = re.search(r'data-utc-time=["\']([^"\']+)["\']', chunk)
        lg = re.search(r"<span[^>]*\btruncate\b[^>]*>([^<]+)</span>", chunk)
        cards[path] = {
            "path": path, "region": m.group(2).lower(), "league_slug": m.group(3),
            "date": m.group(4), "slug": m.group(5),
            "kickoff": norm_utc(t.group(1)) if t else None,
            "league": html_lib.unescape(lg.group(1)).strip() if lg else None,
            "teams": team_imgs(chunk)[:2],
        }
    return cards


def merge_cards(matches, cards):
    for c in cards.values():
        mid = f"{c['date']}_{c['slug']}"
        m = matches.setdefault(mid, {
            "id": mid, "date": c["date"], "slug": c["slug"], "league_slug": c["league_slug"],
            "league": None, "kickoff": None, "teams": [], "paths": {},
        })
        m["paths"].setdefault(c["region"], c["path"])
        m["league"] = m["league"] or c["league"]
        m["kickoff"] = m["kickoff"] or c["kickoff"]
        if len(c["teams"]) == 2 and len(m["teams"]) < 2:
            m["teams"] = c["teams"]


def ld_event(markup):
    for m in re.finditer(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', markup, re.S | re.I):
        try:
            data = json.loads(m.group(1).strip())
        except Exception:
            continue
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, dict) and item.get("@type") == "SportsEvent":
                return item
    return None


# ------------------------------------------------------------------ match page
def normalize_book(alt, src):
    clean = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").lower())
    stem = (src or "").rsplit("/", 1)[-1].split(".")[0]
    for name, key in BOOK_KEYS:
        if key in clean(alt) or key in clean(stem):
            return name
    return None


def to_price(text):
    m = re.search(r"\d+(?:\.\d+)?", text or "")
    if not m:
        return None
    value = float(m.group(0))
    return value if 1.01 <= value <= 1000 else None


def _record_unknown(unknown_books, raw_alt):
    if unknown_books is not None:
        label = (raw_alt or "").strip() or "<empty>"
        unknown_books[label] += 1


def parse_1x2(markup, unknown_books=None):
    """Returns (rows, note). rows = [{'bookmaker', 'name_raw', 'h', 'd', 'a'}] or None on failure."""
    pm = re.search(r'<div[^>]*\bid=["\']pills-1["\'][^>]*>', markup, re.I)
    if not pm:
        return None, "no 1X2 panel (pills-1)"
    start = pm.end()
    t0 = markup.find("<table", start)
    if t0 < 0:
        return None, "no table in 1X2 panel"
    nxt = re.search(r'\bid=["\']pills-\d+["\']', markup[start:])
    if nxt and start + nxt.start() < t0:
        return None, "1X2 panel has no table"
    t1 = markup.find("</table>", t0)
    table = markup[t0:t1 if t1 > 0 else len(markup)]

    headers = {strip_tags(h).upper() for h in re.findall(r"<th[^>]*>(.*?)</th>", table, re.S)}
    if headers & BAD_HEADERS:
        return None, f"table is not 1X2 (headers {sorted(headers)})"

    rows, skipped = [], 0
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.S):
        img = re.search(r"<img[^>]*>", row, re.I)
        if not img:
            continue
        alt = re.search(r'alt=["\']([^"\']*)["\']', img.group(0))
        src = re.search(r'src=["\']([^"\']*)["\']', img.group(0))
        alt = html_lib.unescape(alt.group(1)) if alt else ""
        book = normalize_book(alt, src.group(1) if src else "")
        if not book:
            _record_unknown(unknown_books, alt)
            skipped += 1
            continue
        cells = re.findall(r"<td([^>]*)>(.*?)</td>", row, re.S)
        prices = [to_price(strip_tags(inner)) for attrs, inner in cells[1:] if "text-right" in attrs][:3]
        while len(prices) < 3:
            prices.append(None)
        if all(p is None for p in prices):
            continue
        if None not in prices:
            total = sum(1 / p for p in prices)
            if not (MIN_SUM <= total <= MAX_SUM):
                skipped += 1
                continue
        rows.append({"bookmaker": book, "h": prices[0], "d": prices[1], "a": prices[2]})
    return rows, (f"{skipped} unknown/suspect rows skipped" if skipped else None)


def _match_key_from_label(text):
    norm = re.sub(r"\s+", " ", (text or "").strip().lower())
    if not norm:
        return None
    if norm in ("ou/1.5", "ou 1.5", "over/under 1.5", "o/u 1.5") or "over/under 1.5" in norm:
        return ("ou", 1.5)
    if norm in ("ou/2.5", "ou 2.5", "over/under 2.5", "o/u 2.5") or "over/under 2.5" in norm:
        return ("ou", 2.5)
    if norm in ("ou/3.5", "ou 3.5", "over/under 3.5", "o/u 3.5") or "over/under 3.5" in norm:
        return ("ou", 3.5)
    if norm in ("ou/4.5", "ou 4.5", "over/under 4.5", "o/u 4.5") or "over/under 4.5" in norm:
        return ("ou", 4.5)
    if norm in ("gg/ng", "btts", "both teams to score") or "both teams to score" in norm or "gg/ng" in norm:
        return ("btts", 0)
    if norm in ("dc", "double chance") or "double chance" in norm:
        return ("dc", 0)
    if norm in ("1x2", "full time result") or "1x2" in norm:
        return ("1x2", 0)
    return None


def _expected_headers(mkt_key):
    market, _ = mkt_key
    if market == "ou":
        return ["OVER", "UNDER"]
    if market == "btts":
        return ["YES", "NO"]
    if market == "dc":
        return ["1X", "12", "X2"]
    return None


def _valid_market_prices(mkt_key, prices):
    market, _ = mkt_key
    if market in ("ou", "btts"):
        p1, p2 = prices[0], prices[1]
        if p1 is None or p2 is None:
            return False
        return 0.95 <= (1.0 / p1) + (1.0 / p2) <= 1.35
    if market == "dc":
        p1, p2, p3 = prices[0], prices[1], prices[2]
        if p1 is None or p2 is None or p3 is None:
            return False
        return 1.85 <= (1.0 / p1) + (1.0 / p2) + (1.0 / p3) <= 2.60
    return False


def parse_markets(markup, unknown_books=None):
    """
    Parse Over/Under (1.5, 2.5, 3.5, 4.5), BTTS ('btts', 0), and Double Chance ('dc', 0).
    Returns dict mapping each market key in MARKET_KEYS to a list of row dicts,
    or None when the market's panel/table is missing or has mismatched headers.
    """
    import lxml.html

    result = {k: None for k in MARKET_KEYS}
    if not markup or not markup.strip():
        return result

    try:
        doc = lxml.html.fromstring(markup)
    except Exception:
        return result

    tab_labels = {}
    for btn in doc.xpath("//button[contains(@id, '-tab')]"):
        bid = (btn.get("id") or "").strip()
        m = re.match(r"^pills-([^-]+)-tab$", bid)
        if m:
            tab_labels[f"pills-{m.group(1)}"] = " ".join(btn.text_content().split())

    containers = doc.xpath("//*[@id='pills-tabContent']")
    if containers:
        panels = containers[0].xpath(".//*[starts-with(@id, 'pills-') and not(contains(@id, '-tab'))]")
    else:
        panels = doc.xpath("//*[starts-with(@id, 'pills-') and not(contains(@id, '-tab'))]")

    seen_panels = set()
    ordered_panels = []
    for p in panels:
        pid = (p.get("id") or "").strip()
        if pid and pid not in seen_panels:
            seen_panels.add(pid)
            ordered_panels.append((pid, p))

    for pid, panel in ordered_panels:
        tables = panel.xpath(".//table")
        intro_text = ""
        if tables:
            first_tbl = tables[0]
            pre_parts = []
            for node in panel.xpath(".//*"):
                if node is first_tbl:
                    break
                if node.tag in ("p", "div", "span", "small", "h1", "h2", "h3", "h4", "label"):
                    txt = " ".join(node.text_content().split())
                    if txt:
                        pre_parts.append(txt)
            intro_text = " ".join(pre_parts)
        else:
            intro_text = " ".join(panel.text_content().split())

        mkt_key = _match_key_from_label(tab_labels.get(pid, ""))
        if mkt_key is None:
            mkt_key = _match_key_from_label(intro_text)
        if mkt_key not in result:
            continue

        exp_headers = _expected_headers(mkt_key)
        if not tables:
            log(f"   market {mkt_key[0]} {mkt_key[1]} ({pid}): missing table")
            result[mkt_key] = None
            continue

        tbl = tables[0]
        raw_ths = [" ".join(th.text_content().split()).upper() for th in tbl.xpath(".//th")]
        non_empty_ths = [h for h in raw_ths if h]
        if non_empty_ths != exp_headers and not all(h in non_empty_ths for h in exp_headers):
            log(f"   market {mkt_key[0]} {mkt_key[1]} ({pid}): header mismatch {non_empty_ths} != {exp_headers}")
            result[mkt_key] = None
            continue

        n_cols = len(exp_headers)
        rows, skipped = [], 0
        for tr in tbl.xpath(".//tr"):
            imgs = tr.xpath(".//img")
            if not imgs:
                continue
            img = imgs[0]
            alt = html_lib.unescape(img.get("alt") or "")
            src = img.get("src") or ""
            book = normalize_book(alt, src)
            if not book:
                _record_unknown(unknown_books, alt)
                skipped += 1
                continue

            tds = tr.xpath(".//td")
            price_cells = [
                td for td in tds[1:]
                if "text-right" in (td.get("class") or "").split()
            ][:n_cols]
            prices = [to_price(" ".join(td.text_content().split())) for td in price_cells]
            while len(prices) < n_cols:
                prices.append(None)

            if not _valid_market_prices(mkt_key, prices):
                skipped += 1
                continue

            p1 = prices[0]
            p2 = prices[1]
            p3 = prices[2] if n_cols >= 3 else None
            rows.append({"bookmaker": book, "p1": p1, "p2": p2, "p3": p3})

        if skipped:
            log(f"   market {mkt_key[0]} {mkt_key[1]} ({pid}): {skipped} rows skipped")
        result[mkt_key] = rows

    return result


def completeness(row):
    return sum(1 for k in ("h", "d", "a") if row.get(k) is not None)


def market_completeness(row):
    return sum(1 for k in ("p1", "p2", "p3") if row.get(k) is not None)


def better(new, old):
    if old is None:
        return True
    if completeness(new) != completeness(old):
        return completeness(new) > completeness(old)
    return REGION_PRIORITY[new["region"]] < REGION_PRIORITY[old["region"]]


def better_market(new, old):
    if old is None:
        return True
    if market_completeness(new) != market_completeness(old):
        return market_completeness(new) > market_completeness(old)
    return REGION_PRIORITY[new["region"]] < REGION_PRIORITY[old["region"]]


# ------------------------------------------------------------------ Cloudinary logos
def upload_logo(code, src):
    url = BASE + src
    data = b""
    try:
        r = requests.get(url, headers={"User-Agent": UA, "Referer": BASE + "/"}, timeout=TIMEOUT_S)
        if r.status_code == 200 and r.headers.get("content-type", "").startswith("image"):
            data = r.content
    except Exception:
        pass
    if len(data) < 100:
        page, status = http_get(url)
        body = getattr(page, "body", b"") if page is not None and status == 200 else b""
        data = bytes(body) if body else b""
    if len(data) < 100:
        return None
    import cloudinary
    import cloudinary.uploader
    cloudinary.config(secure=True)  # reads CLOUDINARY_URL
    res = cloudinary.uploader.upload(io.BytesIO(data), public_id=f"teams/{code}",
                                     overwrite=True, resource_type="image")
    return res.get("secure_url")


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


# ------------------------------------------------------------------ main steps
def discover():
    matches, region_ok = {}, 0
    primary_by_league = {}
    extra_targets = []
    seen_targets = set()
    for region in REGIONS:
        page, status = http_get(f"{BASE}/{region}")
        time.sleep(SLEEP_S)
        if page is None or status != 200:
            log(f"   region {region}: failed ({status})")
            continue
        region_ok += 1
        cards = parse_cards(page_html(page))
        log(f"   region {region}: {len(cards)} cards")
        merge_cards(matches, cards)
        for c in cards.values():
            slug = c["league_slug"]
            key = (region, slug)
            if in_window(c["kickoff"]) and key not in seen_targets:
                seen_targets.add(key)
                if slug not in primary_by_league:
                    primary_by_league[slug] = key
                else:
                    extra_targets.append(key)
    league_targets = list(primary_by_league.values()) + extra_targets
    for region, league in league_targets[:MAX_LEAGUE_PAGES]:
        page, status = http_get(f"{BASE}/{region}/leagues/{league}")
        time.sleep(SLEEP_S)
        if page is None or status != 200:
            log(f"   league {region}/{league}: failed ({status})")
            continue
        cards = parse_cards(page_html(page))
        merge_cards(matches, cards)
        log(f"   league {region}/{league}: {len(cards)} cards")
    in_win = [m for m in matches.values() if in_window(m["kickoff"])]
    in_win.sort(key=lambda m: (m["kickoff"] is None, m["kickoff"] or "", m["id"]))
    if len(in_win) > MAX_MATCHES:
        log(f"capped: {len(in_win)} found in window, {MAX_MATCHES} scraped")
    return in_win[:MAX_MATCHES], region_ok


def scrape_match(m, unknown_books=None):
    """Fills m['odds'] and m['markets'] / m['markets_ok']. Returns number of pages read OK."""
    best, pages_ok = {}, 0
    best_markets = {}
    markets_ok = set()

    for region in REGIONS:
        path = m["paths"].get(region) or f"/{region}/leagues/{m['league_slug']}/{m['date']}/{m['slug']}"
        page, status = http_get(BASE + path)
        time.sleep(SLEEP_S)
        if page is None or status != 200:
            continue
        markup = page_html(page)
        rows, note = parse_1x2(markup, unknown_books=unknown_books)
        if rows is None:
            log(f"   {m['id']} [{region}]: {note}")
            continue
        pages_ok += 1
        if note:
            log(f"   {m['id']} [{region}]: {note}")
        if not m["kickoff"] or len(m["teams"]) < 2:
            ev = ld_event(markup) or {}
            m["kickoff"] = m["kickoff"] or norm_utc(ev.get("startDate"))
            m["ld_home"] = (ev.get("homeTeam") or {}).get("name")
            m["ld_away"] = (ev.get("awayTeam") or {}).get("name")
        for r in rows:
            r["region"] = region
            if better(r, best.get(r["bookmaker"])):
                best[r["bookmaker"]] = r

        try:
            parsed_mkts = parse_markets(markup, unknown_books=unknown_books)
            for mkt_key, mkt_rows in parsed_mkts.items():
                if mkt_rows is None:
                    continue
                markets_ok.add(mkt_key)
                per_book = best_markets.setdefault(mkt_key, {})
                for mr in mkt_rows:
                    entry = dict(mr)
                    entry["region"] = region
                    if better_market(entry, per_book.get(entry["bookmaker"])):
                        per_book[entry["bookmaker"]] = entry
        except Exception as exc:
            log(f"   {m['id']} [{region}]: market parse error ({type(exc).__name__}: {exc})")

    m["odds"] = sorted(best.values(), key=lambda r: r["bookmaker"])
    m["markets"] = {
        mkt_key: sorted(per_book.values(), key=lambda r: r["bookmaker"])
        for mkt_key, per_book in best_markets.items()
    }
    m["markets_ok"] = markets_ok
    return pages_ok


def team_name(m, idx):
    teams = m["teams"]
    if len(teams) == 2 and teams[idx]["name"]:
        return teams[idx]["name"]
    ld = m.get("ld_home" if idx == 0 else "ld_away")
    if ld:
        return ld
    parts = m["slug"].split("-vs-")
    if len(parts) == 2:
        return parts[idx].replace("-", " ").title()
    return m["slug"].replace("-", " ").title()


def attach_logos(final, d1, dry):
    needed = {}
    for m in final:
        for t in m["teams"]:
            needed.setdefault(t["code"], t)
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
    if not dry and not os.environ.get("CLOUDINARY_URL"):
        log("   CLOUDINARY_URL missing: new team logos will be skipped")
    for code, t in needed.items():
        if code in cache or dry or not os.environ.get("CLOUDINARY_URL"):
            continue
        if uploads >= MAX_LOGO_UPLOADS:
            break
        uploads += 1
        try:
            url = upload_logo(code, t["src"])
        except Exception as exc:
            log(f"   logo upload failed for {code}: {type(exc).__name__}: {exc}")
            continue
        if url:
            cache[code] = url
            new_teams.append((code, t["name"], url))
    for m in final:
        t = m["teams"]
        m["home_logo"] = cache.get(t[0]["code"]) if len(t) == 2 else None
        m["away_logo"] = cache.get(t[1]["code"]) if len(t) == 2 else None
    return new_teams, uploads


def write_to_d1(d1, final, new_teams):
    stmts = []
    for code, name, url in new_teams:
        stmts.append((
            "INSERT INTO teams (code, name, logo_url, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(code) DO UPDATE SET name = excluded.name, logo_url = excluded.logo_url, "
            "updated_at = excluded.updated_at",
            [code, name, url, RUN_TS]))
    for m in final:
        stmts.append((
            "INSERT INTO matches (id, home, away, league, kickoff, home_logo, away_logo, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
            "home = excluded.home, away = excluded.away, league = excluded.league, "
            "kickoff = excluded.kickoff, "
            "home_logo = COALESCE(excluded.home_logo, matches.home_logo), "
            "away_logo = COALESCE(excluded.away_logo, matches.away_logo), "
            "updated_at = excluded.updated_at",
            [m["id"], team_name(m, 0), team_name(m, 1), m["league"] or m["league_slug"].replace("-", " ").title(),
             m["kickoff"], m.get("home_logo"), m.get("away_logo"), RUN_TS]))
        for r in m["odds"]:
            # EDIT 1+2: tag the row as surebetafrica, and never overwrite a row Oddspedia owns
            stmts.append((
                "INSERT INTO odds (match_id, bookmaker, h, d, a, region, updated_at, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'surebetafrica') ON CONFLICT(match_id, bookmaker) DO UPDATE SET "
                "h = excluded.h, d = excluded.d, a = excluded.a, region = excluded.region, "
                "updated_at = excluded.updated_at "
                "WHERE odds.source != 'oddspedia_ug'",
                [m["id"], r["bookmaker"], r["h"], r["d"], r["a"], r["region"], RUN_TS]))
        # EDIT 3: only delete stale rows that belong to this scraper
        stmts.append(("DELETE FROM odds WHERE match_id = ? AND updated_at < ? AND source = 'surebetafrica'",
                      [m["id"], RUN_TS]))

        for (market, line), mkt_rows in m.get("markets", {}).items():
            for mr in mkt_rows:
                # EDIT 1+2 (markets)
                stmts.append((
                    "INSERT INTO market_odds (match_id, bookmaker, market, line, p1, p2, p3, region, updated_at, source) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'surebetafrica') "
                    "ON CONFLICT(match_id, bookmaker, market, line) DO UPDATE SET "
                    "p1 = excluded.p1, p2 = excluded.p2, p3 = excluded.p3, "
                    "region = excluded.region, updated_at = excluded.updated_at "
                    "WHERE market_odds.source != 'oddspedia_ug'",
                    [m["id"], mr["bookmaker"], market, line, mr["p1"], mr["p2"], mr["p3"], mr["region"], RUN_TS]))

        for market, line in sorted(m.get("markets_ok", set())):
            # EDIT 3 (markets)
            stmts.append((
                "DELETE FROM market_odds WHERE match_id = ? AND market = ? AND line = ? AND updated_at < ? "
                "AND source = 'surebetafrica'",
                [m["id"], market, line, RUN_TS]))
    d1.batch(stmts)


def cleanup_old(d1):
    d1.batch([
        ("DELETE FROM odds WHERE match_id IN (SELECT id FROM matches "
         "WHERE kickoff < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-2 days'))", []),
        ("DELETE FROM market_odds WHERE match_id IN (SELECT id FROM matches "
         "WHERE kickoff < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-2 days'))", []),
        ("DELETE FROM matches WHERE kickoff < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-2 days')", []),
    ])


def _format_market_label(mkt_key):
    market, line = mkt_key
    if market == "ou":
        return f"ou {line}"
    return market


def main():
    start_time = time.monotonic()
    need = ("CF_API_TOKEN", "CF_ACCOUNT_ID", "D1_DATABASE_ID")
    dry = os.environ.get("DRY_RUN") == "1" or not all(os.environ.get(k) for k in need)
    d1 = None if dry else D1(os.environ["CF_ACCOUNT_ID"], os.environ["D1_DATABASE_ID"], os.environ["CF_API_TOKEN"])
    end_window_iso = END_WINDOW.strftime("%Y-%m-%dT%H:%M:%SZ")
    log(f"== scrape_odds {RUN_TS} | window: now -> {end_window_iso} | "
        f"{'DRY RUN (nothing is written)' if dry else 'LIVE'}")

    log("== discover")
    found, region_ok = discover()
    if region_ok == 0:
        log("ERROR: no SureBetAfrica region page could be read. Nothing changed.")
        return 1
    log(f"   {len(found)} matches to scrape")

    log("== scrape matches")
    final, books_seen = [], set()
    unknown_books = Counter()
    total_market_rows = 0
    matches_per_market = Counter()
    sample_rows = {k: [] for k in MARKET_KEYS}

    for m in found:
        if time.monotonic() - start_time >= MAX_RUN_SECONDS:
            log(f"time limit reached, {len(final)} of {len(found)} matches scraped")
            break
        pages_ok = scrape_match(m, unknown_books=unknown_books)
        if not in_window(m["kickoff"]):
            continue
        if pages_ok == 0 or not m["odds"]:
            log(f"   {m['id']}: no odds, skipped")
            continue
        books_seen.update(r["bookmaker"] for r in m["odds"])
        for mkt_key in MARKET_KEYS:
            mkt_rows = m.get("markets", {}).get(mkt_key) or []
            books_seen.update(r["bookmaker"] for r in mkt_rows)
            if mkt_rows:
                total_market_rows += len(mkt_rows)
                matches_per_market[mkt_key] += 1
                for r in mkt_rows:
                    if len(sample_rows[mkt_key]) < 2:
                        sample_rows[mkt_key].append({"match_id": m["id"], **r})
        final.append(m)
        mkt_counts_str = ", ".join(
            f"{_format_market_label(k)}: {len(m.get('markets', {}).get(k) or [])} books"
            for k in MARKET_KEYS
        )
        log(f"   {m['id']} {m['kickoff']}: {len(m['odds'])} bookmakers | {mkt_counts_str}")

    if dry:
        log("== dry run market samples")
        for k in MARKET_KEYS:
            label = _format_market_label(k)
            samples = sample_rows[k]
            if samples:
                for s in samples:
                    log(f"   sample [{label}] {s['match_id']} {s['bookmaker']} ({s['region']}): "
                        f"p1={s['p1']} p2={s['p2']} p3={s['p3']}")
            else:
                log(f"   sample [{label}]: none")

    log("== logos")
    new_teams, uploads = attach_logos(final, d1, dry)
    log(f"   {uploads} uploads, {len(new_teams)} new logos saved")

    if not dry:
        log("== write to D1")
        try:
            if final:
                write_to_d1(d1, final, new_teams)
            cleanup_old(d1)
        except Exception as exc:
            log(f"ERROR writing to D1: {exc}")
            return 1

    unknown_str = (
        ", ".join(f"{name} ({cnt})" for name, cnt in unknown_books.most_common())
        if unknown_books else "none"
    )
    log(f"unknown bookmakers seen: {unknown_str}")

    per_mkt_summary = ", ".join(
        f"{_format_market_label(k)}={matches_per_market[k]} matches"
        for k in MARKET_KEYS
    )
    summary = (f"Odds run {RUN_TS} (window: now -> {end_window_iso}): "
               f"{len(found)} found, {len(final)} scraped, {len(books_seen)} bookmakers "
               f"({', '.join(sorted(books_seen)) or '-'}), {total_market_rows} market rows "
               f"[{per_mkt_summary}], unknown bookmakers seen: {unknown_str}, "
               f"{len(new_teams)} new logos{' [dry run]' if dry else ''}")
    log("== done\n" + summary)
    gh = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh:
        with open(gh, "a", encoding="utf-8") as fh:
            fh.write(summary + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
