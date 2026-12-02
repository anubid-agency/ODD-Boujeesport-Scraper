#!/usr/bin/env python3
"""
probe_basketball.py - READ-ONLY probe: can Oddspedia give us basketball (NBA) odds?

It opens Oddspedia basketball in the stealth browser (Scrapling), captures the
odds-list API call the page makes, then replays it with different countries
(geoCode / bookmakerGeoCode = UG, KE, NG, US) and a wider time window (next ~36 h,
because NBA games are in the Kampala night). It reports:
  - how many matches and how many NBA matches come back
  - which bookmakers appear for UG / KE / NG (and which of ours)
  - which market/outcome names exist (winner, spread, total ...)
  - kickoff field names and one sample item
  - what the API calls on one NBA match page are, and whether they hold
    per-bookmaker odds (the list call only gives the BEST price per outcome)
  - whether plain fast HTTP works afterwards with the browser cookies

It writes nothing to D1 and needs no secrets. Affiliate links are never printed.

Output (out/probe_bb/): report.md (paste this), report.json, oddspedia/ raw responses.
Environment: PROBEBB_OUT (default out/probe_bb)
"""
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

OUT = Path(os.environ.get("PROBEBB_OUT", "out/probe_bb"))
LIST_PAGES = ["https://oddspedia.com/basketball/odds", "https://oddspedia.com/basketball"]
ODDS_ENDPOINT = "getMaxOddsWithPagination"
GEOS = ["UG", "KE", "NG", "US"]
WINDOW_HOURS = 36
MAX_PAGES = 6
HTTP_TIMEOUT_S = 30
BROWSER_TIMEOUT_MS = 90_000
MAX_SAVE = 3_000_000
MAX_REPORT_CHARS = 16000

OUR_BOOKS = {
    "Betika": r"betika", "SportPesa": r"sport\s?-?pesa", "BetPawa": r"bet\s?-?pawa", "22Bet": r"22\s?-?bet",
    "Odibets": r"odi\s?-?bets?", "Mozzart": r"mozzart", "1xBet": r"1\s?-?x\s?-?bet", "MSport": r"msport",
    "Melbet": r"mel\s?-?bet", "SportyBet": r"sporty", "BetWay": r"bet\s?-?way", "Bet9ja": r"bet\s?-?9ja",
    "BetKing": r"bet\s?-?king", "Stake": r"stake",
}
SECRET_KEYS = {"link", "url", "deeplink", "affiliate", "href"}


def utcnow():
    return datetime.now(timezone.utc)


def to_text(v):
    if v is None:
        return ""
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).decode("utf-8", "replace")
    return str(v)


def save_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8", "replace")[:MAX_SAVE])


def collapse(t, n):
    return re.sub(r"\s+", " ", to_text(t)).strip()[:n]


def ours(name):
    return [k for k, p in OUR_BOOKS.items() if re.search(p, name, re.I)]


