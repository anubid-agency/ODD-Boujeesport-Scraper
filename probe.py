#!/usr/bin/env python3
"""
Odds source probe (standalone, Scrapling based).

Tests whether SureBetAfrica, Oddspedia, AiScore and BetExplorer give usable
football odds from a GitHub Actions runner, and records HOW (plain HTTP,
stealth browser, or hidden JSON endpoints).

Output (all under out/probe/):
  report.md        human summary (also appended to the Actions job summary)
  report.json      full machine-readable results
  <site>/...       saved HTML, screenshots and captured JSON responses

The probe never fails the workflow because a site blocked us: a block is a
result, not an error.

Environment variables:
  PROBE_OUT            output dir (default out/probe)
  PROBE_SITES          comma list of site keys or "all"
  PROBE_FORCE_BROWSER  "true" to run the browser tier even if plain HTTP passes
"""
import html as html_lib
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

OUT = Path(os.environ.get("PROBE_OUT", "out/probe"))
ONLY = {s.strip().lower() for s in os.environ.get("PROBE_SITES", "all").split(",") if s.strip()}
FORCE_BROWSER = os.environ.get("PROBE_FORCE_BROWSER", "true").strip().lower() == "true"

HTTP_TIMEOUT_S = 30
BROWSER_TIMEOUT_MS = 60_000
MAX_SAVE_BYTES = 3_000_000
MAX_XHR_SAVED = 8

# ---------------------------------------------------------------- targets
SITES = [
    {
        "key": "surebetafrica",
        "toggle": False,
        "require_books": True,
        "targets": [
            ("ug", "https://www.surebetafrica.com/ug"),
            ("ke", "https://www.surebetafrica.com/ke"),
            ("root", "https://www.surebetafrica.com/"),
        ],
    },
    {
        "key": "oddspedia",
        "toggle": True,
        "require_books": True,
        "targets": [("football", "https://oddspedia.com/football")],
    },
    {
        "key": "aiscore",
        "toggle": False,
        "require_books": True,
        "targets": [("home", "https://www.aiscore.com/")],
    },
    {
        "key": "betexplorer",
        "toggle": False,
        # BetExplorer lists mostly European books; we only need it as a
        # fixtures / consensus reference, so no allowlisted book is required.
        "require_books": False,
        "targets": [
            ("football", "https://www.betexplorer.com/football/"),
            ("next", "https://www.betexplorer.com/next/soccer/"),
        ],
    },
]

# Allowlisted bookmakers: name -> regex searched in raw HTML (catches logo
# alt text, file names and data attributes as well as visible text).
BOOKS = {
    "BetPawa": r"bet\s?-?pawa",
    "22Bet": r"\b22\s?-?bet\b",
    "1xBet": r"\b1\s?-?x\s?-?bet\b",
    "Betika": r"\bbetika\b",
    "ForteBet": r"forte\s?-?bet",
    "ChampionBet": r"champion\s?-?bet",
    "AbaBet": r"\baba\s?-?bet\b",
    "BangBet": r"bang\s?-?bet",
    "GSB": r"\bgsb\b|gal\s?-?sport",
    "Kagwirawo": r"kagwirawo|\bkbet\b",
    "SaharaGames": r"sahara\s?-?games",
    "BongoBongo": r"bongo\s?-?bongo",
    "BetVita": r"bet\s?-?vita",
    "Forzza": r"\bforzza\b",
    "PremierBet": r"premier\s?-?bet",
    "SportyBet": r"sporty\s?-?bet",
    "Melbet": r"\bmel\s?-?bet\b",
    "MSport": r"\bmsport\b",
    "BetWay": r"\bbet\s?-?way\b",
    "SportPesa": r"sport\s?-?pesa",
}

CLUBS = [
    "Arsenal", "Chelsea", "Liverpool", "Manchester City", "Manchester United",
    "Man City", "Man Utd", "Tottenham", "Newcastle", "Aston Villa", "Brighton",
    "Everton", "Fulham", "Brentford", "Crystal Palace", "Leeds", "Sunderland",
    "Real Madrid", "Barcelona", "Atletico", "Bayern", "Dortmund", "Juventus",
    "Inter", "Milan", "Napoli", "PSG", "Paris Saint",
]

BLOCK_MARKERS = [
    "just a moment", "attention required", "access denied",
    "verify you are human", "are you a human", "unusual traffic",
    "enable javascript and cookies", "checking your browser",
    "you have been blocked", "request blocked",
]

