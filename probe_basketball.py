#!/usr/bin/env python3
"""
probe_basketball.py - READ-ONLY probe: can OddsPortal give us NBA odds per bookmaker?

Flow (the same two levels a visitor sees):
  1. date page   https://www.oddsportal.com/basketball/<YYYY-MM-DD>/   -> list of games (NBA?)
  2. match page  one NBA game found on that page (fallback: a Euroleague game)
                 -> per-bookmaker table, tabs Home/Away, Over/Under, Asian Handicap

It records EVERY xhr/fetch response (name, status, size, JSON or not, looks-encoded?),
the bookmaker names visible on the match page for each tab, screenshots, and whether the
XHR feeds can be replayed with plain fast HTTP using the browser cookies.

No D1, no secrets. Affiliate links are never printed. The report is rewritten after every
step, so a timeout never loses what was already learned.

Output (out/probe_op/): report.md (paste this), report.json, screenshots *.png, feeds/*.txt
Environment: PROBEOP_OUT (default out/probe_op), PROBEOP_DEADLINE_MIN (default 15)
"""
import json
import os
import re
import sys
import time
import traceback
from collections import Counter, OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

OUT = Path(os.environ.get("PROBEOP_OUT", "out/probe_op"))
DEADLINE = time.time() + 60 * int(os.environ.get("PROBEOP_DEADLINE_MIN", "15"))
BASE = "https://www.oddsportal.com"
BROWSER_TIMEOUT_MS = 90_000
HTTP_TIMEOUT_S = 30
MAX_BODY = 1_500_000
MAX_REPORT = 14000

BOOKS = ["1xBet", "22Bet", "Melbet", "Betway", "Betika", "SportyBet", "SportPesa", "BetPawa", "Mozzart",
         "Odibets", "MSport", "Bet9ja", "BetKing", "Stake", "bet365", "888sport", "bet-at-home", "BetFury",
         "Pinnacle", "Betano", "Unibet", "Betsson", "Marathonbet", "Parimatch", "Bwin", "William Hill",
         "Ladbrokes", "Betfair", "Dafabet", "Bodog"]
MATCH_RE = re.compile(r"^/basketball/[a-z0-9-]+/[a-z0-9-]+/[a-z0-9-]+-[A-Za-z0-9]{8}/?(#.*)?$")
TABS = ["Home/Away", "Over/Under", "Asian Handicap", "1X2"]
CONSENT = ["I Accept", "Accept all", "Accept", "I agree", "Agree"]

REPORT = {"started": None, "steps": [], "xhr": [], "date_pages": [], "match_pages": [], "replay": [], "errors": []}


def utcnow():
    return datetime.now(timezone.utc)


def left():
    return DEADLINE - time.time()


def to_text(v):
    if v is None:
        return ""
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).decode("utf-8", "replace")
    return str(v)


def collapse(t, n):
    return re.sub(r"\s+", " ", to_text(t)).strip()[:n]


def save_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(to_text(text).encode("utf-8", "replace")[:MAX_BODY])


# ---------------------------------------------------------------- pure helpers (unit tested)
def books_in_text(text):
    low = to_text(text).lower()
    return sorted({b for b in BOOKS if b.lower() in low})


def classify_body(text):
    """json? top keys? looks like an encoded/encrypted blob?"""
    t = to_text(text).strip()
    out = {"bytes": len(t), "json": False, "keys": None, "encoded": False, "head": collapse(t, 90)}
    try:
        data = json.loads(t)
        out["json"] = True
        out["keys"] = sorted(data.keys())[:12] if isinstance(data, dict) else "list"
        return out
    except Exception:
        pass
    if len(t) > 100 and re.fullmatch(r"[A-Za-z0-9+/=:_\-\s]+", t[:400] or "x") and " " not in t[:200]:
        out["encoded"] = True
    return out


def pick_match_links(hrefs):
    paths, seen = [], set()
    for h in hrefs or []:
        p = urlparse(h).path if h.startswith("http") else h
        p = p.split("#")[0]
        if MATCH_RE.match(p) and "/h2h/" not in p and p not in seen:
            seen.add(p)
            paths.append(p)
    nba = [p for p in paths if "/usa/nba/" in p]
    return nba, paths


def xhr_name(url):
    path = urlparse(url).path.rstrip("/")
    return "/".join(path.split("/")[-2:]) if path else url[:60]