# ---------------------------------------------------------------- url tools
def modify_url(url, geo=None, window=False, per_page=None, page_no=None):
    parts = urlparse(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    keys = {k for k, _ in pairs}
    now = utcnow()
    out = []
    for k, v in pairs:
        if geo and k in ("geoCode", "bookmakerGeoCode"):
            v = geo
        elif window and k in ("startDate", "endDate"):
            t = now if k == "startDate" else now + timedelta(hours=WINDOW_HOURS)
            v = t.strftime("%Y-%m-%dT%H:%M:%SZ") if "T" in v else t.strftime("%Y-%m-%d")
        elif per_page and k == "perPage":
            v = str(per_page)
        elif page_no is not None and k == "page":
            v = str(page_no)
        out.append((k, v))
    if geo and "geoCode" not in keys:
        out.append(("geoCode", geo))
    if geo and "bookmakerGeoCode" not in keys:
        out.append(("bookmakerGeoCode", geo))
    return urlunparse(parts._replace(query=urlencode(out)))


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


# ---------------------------------------------------------------- json analysis
def walk_strings(obj, wanted, bucket, depth=0):
    """Collect string values of keys whose lowercase name contains one of `wanted`."""
    if depth > 12:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            lk = str(k).lower()
            if lk in SECRET_KEYS:
                continue
            if isinstance(v, str) and any(w in lk for w in wanted):
                bucket[lk][v] += 1
            walk_strings(v, wanted, bucket, depth + 1)
    elif isinstance(obj, list):
        for x in obj:
            walk_strings(x, wanted, bucket, depth + 1)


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


def scrub(obj, depth=0):
    """Copy without link-like fields (affiliate URLs), for printing samples."""
    if depth > 10:
        return "..."
    if isinstance(obj, dict):
        return {k: ("<hidden>" if str(k).lower() in SECRET_KEYS else scrub(v, depth + 1)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub(x, depth + 1) for x in obj[:6]]
    return obj


def analyze(status, text, idmap=None, sample=False):
    out = {"status": status, "bytes": len(text or "")}
    try:
        data = json.loads(text)
    except Exception:
        out["error"] = "not json: " + collapse(text, 160)
        return out
    idmap = idmap or {}
    names, ids = Counter(), Counter()
    collect_books(data, names, ids)
    books = Counter(names)
    for i, c in ids.items():
        books[idmap.get(i, f"id:{i}")] += c
    items = largest_list(data)
    nba = [it for it in items if re.search(r"\bnba\b", json.dumps(it, ensure_ascii=False), re.I)]
    bucket = {}
    from collections import defaultdict
    bucket = defaultdict(Counter)
    walk_strings(items, ("league", "tournament", "category", "odd_name", "market", "period", "type"), bucket)
    out["items"] = len(items)
    out["nba_items"] = len(nba)
    out["top_keys"] = sorted(data.keys())[:15] if isinstance(data, dict) else "list"
    out["item_keys"] = sorted(items[0].keys())[:45] if items else []
    out["bookmakers"] = dict(books.most_common(30))
    out["bookmaker_count"] = len(books)
    out["ours"] = sorted({o for b in books for o in ours(b)})
    out["strings"] = {k: dict(v.most_common(8)) for k, v in list(bucket.items())[:10]}
    if sample and items:
        pick = nba[0] if nba else items[0]
        out["sample"] = json.dumps(scrub(pick), ensure_ascii=False)[:1500]
    return out


# ---------------------------------------------------------------- browser part
def run_oddspedia(report):
    part = {"pages": [], "odds_url": None, "geo": {}, "match_calls": [], "match_url": None,
            "cookie_reuse": {}, "log": [], "paging": []}
    report["oddspedia"] = part
    try:
        from scrapling.fetchers import StealthySession
    except Exception as exc:
        part["error"] = f"scrapling import failed: {exc}"
        return

    state = {"seen": [], "cookies": [], "ua": None, "links": []}
    match_seen = []

    def make_setup(bucket):
        def setup(page):
            def on_response(resp):
                try:
                    if "/api/v1/" in resp.url:
                        ctype = (resp.headers or {}).get("content-type", "")
                        body = resp.text() if "json" in ctype.lower() else ""
                        bucket.append({"url": resp.url, "status": resp.status, "body": body[:MAX_SAVE]})
                except Exception:
                    pass
            page.on("response", on_response)
            return page
        return setup

    def list_action(page):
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
            try:
                state["links"] = page.evaluate(
                    "Array.from(document.querySelectorAll('a[href*=\"/basketball/\"]')).map(a => a.href)")
            except Exception as exc:
                log.append(f"link collect failed: {type(exc).__name__}")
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
            part["odds_params"] = {k: v[:60] for k, v in parse_qsl(urlparse(base["url"]).query, keep_blank_values=True)}
            save_text(OUT / "oddspedia" / "odds_call_url.txt", base["url"])
            part["geo"]["captured"] = analyze(base["status"], base["body"], idmap, sample=True)
            for geo in GEOS:
                url = modify_url(base["url"], geo=geo, window=True, per_page=100, page_no=1)
                status, text = js_fetch(page, url)
                part["geo"][geo] = analyze(status, text, idmap, sample=(geo == "UG"))
                save_text(OUT / "oddspedia" / f"odds_{geo}_wide.json", to_text(text))
                page.wait_for_timeout(800)
            # how many matches in total for UG (paging)
            total_ids = set()
            for n in range(1, MAX_PAGES + 1):
                url = modify_url(base["url"], geo="UG", window=True, per_page=100, page_no=n)
                status, text = js_fetch(page, url)
                try:
                    items = largest_list(json.loads(text))
                except Exception:
                    items = []
                ids_now = {json.dumps(it.get("id", it.get("mid", it.get("match_id", id(it)))), default=str) for it in items}
                part["paging"].append({"page": n, "status": status, "items": len(items)})
                if not items or ids_now <= total_ids:
                    break
                total_ids |= ids_now
                page.wait_for_timeout(600)
            part["ug_total_items_paged"] = len(total_ids)
            try:
                state["cookies"] = page.context.cookies()
                state["ua"] = page.evaluate("navigator.userAgent")
            except Exception as exc:
                log.append(f"cookie capture failed: {type(exc).__name__}")
        except Exception as exc:
            log.append(f"list action error: {type(exc).__name__}: {exc}")
        return page

    def match_action(page):
        try:
            for name in ("Accept all", "Accept", "I agree", "Agree"):
                try:
                    page.get_by_role("button", name=re.compile(rf"^\s*{re.escape(name)}\s*$", re.I)).first.click(timeout=1200)
                    break
                except Exception:
                    continue
            page.wait_for_timeout(3000)
            for label in ("Odds", "Winner", "Moneyline"):
                try:
                    page.get_by_text(re.compile(rf"^\s*{label}\s*$", re.I)).first.click(timeout=1500)
                    page.wait_for_timeout(2500)
                    break
                except Exception:
                    continue
            for _ in range(3):
                try:
                    page.mouse.wheel(0, 2000)
                    page.wait_for_timeout(800)
                except Exception:
                    break
        except Exception as exc:
            part["log"].append(f"match action error: {type(exc).__name__}: {exc}")
        return page

    try:
        session_cm = StealthySession(headless=True, record_requests=True, solve_cloudflare=True)
    except Exception:
        session_cm = StealthySession(headless=True, solve_cloudflare=True)

    with session_cm as session:
        for url in LIST_PAGES:
            t0 = time.time()
            entry = {"url": url}
            try:
                kwargs = dict(network_idle=True, timeout=BROWSER_TIMEOUT_MS, wait=2000, page_action=list_action)
                try:
                    page = session.fetch(url, page_setup=make_setup(state["seen"]), **kwargs)
                except TypeError:
                    page = session.fetch(url, **kwargs)
                entry["status"] = getattr(page, "status", None)
            except Exception as exc:
                entry["error"] = f"{type(exc).__name__}: {exc}"
                entry["trace"] = traceback.format_exc()[-600:]
            entry["seconds"] = round(time.time() - t0, 1)
            part["pages"].append(entry)
            if part["odds_url"]:
                break

        # one match page: look at which API calls it makes
        links = [u for u in dict.fromkeys(state["links"]) if urlparse(u).path.count("/") >= 4]
        pick = next((u for u in links if "nba" in u.lower()), None) or (links[0] if links else None)
        part["links_found"] = len(links)
        part["match_url"] = pick
        if pick:
            try:
                kwargs = dict(network_idle=True, timeout=BROWSER_TIMEOUT_MS, wait=2000, page_action=match_action)
                try:
                    session.fetch(pick, page_setup=make_setup(match_seen), **kwargs)
                except TypeError:
                    session.fetch(pick, **kwargs)
            except Exception as exc:
                part["log"].append(f"match page failed: {type(exc).__name__}: {exc}")
            idmap = {}
            for s in state["seen"] + match_seen:
                if "getBookmakers" in s["url"] and s["body"]:
                    try:
                        idmap.update(build_idmap(json.loads(s["body"])))
                    except Exception:
                        pass
            lines = []
            for i, s in enumerate(match_seen):
                path = urlparse(s["url"]).path.rsplit("/", 1)[-1]
                lines.append(s["url"])
                if s["body"]:
                    info = analyze(s["status"], s["body"], idmap)
                    info["call"] = path
                    info["query_keys"] = sorted(dict(parse_qsl(urlparse(s["url"]).query)).keys())[:15]
                    part["match_calls"].append(info)
                    save_text(OUT / "oddspedia" / f"match_call_{i}_{path}.json", s["body"])
            save_text(OUT / "oddspedia" / "match_calls_urls.txt", "\n".join(lines))
        else:
            part["log"].append("no basketball match link found on the list page")

    # plain fast HTTP with the browser cookies?
    if part["odds_url"] and state["cookies"]:
        try:
            from scrapling.fetchers import Fetcher
            test_url = modify_url(part["odds_url"], geo="UG", window=True, per_page=100, page_no=1)
            cookies = {c["name"]: c["value"] for c in state["cookies"]}
            for label, kw in (("chrome_tls_same_ua", dict(impersonate="chrome", headers={"User-Agent": state["ua"] or ""})),
                              ("plain", {})):
                try:
                    t0 = time.time()
                    r = Fetcher.get(test_url, cookies=cookies, timeout=HTTP_TIMEOUT_S, **kw)
                    body = to_text(getattr(r, "body", b""))
                    part["cookie_reuse"][label] = {"status": getattr(r, "status", None), "bytes": len(body),
                                                   "json": body.lstrip()[:1] in ("{", "["),
                                                   "seconds": round(time.time() - t0, 1)}
                except Exception as exc:
                    part["cookie_reuse"][label] = {"error": f"{type(exc).__name__}: {exc}"}
        except Exception as exc:
            part["cookie_reuse"]["error"] = f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------- report
def render_md(report):
    p = report.get("oddspedia", {})
    L = ["# Oddspedia basketball probe", "", f"Run at {utcnow().isoformat(timespec='seconds')} UTC", ""]
    if p.get("error"):
        L += [f"ERROR: {p['error']}", ""]
    L.append("## Verdict facts")
    L.append(f"- list call captured: {'YES' if p.get('odds_url') else 'NO'}")
    L.append(f"- pages tried: {[(e.get('url'), e.get('status'), e.get('seconds'), e.get('error')) for e in p.get('pages', [])]}")
    L.append(f"- window used for replay: next {WINDOW_HOURS} h; UG total items across pages: {p.get('ug_total_items_paged')}; paging: {p.get('paging')}")
    L.append("")
    L.append("| geo | status | matches | NBA matches | bookmakers | ours present |")
    L.append("|---|---|---|---|---|---|")
    for g in ["captured"] + GEOS:
        r = p.get("geo", {}).get(g)
        if not r:
            continue
        L.append(f"| {g} | {r.get('status')} | {r.get('items')} | {r.get('nba_items')} | {r.get('bookmaker_count')} | "
                 f"{', '.join(r.get('ours', [])) or '-'} |")
    L.append("")
    for g in ("UG", "KE", "NG"):
        r = p.get("geo", {}).get(g)
        if r and r.get("bookmakers"):
            L.append(f"- {g} bookmakers: {r['bookmakers']}")
    L.append("")
    ug = p.get("geo", {}).get("UG") or p.get("geo", {}).get("captured") or {}
    L.append("## Markets / names / fields (UG replay)")
    L.append(f"- item keys: {ug.get('item_keys')}")
    L.append(f"- string fields (value counts): {json.dumps(ug.get('strings'), ensure_ascii=False)[:1500]}")
    L.append(f"- sample item: {ug.get('sample')}")
    L.append("")
    L.append("## One match page (does it hold per-bookmaker odds?)")
    L.append(f"- link used: {p.get('match_url')} (links found: {p.get('links_found')})")
    for c in p.get("match_calls", []):
        L.append(f"- {c.get('call')}: status {c.get('status')}, {c.get('bytes')} bytes, items {c.get('items')}, "
                 f"bookmakers {c.get('bookmaker_count')} {list((c.get('bookmakers') or {}).keys())[:12]}, "
                 f"query keys {c.get('query_keys')}, item keys {c.get('item_keys', [])[:20]}")
        if c.get("strings"):
            L.append(f"    strings: {json.dumps(c['strings'], ensure_ascii=False)[:500]}")
    L.append("")
    L.append("## Cookie reuse (fast HTTP after one browser visit)")
    L.append(f"- {p.get('cookie_reuse')}")
    L.append("")
    L.append("## Log")
    for x in p.get("log", []):
        L.append(f"- {x}")
    L.append(f"- query params of list call: {p.get('odds_params')}")
    text = "\n".join(L) + "\n"
    return text[:MAX_REPORT_CHARS] + ("\n...(truncated)\n" if len(text) > MAX_REPORT_CHARS else "")


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    report = {"started": utcnow().isoformat(timespec="seconds")}
    try:
        run_oddspedia(report)
    except Exception as exc:
        report["fatal"] = f"{type(exc).__name__}: {exc}"
        report["trace"] = traceback.format_exc()[-1500:]
    md = render_md(report)
    if report.get("fatal"):
        md += f"\nFATAL: {report['fatal']}\n```\n{report.get('trace')}\n```\n"
    (OUT / "report.md").write_text(md, encoding="utf-8")
    (OUT / "report.json").write_text(json.dumps(report, ensure_ascii=False, default=str, indent=1)[:2_000_000], encoding="utf-8")
    print("\n" + md)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