ODDS_RE = re.compile(r"(?<![\d.])\d{1,3}\.\d{2}(?![\d.])")
JSON_HINT_KEYS = ("odds", "bookmaker", "bookie", "1x2", "home", "away", "draw",
                  "outcome", "market", "price", "match", "event")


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
    """Rendered HTML if the response exposes it, else the raw body."""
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
    data = text.encode("utf-8", "replace")[:MAX_SAVE_BYTES]
    path.write_bytes(data)


def analyze(markup, status):
    text = strip_tags(markup)
    low = text.lower()
    books = sorted(n for n, pat in BOOKS.items() if re.search(pat, markup, re.I))
    clubs = sorted(c for c in CLUBS if c.lower() in low)
    alts = []
    for alt in re.findall(r'<img[^>]+alt=["\']([^"\']{2,40})["\']', markup, re.I):
        alt = alt.strip()
        if alt and alt not in alts:
            alts.append(alt)
    blocked = status in (403, 429, 503) or any(m in low[:6000] for m in BLOCK_MARKERS)
    return {
        "text_chars": len(text),
        "odds_numbers": len(ODDS_RE.findall(text)),
        "clubs_found": clubs,
        "books_found": books,
        "img_alts_sample": alts[:40],
        "blocked": blocked,
    }


def verdict_for(status, a, require_books):
    if a["blocked"]:
        return "BLOCKED"
    if status is None:
        return "ERROR"
    if status >= 400:
        return "HTTP_ERROR"
    if a["odds_numbers"] < 20 or len(a["clubs_found"]) < 3:
        return "NO_DATA"
    if require_books and not a["books_found"]:
        return "DATA_NO_BOOKS"
    return "PASS"


def score_json(text):
    low = text.lower()
    hits = sum(1 for k in JSON_HINT_KEYS if k in low)
    nums = len(ODDS_RE.findall(text))
    books = sorted(n for n, pat in BOOKS.items() if re.search(pat, text, re.I))
    score = hits * 2 + min(nums, 50) / 5 + 5 * len(books) + (3 if len(text) > 3000 else 0)
    return round(score, 1), nums, books


# ---------------------------------------------------------------- tier 1: HTTP
def tier_http(site, label, url):
    res = {"site": site["key"], "label": label, "url": url, "tier": "http", "started": utcnow()}
    t0 = time.time()
    try:
        from scrapling.fetchers import Fetcher
        try:
            page = Fetcher.get(url, stealthy_headers=True, impersonate="chrome", timeout=HTTP_TIMEOUT_S)
        except Exception:
            page = Fetcher.get(url, timeout=HTTP_TIMEOUT_S)
        status = getattr(page, "status", None)
        markup = page_html(page)
        a = analyze(markup, status)
        res.update(a)
        res["status"] = status
        res["verdict"] = verdict_for(status, a, site["require_books"])
        save_text(OUT / site["key"] / f"{label}_http.html", markup)
    except Exception as exc:  # a failure is a result
        res.update(status=None, verdict="ERROR", error=f"{type(exc).__name__}: {exc}")
    res["seconds"] = round(time.time() - t0, 1)
    return res


# ---------------------------------------------------------------- tier 2: browser
def make_action(site, label, log, shot_path):
    def action(page):
        # 1) cookie / consent banners
        for name in ("Accept all", "Accept", "I agree", "Agree", "Got it", "OK"):
            try:
                page.get_by_role("button", name=re.compile(rf"^\s*{re.escape(name)}\s*$", re.I)).first.click(timeout=1500)
                log.append(f"consent: clicked '{name}'")
                break
            except Exception:
                continue

        # 2) Oddspedia: switch the Odds toggle on and measure the effect
        if site["toggle"]:
            def count_numbers():
                try:
                    return len(ODDS_RE.findall(page.inner_text("body")))
                except Exception:
                    return -1

            before = count_numbers()
            attempts = [
                ("text=Odds", lambda: page.get_by_text(re.compile(r"^\s*Odds\s*$", re.I)).first.click(timeout=3000)),
                ("css odds switch", lambda: page.locator("[class*='odds' i][class*='switch' i], [class*='odds' i][class*='toggle' i]").first.click(timeout=3000)),
                ("role=switch", lambda: page.get_by_role("switch").first.click(timeout=3000)),
            ]
            for name, fn in attempts:
                try:
                    fn()
                    page.wait_for_timeout(2500)
                    after = count_numbers()
                    log.append(f"toggle via {name}: odds-like numbers {before} -> {after}")
                    if after > before:
                        break
                except Exception as exc:
                    log.append(f"toggle via {name}: failed ({type(exc).__name__})")

        # 3) scroll so lazy-loaded fixture rows request their data
        for _ in range(6):
            try:
                page.mouse.wheel(0, 2500)
                page.wait_for_timeout(800)
            except Exception:
                break

        try:
            page.screenshot(path=str(shot_path), full_page=False)
            log.append("screenshot saved")
        except Exception as exc:
            log.append(f"screenshot failed ({type(exc).__name__})")
        return page

    return action