def render_md():
    R = REPORT
    L = ["# OddsPortal basketball probe", "", f"Started {R['started']} UTC; {int(max(left(), 0))} s of budget left", ""]
    L.append("## 1. Verdict facts")
    for d in R["date_pages"]:
        L.append(f"- date page {d.get('url')}: status {d.get('status')}, title {d.get('title')!r}, NBA text seen: {d.get('nba_in_text')}, "
                 f"NBA match links: {d.get('nba_links')}, all basketball match links: {d.get('all_links')}, cloudflare: {d.get('cf')}")
    for m in R["match_pages"]:
        L.append(f"- match page {m.get('url')}: status {m.get('status')}, bookmakers seen overall: {m.get('books_all')}")
        for tab, info in (m.get("tabs") or {}).items():
            L.append(f"    - tab {tab}: clicked={info.get('clicked')}, bookmakers={info.get('books')}, new xhr={info.get('new_xhr')}")
    ours = {"1xBet", "22Bet", "Melbet", "Betway", "Betika", "SportyBet", "SportPesa", "BetPawa", "Mozzart", "Odibets", "MSport", "Bet9ja", "BetKing"}
    seen = set()
    for m in R["match_pages"]:
        seen |= set(m.get("books_all") or [])
    L.append(f"- bookmakers from our list seen on match pages: {sorted(seen & ours) or 'none'}")
    L.append("")
    L.append("## 2. XHR / fetch calls (all pages)")
    L.append("| call | page | status | count | max bytes | json | looks encoded | head |")
    L.append("|---|---|---|---|---|---|---|---|")
    agg = OrderedDict()
    for x in R["xhr"]:
        k = (xhr_name(x["url"]), x["page"])
        a = agg.setdefault(k, {"status": set(), "n": 0, "bytes": 0, "json": False, "enc": False, "head": ""})
        a["status"].add(x["status"])
        a["n"] += 1
        if x["bytes"] >= a["bytes"]:
            a["bytes"] = x["bytes"]
            a["json"] = x["json"]
            a["enc"] = x["encoded"]
            a["head"] = x["head"]
    for (name, page), a in list(agg.items())[:60]:
        L.append(f"| `{name}` | {page} | {','.join(str(s) for s in sorted(a['status']))} | {a['n']} | {a['bytes']} | "
                 f"{a['json']} | {a['enc']} | {a['head'][:50].replace('|', '/')} |")
    L.append("")
    L.append("## 3. Replay with plain fast HTTP (cookies from the browser)")
    for r in R["replay"]:
        L.append(f"- {r}")
    if not R["replay"]:
        L.append("- not run")
    L.append("")
    L.append("## 4. Page details")
    for d in R["date_pages"]:
        L.append(f"- date page text sample: {d.get('text')}")
        L.append(f"  - NBA snippet: {d.get('nba_snippet')}")
        L.append(f"  - first links: {d.get('links_sample')}")
    for m in R["match_pages"]:
        L.append(f"- match page text sample: {m.get('text')}")
    L.append("")
    L.append("## 5. Steps and errors")
    for s in R["steps"][-40:]:
        L.append(f"- {s}")
    for e in R["errors"][-10:]:
        L.append(f"- ERROR {e}")
    text = "\n".join(L) + "\n"
    return text[:MAX_REPORT] + ("\n...(truncated)\n" if len(text) > MAX_REPORT else "")


def write_report():
    try:
        OUT.mkdir(parents=True, exist_ok=True)
        md = render_md()
        (OUT / "report.md").write_text(md, encoding="utf-8")
        (OUT / "report.json").write_text(json.dumps(REPORT, ensure_ascii=False, default=str, indent=1)[:2_000_000], encoding="utf-8")
        return md
    except Exception as exc:
        print("report write failed", exc, flush=True)
        return ""


def step(msg):
    REPORT["steps"].append(f"{utcnow().strftime('%H:%M:%S')} {msg}")
    print(msg, flush=True)
    write_report()


