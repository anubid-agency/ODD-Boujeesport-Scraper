#!/usr/bin/env python3
"""
Probe round 2 (standalone, Scrapling based).

Part "sba"       SureBetAfrica: region pages (kenya, nigeria, ghana), league pages,
                 and a few fixture pages. Checks: how many fixtures, date range and
                 staleness, which bookmakers appear, how the bookmaker rows look in
                 the HTML (short snippets), whether data is embedded as JSON, and
                 which kickoff time formats are used.
Part "oddspedia" Opens Oddspedia once in the stealth browser, captures the FULL
                 getMaxOddsWithPagination URL, replays it with geoCode and
                 bookmakerGeoCode set to US / UG / KE / NG / GB, and compares which
                 bookmakers come back. Also tests whether browser cookies let plain
                 fast HTTP calls work afterwards.

Output under out/probe2/:
  report.md    compact summary (paste this into the chat)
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
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

OUT = Path(os.environ.get("PROBE2_OUT", "out/probe2"))
PARTS = {p.strip().lower() for p in os.environ.get("PROBE2_PARTS", "all").split(",") if p.strip()}

SBA_BASE = "https://www.surebetafrica.com"
SBA_REGIONS = ["kenya", "nigeria", "ghana"]
SBA_DETAIL_REGIONS = ["kenya", "nigeria"]
SBA_LEAGUES = [("kenya", "premier-league"), ("nigeria", "premier-league"), ("kenya", "la-liga")]
FIXTURES_PER_REGION = 3
POLITE_SLEEP_S = 1.0

ODDSPEDIA_URLS = ["https://oddspedia.com/football", "https://oddspedia.com/odds"]
GEOS = ["US", "UG", "KE", "NG", "GB"]
ODDS_ENDPOINT = "getMaxOddsWithPagination"

HTTP_TIMEOUT_S = 30
BROWSER_TIMEOUT_MS = 90_000
MAX_SAVE_BYTES = 3_000_000

# name -> regex searched in raw HTML / JSON (logo alt text, file names, text)
BOOKS = {
    "BetPawa": r"bet\s?-?pawa", "22Bet": r"\b22\s?-?bet\b", "1xBet": r"\b1\s?-?x\s?-?bet\b",
    "Betika": r"\bbetika\b", "ForteBet": r"forte\s?-?bet", "ChampionBet": r"champion\s?-?bet",
    "AbaBet": r"\baba\s?-?bet\b", "BangBet": r"bang\s?-?bet", "GSB": r"\bgsb\b|gal\s?-?sport",
    "Kagwirawo": r"kagwirawo|\bkbet\b", "SaharaGames": r"sahara\s?-?games",
    "BongoBongo": r"bongo\s?-?bongo", "BetVita": r"bet\s?-?vita", "Forzza": r"\bforzza\b",
    "PremierBet": r"premier\s?-?bet", "SportyBet": r"sporty\s?-?bet", "Melbet": r"\bmel\s?-?bet\b",
    "MSport": r"\bmsport\b", "BetWay": r"\bbet\s?-?way\b", "SportPesa": r"sport\s?-?pesa",
    # not on the allowlist, detected so we know what else appears
    "Mozzart": r"mozzart", "Odibets": r"odi\s?-?bets?\b", "BetKing": r"bet\s?-?king",
    "Bet9ja": r"bet\s?-?9ja", "Stake": r"\bstake\b", "FanDuel": r"fan\s?-?duel",
}
ALLOWLIST = {"BetPawa", "22Bet", "1xBet", "Betika", "ForteBet", "ChampionBet", "AbaBet", "BangBet",
             "GSB", "Kagwirawo", "SaharaGames", "BongoBongo", "BetVita", "Forzza", "PremierBet",
             "SportyBet", "Melbet", "MSport", "BetWay", "SportPesa"}

FIX_RE = re.compile(
    r'href=["\'](/(?:kenya|nigeria|ghana)/leagues/([a-z0-9-]+)/(\d{4}-\d{2}-\d{2})/([a-z0-9-]+))["\']', re.I)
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


def strip_tags(markup):
    markup = re.sub(r"(?is)<(script|style|noscript).*?</\1>", " ", markup)
    markup = re.sub(r"(?s)<[^>]+>", " ", markup)
    return re.sub(r"\s+", " ", html_lib.unescape(markup)).strip()


def save_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8", "replace")[:MAX_SAVE_BYTES])


def books_in(text):
    return sorted(n for n, pat in BOOKS.items() if re.search(pat, text, re.I))


def collapse(text, limit):
    return re.sub(r"\s+", " ", text).strip()[:limit]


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
    return {"min": dates[0], "max": dates[-1], "past": past, "future": len(fixtures) - past,
            "stale": dates[-1] < t}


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


def fixture_snippet(markup):
    positions = []
    for pat in BOOKS.values():
        m = re.search(pat, markup, re.I)
        if m:
            positions.append(m.start())
    if not positions:
        return ""
    pos = min(positions)
    return collapse(markup[max(0, pos - 700): pos + 700], 1400)


def analyze_list_page(url, label, today):
    r = fetch(url)
    markup = r["html"]
    fx = extract_fixtures(markup)
    text = strip_tags(markup)
    info = {
        "label": label, "url": url, "via": r["via"], "status": r["status"], "seconds": r.get("seconds"),
        "error": r["error"], "fixtures": fx, "fixture_count": len(fx), "dates": date_info(fx, today),
        "books": books_in(markup),
        "today_times": re.findall(r"Today\s+\d{1,2}:\d{2}", text)[:12],
        "datetime_attrs": re.findall(r'datetime=["\']([^"\']+)["\']', markup)[:6],
        "odds_numbers": len(ODDS_NUM_RE.findall(text)),
    }
    save_text(OUT / "sba" / f"{label}.html", markup)
    return info


def analyze_fixture_page(region, fx):
    url = SBA_BASE + fx["path"]
    r = fetch(url)
    markup = r["html"]
    text = strip_tags(markup)
    slug = fx["slug"]
    hrefs = []
    for h in re.findall(r'href=["\'](/[^"\']+)["\']', markup):
        h = html_lib.unescape(h)
        if (slug in h or "?" in h or "market" in h or "over" in h) and h not in hrefs:
            hrefs.append(h)
    emb = embedded_json(markup)
    name = f"fixture_{region}_{fx['slug']}"
    info = {
        "region": region, "url": url, "slug": slug, "date": fx["date"], "via": r["via"],
        "status": r["status"], "seconds": r.get("seconds"), "error": r["error"],
        "books": books_in(markup),
        "last_movement": (re.search(r"Last odds movement[^.<]{0,40}", text) or [None])[0],
        "kickoff_text": re.findall(r"(?:Today|Tomorrow|\d{1,2}\s\w{3})\s+\d{1,2}:\d{2}", text)[:4],
        "datetime_attrs": re.findall(r'datetime=["\']([^"\']+)["\']', markup)[:5],
        "market_tabs_seen": [t for t in ("1X2", "Over/Under", "GG/NG", "Double Chance", "DC") if t.lower() in text.lower()],
        "related_hrefs": hrefs[:30],
        "embedded_json": [{k: v for k, v in e.items() if k != "body"} for e in emb],
        "snippet": fixture_snippet(markup),
        "odds_numbers": len(ODDS_NUM_RE.findall(text)),
    }
    save_text(OUT / "sba" / f"{name}.html", markup)
    for i, e in enumerate(emb):
        if e["has_book_names"] or e["bytes"] > 5000:
            save_text(OUT / "sba" / f"{name}_embedded{i + 1}.txt", e["body"][:400_000])
    return info


def sba_part(report):
    today = datetime.now(timezone.utc).date()
    part = {"today_utc": today.isoformat(), "region_pages": {}, "league_pages": [], "fixture_pages": []}
    report["sba"] = part
    for region in SBA_REGIONS:
        part["region_pages"][region] = analyze_list_page(f"{SBA_BASE}/{region}", f"region_{region}", today)
        print(f"   sba region {region}: {part['region_pages'][region]['status']} "
              f"fixtures={part['region_pages'][region]['fixture_count']}", flush=True)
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
def set_geo(url, geo):
    parts = urlparse(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    out, seen_geo, seen_bgeo = [], False, False
    for k, v in pairs:
        if k == "geoCode":
            out.append((k, geo))
            seen_geo = True
        elif k == "bookmakerGeoCode":
            out.append((k, geo))
            seen_bgeo = True
        else:
            out.append((k, v))
    if not seen_geo:
        out.append(("geoCode", geo))
    if not seen_bgeo:
        out.append(("bookmakerGeoCode", geo))
    return urlunparse(parts._replace(query=urlencode(out)))


def collect_books(obj, names, ids, depth=0):
    if depth > 12:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            lk = str(k).lower()
            if "bookmaker" in lk or "bookie" in lk:
                if isinstance(v, str):
                    names[v] += 1
                elif isinstance(v, (int, float)) and not isinstance(v, bool):
                    ids[str(int(v))] += 1
                elif isinstance(v, dict):
                    for nk in ("name", "bookmaker_name", "title", "slug"):
                        if isinstance(v.get(nk), str):
                            names[v[nk]] += 1
                            break
            collect_books(v, names, ids, depth + 1)
    elif isinstance(obj, list):
        for x in obj:
            collect_books(x, names, ids, depth + 1)


def largest_list(obj, depth=0):
    best = []
    if depth > 6:
        return best
    if isinstance(obj, list):
        if obj and all(isinstance(x, dict) for x in obj[:5]):
            best = obj
        for x in obj[:50]:
            sub = largest_list(x, depth + 1)
            if len(sub) > len(best):
                best = sub
    elif isinstance(obj, dict):
        for v in obj.values():
            sub = largest_list(v, depth + 1)
            if len(sub) > len(best):
                best = sub
    return best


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
            for v in o.values():
                walk(v, depth + 1)
        elif isinstance(o, list):
            for x in o:
                walk(x, depth + 1)

    walk(data)
    return idmap


def analyze_odds_response(status, text, idmap, want_sample=False):
    out = {"status": status, "bytes": len(text or "")}
    try:
        data = json.loads(text)
    except Exception:
        out["error"] = "not json: " + collapse(to_text(text), 160)
        return out
    names, ids = Counter(), Counter()
    collect_books(data, names, ids)
    resolved = Counter(names)
    for i, c in ids.items():
        resolved[idmap.get(i, f"id:{i}")] += c
    items = largest_list(data)
    out["matches"] = len(items)
    out["first_item_keys"] = sorted(items[0].keys())[:40] if items else []
    out["bookmakers"] = dict(resolved.most_common(25))
    out["allowlisted_present"] = sorted({b for b in resolved if any(re.search(p, b, re.I) for n, p in BOOKS.items() if n in ALLOWLIST)})
    out["odds_numbers"] = len(ODDS_NUM_RE.findall(text))
    out["top_level_keys"] = sorted(data.keys())[:20] if isinstance(data, dict) else "list"
    if want_sample and items:
        out["sample_item"] = json.dumps(items[0], ensure_ascii=False)[:1800]
    return out


def js_fetch(page, url):
    try:
        r = page.evaluate(
            "async (u) => { const r = await fetch(u, {credentials: 'include'});"
            " const t = await r.text(); return {status: r.status, text: t}; }", url)
        return r["status"], r["text"]
    except Exception as exc:
        try:
            r = page.context.request.get(url, timeout=30000)
            return r.status, r.text()
        except Exception as exc2:
            return None, f"{type(exc).__name__}: {exc}; fallback {type(exc2).__name__}: {exc2}"


def oddspedia_part(report):
    part = {"pages": [], "odds_url": None, "odds_params": None, "geo": {}, "calls_seen": [],
            "cookie_reuse": {}, "log": []}
    report["oddspedia"] = part
    try:
        from scrapling.fetchers import StealthySession
    except Exception as exc:
        part["error"] = f"scrapling import failed: {exc}"
        return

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
            for _ in range(4):
                try:
                    page.mouse.wheel(0, 2500)
                    page.wait_for_timeout(700)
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
                log.append(f"{ODDS_ENDPOINT} not seen on this page")
                return page
            part["odds_url"] = base["url"]
            part["odds_params"] = dict(parse_qsl(urlparse(base["url"]).query, keep_blank_values=True))
            save_text(OUT / "oddspedia" / "odds_call_url.txt", base["url"])
            part["geo"]["captured"] = analyze_odds_response(base["status"], base["body"], idmap, want_sample=True)
            for geo in GEOS:
                url = set_geo(base["url"], geo)
                status, text = js_fetch(page, url)
                part["geo"][geo] = analyze_odds_response(status, text, idmap, want_sample=(geo in ("UG", "KE")))
                part["geo"][geo]["url"] = url
                save_text(OUT / "oddspedia" / f"odds_geo_{geo}.json", to_text(text))
                page.wait_for_timeout(800)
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
        for url in ODDSPEDIA_URLS:
            t0 = time.time()
            entry = {"url": url}
            try:
                kwargs = dict(network_idle=True, timeout=BROWSER_TIMEOUT_MS, wait=2000, page_action=action)
                try:
                    page = session.fetch(url, page_setup=setup, **kwargs)
                except TypeError:
                    page = session.fetch(url, **kwargs)
                entry["status"] = getattr(page, "status", None)
            except Exception as exc:
                entry["error"] = f"{type(exc).__name__}: {exc}"
                entry["trace"] = traceback.format_exc()[-800:]
            entry["seconds"] = round(time.time() - t0, 1)
            part["pages"].append(entry)
            if part["odds_url"]:
                break

    part["calls_seen"] = sorted({urlparse(s["url"]).path.rsplit("/", 1)[-1] for s in state["seen"]})
    # can plain fast HTTP reuse the browser's cookies?
    if part["odds_url"] and state["cookies"]:
        try:
            from scrapling.fetchers import Fetcher
            test_url = set_geo(part["odds_url"], "UG")
            cookies = {c["name"]: c["value"] for c in state["cookies"]}
            part["cookie_names"] = sorted(cookies.keys())
            for label, kw in (("chrome_tls_same_ua", dict(impersonate="chrome", headers={"User-Agent": state["ua"] or ""})),
                              ("plain", {})):
                try:
                    r = Fetcher.get(test_url, cookies=cookies, timeout=HTTP_TIMEOUT_S, **kw)
                    body = to_text(getattr(r, "body", b""))
                    part["cookie_reuse"][label] = {"status": getattr(r, "status", None), "bytes": len(body),
                                                   "json": body.lstrip()[:1] in ("{", "[")}
                except Exception as exc:
                    part["cookie_reuse"][label] = {"error": f"{type(exc).__name__}: {exc}"}
        except Exception as exc:
            part["cookie_reuse"]["error"] = f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------- report
def render_md(report):
    L = [f"# Probe round 2", "", f"Run at {utcnow()} UTC", ""]
    sba = report.get("sba")
    if sba:
        L += [f"## SureBetAfrica (today UTC {sba['today_utc']})", "",
              "| page | via | status | fixtures | dates | stale? | books | today times |",
              "|---|---|---|---|---|---|---|---|"]
        rows = list(sba["region_pages"].values()) + sba["league_pages"]
        for p in rows:
            d = p["dates"]
            L.append("| {l} | {v} | {s} | {n} | {a}..{b} | {st} | {bk} | {tt} |".format(
                l=p["label"], v=p["via"], s=p["status"], n=p["fixture_count"], a=d["min"], b=d["max"],
                st=d["stale"], bk=", ".join(p["books"]) or "-", tt=len(p["today_times"])))
        L += ["", "### Fixture pages", "",
              "| region | fixture | status | books | allowlisted | last movement | tabs |", "|---|---|---|---|---|---|---|"]
        for f in sba["fixture_pages"]:
            allow = [b for b in f["books"] if b in ALLOWLIST]
            L.append("| {r} | {sl} {d} | {s} | {bk} | {al} | {lm} | {tb} |".format(
                r=f["region"], sl=f["slug"], d=f["date"], s=f["status"], bk=", ".join(f["books"]) or "-",
                al=", ".join(allow) or "-", lm=f["last_movement"] or "-", tb=", ".join(f["market_tabs_seen"]) or "-"))
        L += ["", "### Page structure notes (first fixture page per region)", ""]
        shown = set()
        for f in sba["fixture_pages"]:
            if f["region"] in shown:
                continue
            shown.add(f["region"])
            L.append(f"**{f['region']} / {f['slug']}**")
            L.append(f"- kickoff text: {f['kickoff_text']}; datetime attrs: {f['datetime_attrs']}")
            L.append(f"- embedded JSON: {f['embedded_json'] or 'none found'}")
            L.append(f"- related links: {f['related_hrefs'][:12]}")
            L.append(f"- bookmaker row HTML (collapsed, 900 chars): `{f['snippet'][:900]}`")
            L.append("")
        for p in rows:
            if p.get("error"):
                L.append(f"- ERROR {p['label']}: {p['error']}")
    op = report.get("oddspedia")
    if op:
        L += ["", "## Oddspedia", ""]
        if op.get("error"):
            L.append(f"ERROR: {op['error']}")
        L.append(f"- odds call captured: **{bool(op.get('odds_url'))}**; calls seen: {op.get('calls_seen')}")
        if op.get("odds_url"):
            L.append(f"- FULL URL: {op['odds_url']}")
            L.append(f"- params: {op.get('odds_params')}")
        L += ["", "| geo | status | items (largest list, approx) | bookmakers returned | allowlisted present |", "|---|---|---|---|---|"]
        for geo, g in op.get("geo", {}).items():
            L.append("| {g} | {s} | {m} | {b} | {a} |".format(
                g=geo, s=g.get("status"), m=g.get("matches", "-"),
                b=", ".join(list(g.get("bookmakers", {}).keys())[:12]) or g.get("error", "-"),
                a=", ".join(g.get("allowlisted_present", [])) or "-"))
        for geo in ("captured", "UG"):
            g = op.get("geo", {}).get(geo)
            if g and g.get("sample_item"):
                L += ["", f"Sample match item ({geo}), keys {g.get('first_item_keys')}:", "", "```", g["sample_item"], "```"]
                break
        L += ["", f"- cookie reuse test (plain HTTP after browser): {op.get('cookie_reuse')}",
              f"- browser attempts: {op.get('pages')}", f"- log: {op.get('log')}"]
    if report.get("errors"):
        L += ["", "## Errors", ""] + [f"- {e}" for e in report["errors"]]
    return "\n".join(L) + "\n"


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