def collect_xhr(session, prev_count, listener_store):
    """JSON responses seen while loading: session.network if present, plus a
    page.on('response') listener as a safety net. Returns (items, api, total)."""
    items, api, total = [], "none", prev_count
    try:
        everything = list(session.network.search(limit=None))
        api = "session.network"
        total = len(everything)
        for r in everything[prev_count:]:
            body = to_text(getattr(r, "body", b""))
            if body.lstrip()[:1] in ("{", "["):
                items.append({"url": to_text(getattr(r, "url", "")), "status": getattr(r, "status", None), "body": body})
    except Exception:
        pass
    if listener_store:
        api = api + "+listener" if api != "none" else "listener"
        seen = {(i["url"], len(i["body"])) for i in items}
        for r in listener_store:
            if (r["url"], len(r["body"])) not in seen:
                items.append(r)
    return items, api, total


def tier_browser(site, targets, results):
    try:
        from scrapling.fetchers import StealthySession
    except Exception as exc:
        for label, url in targets:
            results.append({"site": site["key"], "label": label, "url": url, "tier": "browser",
                            "verdict": "ERROR", "error": f"scrapling import failed: {exc}"})
        return

    recording = True
    try:
        session_cm = StealthySession(headless=True, record_requests=True, solve_cloudflare=True)
    except Exception:
        recording = False
        session_cm = StealthySession(headless=True)

    listener_store = []

    def setup(page):
        def on_response(resp):
            try:
                ctype = (resp.headers or {}).get("content-type", "")
                if "json" in ctype.lower():
                    listener_store.append({"url": resp.url, "status": resp.status, "body": resp.text()[:2_000_000]})
            except Exception:
                pass
        page.on("response", on_response)
        return page

    with session_cm as session:
        prev_count = 0
        for label, url in targets:
            # Toggle sites need CSS to stay intact, so try resources ON first.
            order = [False, True] if site["toggle"] else [True, False]
            for disable in order:
                res = {"site": site["key"], "label": label, "url": url, "tier": "browser",
                       "attempt": f"disable_resources={disable}", "recording": recording, "started": utcnow()}
                log = []
                shot = OUT / site["key"] / f"{label}_browser_dr{int(disable)}.png"
                shot.parent.mkdir(parents=True, exist_ok=True)
                listener_store.clear()
                t0 = time.time()
                try:
                    action = make_action(site, label, log, shot)
                    kwargs = dict(network_idle=True, timeout=BROWSER_TIMEOUT_MS, wait=2000,
                                  disable_resources=disable, page_action=action)
                    try:
                        page = session.fetch(url, page_setup=setup, **kwargs)
                    except TypeError:
                        page = session.fetch(url, **kwargs)
                    status = getattr(page, "status", None)
                    markup = page_html(page)
                    a = analyze(markup, status)
                    res.update(a)
                    res["status"] = status
                    res["verdict"] = verdict_for(status, a, site["require_books"])
                    save_text(OUT / site["key"] / f"{label}_browser_dr{int(disable)}.html", markup)

                    items, api, prev_count = collect_xhr(session, prev_count, listener_store)
                    scored = []
                    for it in items:
                        sc, nums, books = score_json(it["body"])
                        scored.append({"url": it["url"][:220], "status": it["status"], "bytes": len(it["body"]),
                                       "score": sc, "odds_numbers": nums, "books": books,
                                       "preview": it["body"][:200], "_body": it["body"]})
                    scored.sort(key=lambda x: x["score"], reverse=True)
                    res["network_api"] = api
                    res["xhr_json_total"] = len(scored)
                    for i, cand in enumerate(scored[:MAX_XHR_SAVED]):
                        fname = OUT / site["key"] / f"{label}_xhr{int(disable)}_{i + 1}.json"
                        save_text(fname, cand["_body"])
                        cand["saved_as"] = str(fname.relative_to(OUT))
                    res["xhr_top"] = [{k: v for k, v in c.items() if k != "_body"} for c in scored[:MAX_XHR_SAVED]]
                except Exception as exc:
                    res.update(status=None, verdict="ERROR",
                               error=f"{type(exc).__name__}: {exc}", trace=traceback.format_exc()[-1200:])
                res["seconds"] = round(time.time() - t0, 1)
                res["actions"] = log
                results.append(res)
                if res["verdict"] == "PASS":
                    break