# ---------------------------------------------------------------- browser parts
class Recorder:
    def __init__(self, label):
        self.label = label
        self.items = []

    def attach(self, page):
        def on_response(resp):
            try:
                rtype = ""
                try:
                    rtype = resp.request.resource_type
                except Exception:
                    pass
                ctype = (resp.headers or {}).get("content-type", "").lower()
                if rtype not in ("xhr", "fetch") and "json" not in ctype:
                    return
                if "oddsportal" not in resp.url:
                    return
                try:
                    body = resp.text()
                except Exception:
                    body = ""
                info = classify_body(body)
                info.update({"url": resp.url, "status": resp.status, "page": self.label})
                self.items.append(info)
                REPORT["xhr"].append(info)
                if body:
                    save_text(OUT / "feeds" / f"{self.label}_{len(self.items):02d}_{re.sub(r'[^A-Za-z0-9]+', '_', xhr_name(resp.url))[:40]}.txt", body)
            except Exception:
                pass
        page.on("response", on_response)


def accept_cookies(page, log):
    for name in CONSENT:
        try:
            page.get_by_role("button", name=re.compile(rf"^\s*{re.escape(name)}\s*$", re.I)).first.click(timeout=2000)
            log.append(f"consent clicked '{name}'")
            return True
        except Exception:
            continue
    log.append("no consent button clicked")
    return False


def make_fetch(session, url, label, action):
    rec = Recorder(label)

    def setup(page):
        rec.attach(page)
        return page

    kwargs = dict(network_idle=True, timeout=BROWSER_TIMEOUT_MS, wait=2000, page_action=action)
    try:
        page = session.fetch(url, page_setup=setup, **kwargs)
    except TypeError:
        page = session.fetch(url, **kwargs)
    return page, rec


def date_page(session, date_str, state):
    url = f"{BASE}/basketball/{date_str}/"
    d = {"url": url}
    REPORT["date_pages"].append(d)

    def action(page):
        log = []
        try:
            accept_cookies(page, log)
            page.wait_for_timeout(4000)
            for _ in range(4):
                page.mouse.wheel(0, 2200)
                page.wait_for_timeout(1200)
            try:
                page.screenshot(path=str(OUT / f"date_{date_str}.png"), full_page=False)
            except Exception as exc:
                log.append(f"screenshot failed {type(exc).__name__}")
            text = page.inner_text("body")
            d["text"] = collapse(text, 700)
            i = text.find("NBA")
            d["nba_in_text"] = i >= 0
            d["nba_snippet"] = collapse(text[i:i + 700], 600) if i >= 0 else None
            d["title"] = page.title()
            hrefs = page.evaluate("Array.from(document.querySelectorAll('a[href]')).map(a => a.href)")
            nba, allm = pick_match_links(hrefs)
            d["nba_links"] = len(nba)
            d["all_links"] = len(allm)
            d["links_sample"] = (nba or allm)[:6]
            state["nba"] = nba
            state["all"] = allm
            state["cookies"] = page.context.cookies()
            state["ua"] = page.evaluate("navigator.userAgent")
            d["cf"] = bool(re.search(r"just a moment|performing security verification", text, re.I))
        except Exception as exc:
            REPORT["errors"].append(f"date page action {type(exc).__name__}: {exc}")
        d["log"] = log
        return page

    t0 = time.time()
    page, rec = make_fetch(session, url, f"date{date_str}", action)
    d["status"] = getattr(page, "status", None)
    d["seconds"] = round(time.time() - t0, 1)
    step(f"date page {date_str}: status {d['status']}, {d['seconds']} s, nba links {d.get('nba_links')}, xhr {len(rec.items)}")


def match_page(session, path, state):
    url = BASE + path if path.startswith("/") else path
    m = {"url": url, "tabs": {}}
    REPORT["match_pages"].append(m)
    holder = {}

    def action(page):
        log = []
        try:
            accept_cookies(page, log)
            page.wait_for_timeout(4000)
            rec = holder["rec"]
            base_text = page.inner_text("body")
            m["text"] = collapse(base_text, 900)
            m["books_all"] = books_in_text(base_text)
            m["tabs"]["(default)"] = {"clicked": True, "books": books_in_text(base_text), "new_xhr": len(rec.items)}
            try:
                page.screenshot(path=str(OUT / "match_default.png"))
            except Exception:
                pass
            for tab in TABS:
                if left() < 60:
                    break
                before = len(rec.items)
                try:
                    page.get_by_text(re.compile(rf"^\s*{re.escape(tab)}\s*$", re.I)).first.click(timeout=2500)
                    page.wait_for_timeout(3500)
                    text = page.inner_text("body")
                    m["tabs"][tab] = {"clicked": True, "books": books_in_text(text), "new_xhr": len(rec.items) - before}
                    m["books_all"] = sorted(set(m["books_all"]) | set(books_in_text(text)))
                    try:
                        page.screenshot(path=str(OUT / f"match_{re.sub(r'[^A-Za-z0-9]+', '_', tab)}.png"))
                    except Exception:
                        pass
                except Exception as exc:
                    m["tabs"][tab] = {"clicked": False, "books": [], "new_xhr": 0, "err": type(exc).__name__}
            state["cookies"] = page.context.cookies()
            state["ua"] = page.evaluate("navigator.userAgent")
        except Exception as exc:
            REPORT["errors"].append(f"match page action {type(exc).__name__}: {exc}")
        m["log"] = log
        return page

    rec = Recorder("match")
    holder["rec"] = rec

    def setup(page):
        rec.attach(page)
        return page

    kwargs = dict(network_idle=True, timeout=BROWSER_TIMEOUT_MS, wait=2000, page_action=action)
    t0 = time.time()
    try:
        page = session.fetch(url, page_setup=setup, **kwargs)
    except TypeError:
        page = session.fetch(url, **kwargs)
    m["status"] = getattr(page, "status", None)
    step(f"match page: status {m['status']}, {round(time.time() - t0, 1)} s, books {m.get('books_all')}, xhr {len(rec.items)}")


def replay(state):
    if not state.get("cookies"):
        REPORT["replay"].append("no cookies captured, skipped")
        return
    try:
        from scrapling.fetchers import Fetcher
    except Exception as exc:
        REPORT["replay"].append(f"scrapling import failed: {exc}")
        return
    cands = sorted([x for x in REPORT["xhr"] if x["bytes"] > 500 and x["status"] == 200], key=lambda x: -x["bytes"])
    seen, picked = set(), []
    for x in cands:
        if xhr_name(x["url"]) not in seen:
            seen.add(xhr_name(x["url"]))
            picked.append(x)
        if len(picked) == 4:
            break
    cookies = {c["name"]: c["value"] for c in state["cookies"]}
    for x in picked:
        if left() < 30:
            break
        try:
            t0 = time.time()
            r = Fetcher.get(x["url"], cookies=cookies, impersonate="chrome", timeout=HTTP_TIMEOUT_S,
                            headers={"User-Agent": state.get("ua") or "", "Referer": BASE + "/"})
            body = to_text(getattr(r, "body", b""))
            info = classify_body(body)
            REPORT["replay"].append(f"{xhr_name(x['url'])}: status {getattr(r, 'status', None)}, {info['bytes']} bytes (browser saw {x['bytes']}), "
                                    f"json={info['json']}, encoded={info['encoded']}, {round(time.time() - t0, 1)} s")
        except Exception as exc:
            REPORT["replay"].append(f"{xhr_name(x['url'])}: {type(exc).__name__}: {exc}")
    write_report()


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    REPORT["started"] = utcnow().isoformat(timespec="seconds")
    state = {}
    try:
        from scrapling.fetchers import StealthySession
    except Exception as exc:
        REPORT["errors"].append(f"scrapling import failed: {exc}")
        write_report()
        print(render_md())
        return 0
    try:
        try:
            cm = StealthySession(headless=True, solve_cloudflare=True)
        except Exception:
            cm = StealthySession(headless=True)
        with cm as session:
            today = utcnow().date()
            for offset in (1, 0):
                if left() < 240:
                    break
                try:
                    date_page(session, (today + timedelta(days=offset)).isoformat(), state)
                except Exception as exc:
                    REPORT["errors"].append(f"date page {offset}: {type(exc).__name__}: {exc}")
                    write_report()
                if state.get("nba"):
                    break
            target = (state.get("nba") or state.get("all") or [None])[0]
            if target and left() > 180:
                try:
                    match_page(session, target, state)
                except Exception as exc:
                    REPORT["errors"].append(f"match page: {type(exc).__name__}: {exc}\n{traceback.format_exc()[-400:]}")
                    write_report()
            else:
                step("no match link found or no time left, match page skipped")
        replay(state)
    except Exception as exc:
        REPORT["errors"].append(f"fatal {type(exc).__name__}: {exc}\n{traceback.format_exc()[-800:]}")
    md = write_report()
    print("\n" + md)
    gh = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh:
        with open(gh, "a", encoding="utf-8") as fh:
            fh.write(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