# ---------------------------------------------------------------- report
def render_md(results):
    lines = ["# Odds source probe", "", f"Run at {utcnow()} UTC", "",
             "Verdicts: PASS = fixtures + odds (+ allowlisted books where required). "
             "BLOCKED = site refused us. NO_DATA = page loaded but no odds/fixtures. "
             "DATA_NO_BOOKS = odds present but none of our bookmakers. ERROR = our side failed.", "",
             "| site | page | tier | attempt | verdict | status | sec | odds nums | clubs | books | xhr json |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in results:
        lines.append("| {site} | {label} | {tier} | {att} | **{v}** | {st} | {sec} | {on} | {cl} | {bk} | {xj} |".format(
            site=r["site"], label=r["label"], tier=r["tier"], att=r.get("attempt", "-"),
            v=r.get("verdict"), st=r.get("status"), sec=r.get("seconds"),
            on=r.get("odds_numbers", "-"), cl=len(r.get("clubs_found", [])),
            bk=", ".join(r.get("books_found", [])) or "-", xj=r.get("xhr_json_total", "-")))
    lines += ["", "## Best route per page", ""]
    best = {}
    for r in results:
        if r.get("verdict") == "PASS":
            best.setdefault((r["site"], r["label"]), r)
    for site in SITES:
        for label, _ in site["targets"]:
            if site["key"] not in ONLY and "all" not in ONLY:
                continue
            hit = best.get((site["key"], label))
            lines.append(f"- {site['key']}/{label}: " + (f"PASS via {hit['tier']} {hit.get('attempt', '')}".strip() if hit else "no passing route"))
    lines += ["", "## Hidden JSON endpoints (top 3 per page)", ""]
    for r in results:
        if r.get("xhr_top"):
            lines.append(f"### {r['site']}/{r['label']} ({r.get('attempt')}, via {r.get('network_api')})")
            for c in r["xhr_top"][:3]:
                lines.append(f"- score {c['score']} | {c['bytes']} bytes | books {c['books'] or '-'} | {c['url']}")
            lines.append("")
    lines += ["## Browser actions log", ""]
    for r in results:
        if r.get("actions"):
            lines.append(f"- {r['site']}/{r['label']} ({r.get('attempt')}): " + "; ".join(r["actions"]))
        if r.get("error"):
            lines.append(f"- {r['site']}/{r['label']} {r['tier']} ERROR: {r['error']}")
    return "\n".join(lines) + "\n"


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    results = []
    for site in SITES:
        if "all" not in ONLY and site["key"] not in ONLY:
            continue
        print(f"== {site['key']}", flush=True)
        http_results = {}
        for label, url in site["targets"]:
            r = tier_http(site, label, url)
            results.append(r)
            http_results[label] = r
            print(f"   http {label}: {r.get('verdict')} ({r.get('seconds')}s)", flush=True)
        need = [(l, u) for l, u in site["targets"]
                if FORCE_BROWSER or site["toggle"] or http_results[l].get("verdict") != "PASS"]
        if need:
            try:
                before = len(results)
                tier_browser(site, need, results)
                for r in results[before:]:
                    print(f"   browser {r['label']} [{r.get('attempt')}]: {r.get('verdict')} ({r.get('seconds')}s)", flush=True)
            except Exception as exc:
                results.append({"site": site["key"], "label": "*", "url": "", "tier": "browser",
                                "verdict": "ERROR", "error": f"{type(exc).__name__}: {exc}"})
                print(f"   browser tier crashed: {exc}", flush=True)

    (OUT / "report.json").write_text(json.dumps(results, indent=2, ensure_ascii=False))
    md = render_md(results)
    (OUT / "report.md").write_text(md)
    print("\n" + md)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
