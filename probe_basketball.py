#!/usr/bin/env python3
"""
probe_basketball.py - READ-ONLY probe: where can we get basketball (NBA) odds per bookmaker?

Parts (the report is rewritten after every step, so a timeout never loses what was learned):
  A. Oddspedia  /basketball/odds  -> click Basketball if needed, scroll in small steps,
                record EVERY api call (full URL + query params) and which scroll step triggered it.
  B. Oddspedia  one NBA match page -> scroll, list tabs/buttons, click odds-like tabs,
                record calls and bookmaker names seen after each action.
  C. Replay     the biggest odds-like calls with plain fast HTTP (browser cookies), plus UG/KE/NG
                variants if the call has a country/region/geo parameter.
  D. Feeds      plain HTTP guesses at bookmaker feeds (1xBet family, Betika, SportyBet).
                These URLs are GUESSES from memory: 200+JSON means alive from this IP;
                anything else means "blocked or wrong guess", not "does not exist".

Optional proxy: set PROBEBB_PROXY (e.g. http://user:pass@host:port). Credentials are never printed.
With a proxy the browser also skips images/fonts to save data (PROBEBB_LEAN=1, default when proxy set).

No D1, no secrets used. Affiliate/outbound URLs are masked in the report.
Output (out/probe_bb/): report.md (paste this), report.json, screenshots *.png, feeds/*.txt
Environment: PROBEBB_OUT, PROBEBB_DEADLINE_MIN (default 20), PROBEBB_PROXY, PROBEBB_LEAN
"""
import json
import os
import re
import sys
import time
import traceback
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse, parse_qsl, urlencode, urlsplit, urlunsplit

OUT = Path(os.environ.get("PROBEBB_OUT", "out/probe_bb"))
DEADLINE = time.time() + 60 * int(os.environ.get("PROBEBB_DEADLINE_MIN", "20"))
PROXY = (os.environ.get("PROBEBB_PROXY") or "").strip() or None
LEAN = os.environ.get("PROBEBB_LEAN", "1" if PROXY else "0") == "1"
BASE = "https://oddspedia.com"
BROWSER_TIMEOUT_MS = 120_000
HTTP_TIMEOUT_S = 30
MAX_BODY = 1_500_000
MAX_REPORT = 15000
SCROLL_STEPS = 10
SCROLL_PX = 1400

BOOKS = ["1xBet", "22Bet", "Melbet", "Betway", "Betika", "SportyBet", "SportPesa", "BetPawa", "Mozzart",
         "Odibets", "MSport", "Bet9ja", "BetKing", "Stake", "bet365", "888sport", "Pinnacle", "Betano",
         "Unibet", "Betsson", "Marathonbet", "Parimatch", "Bwin", "William Hill", "Ladbrokes", "Betfair",
         "Dafabet", "Bodog", "BetMGM", "DraftKings", "FanDuel", "Caesars"]
OURS = {"1xBet", "22Bet", "Melbet", "Betway", "Betika", "SportyBet", "SportPesa", "BetPawa", "Mozzart",
        "Odibets", "MSport", "Bet9ja", "BetKing"}
MATCH_RE = re.compile(r"^/basketball/[a-z0-9-]+-\d{4,}/?$")
TAB_WORDS = re.compile(r"odds|offer|bookmaker|money|winner|moneyline|handicap|spread|total|over|compare", re.I)
CONSENT = ["I Accept", "Accept all", "Accept", "I agree", "Agree", "Got it", "OK"]
GEO_KEYS = re.compile(r"geo|country|region|location|lang|locale", re.I)

REPORT = {"started": None, "proxy": "on" if PROXY else "off", "lean": LEAN, "steps": [], "calls": [],
          "pages": [], "scroll": [], "match": {}, "replay": [], "feeds": [], "errors": [], "bytes_all": 0}


# ---------------------------------------------------------------- small helpers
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


def mask_urls(t):
    return re.sub(r"https?://[^\s\"'<>]+", "<url>", to_text(t))


def save_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(to_text(text).encode("utf-8", "replace")[:MAX_BODY])


def books_in_text(text):
    low = to_text(text).lower()
    return sorted({b for b in BOOKS if b.lower() in low})


def classify_body(text):
    t = to_text(text).strip()
    out = {"bytes": len(t), "json": False, "keys": None, "item_keys": None, "head": collapse(mask_urls(t), 110)}
    try:
        data = json.loads(t)
    except Exception:
        return out
    out["json"] = True
    if isinstance(data, dict):
        out["keys"] = sorted(data.keys())[:12]
        inner = data.get("data")
        if isinstance(inner, list) and inner and isinstance(inner[0], dict):
            out["item_keys"] = sorted(inner[0].keys())[:14]
        elif isinstance(inner, dict):
            out["item_keys"] = sorted(inner.keys())[:14]
    elif isinstance(data, list):
        out["keys"] = "list"
        if data and isinstance(data[0], dict):
            out["item_keys"] = sorted(data[0].keys())[:14]
    return out


def call_name(url):
    return urlparse(url).path.rstrip("/") or url[:60]


def pick_links(hrefs):
    paths, seen = [], set()
    for h in hrefs or []:
        p = (urlparse(h).path if h.startswith("http") else h).split("#")[0]
        if MATCH_RE.match(p) and p not in seen:
            seen.add(p)
            paths.append(p)
    return paths


def with_param(url, key, value):
    sp = urlsplit(url)
    q = [(k, (value if k == key else v)) for k, v in parse_qsl(sp.query, keep_blank_values=True)]
    return urlunsplit((sp.scheme, sp.netloc, sp.path, urlencode(q), sp.fragment))


def geo_params(url):
    return [k for k, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True) if GEO_KEYS.search(k)]


# ---------------------------------------------------------------- report
def render_md():
    R = REPORT
    L = ["# Basketball probe (Oddspedia + bookmaker feeds)", "",
         f"Started {R['started']} UTC; proxy {R['proxy']}; lean mode {R['lean']}; {int(max(left(), 0))} s of budget left; "
         f"approx data downloaded by the browser: {round(R['bytes_all'] / 1e6, 2)} MB", ""]
    L.append("## 1. Facts")
    for p in R["pages"]:
        L.append(f"- {p.get('label')}: url {p.get('url')} -> final {p.get('final_url')}, status {p.get('status')}, "
                 f"{p.get('seconds')} s, title {p.get('title')!r}, cloudflare text left: {p.get('cf')}, "
                 f"NBA text: {p.get('nba')}, match links: {p.get('links')}, basketball clicked: {p.get('clicked')}")
    m = R["match"]
    if m:
        L.append(f"- NBA match {m.get('url')}: bookmakers seen {m.get('books')} ; ours seen {sorted(set(m.get('books') or []) & OURS) or 'none'}")
        L.append(f"  - tabs/buttons found: {m.get('tabs_found')}")
        L.append(f"  - clicked: {m.get('clicked')}")
    L.append("")
    L.append("## 2. Calls recorded (grouped by path; full URL of the biggest one)")
    L.append("| path | page | status | n | max bytes | json | top keys | item keys | triggered by |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    agg = OrderedDict()
    for c in R["calls"]:
        k = (call_name(c["url"]), c["page"])
        a = agg.setdefault(k, {"st": set(), "n": 0, "best": c, "by": set()})
        a["st"].add(c["status"])
        a["n"] += 1
        a["by"].add(c.get("during", ""))
        if c["bytes"] >= a["best"]["bytes"]:
            a["best"] = c
    for (name, page), a in list(agg.items())[:60]:
        b = a["best"]
        L.append(f"| `{name}` | {page} | {','.join(str(s) for s in sorted(a['st']))} | {a['n']} | {b['bytes']} | {b['json']} | "
                 f"{b.get('keys')} | {b.get('item_keys')} | {', '.join(sorted(x for x in a['by'] if x))[:60]} |")
    L.append("")
    L.append("### Full URLs of the biggest JSON calls")
    big = sorted([c for c in R["calls"] if c["json"] and c["status"] == 200], key=lambda c: -c["bytes"])
    seen = set()
    for c in big:
        if call_name(c["url"]) in seen:
            continue
        seen.add(call_name(c["url"]))
        L.append(f"- ({c['page']}, {c['bytes']} B) {c['url'][:400]}")
        L.append(f"    head: {c['head']}")
        if len(seen) >= 12:
            break
    L.append("")
    L.append("## 3. Scroll log (what each step loaded)")
    for s in R["scroll"][-45:]:
        L.append(f"- {s}")
    L.append("")
    L.append("## 4. Replay with plain fast HTTP")
    for r in R["replay"] or ["not run"]:
        L.append(f"- {r}")
    L.append("")
    L.append("## 5. Bookmaker feed guesses (plain HTTP)")
    for r in R["feeds"] or ["not run"]:
        L.append(f"- {r}")
    L.append("")
    L.append("## 6. Steps and errors")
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
        self.during = ""

    def attach(self, page):
        def on_response(resp):
            try:
                try:
                    clen = int((resp.headers or {}).get("content-length", "0") or 0)
                except Exception:
                    clen = 0
                REPORT["bytes_all"] += clen
                rtype = ""
                try:
                    rtype = resp.request.resource_type
                except Exception:
                    pass
                ctype = (resp.headers or {}).get("content-type", "").lower()
                if rtype not in ("xhr", "fetch") and "json" not in ctype:
                    return
                if "oddspedia" not in resp.url:
                    return
                try:
                    body = resp.text()
                except Exception:
                    body = ""
                info = classify_body(body)
                info.update({"url": resp.url, "status": resp.status, "page": self.label, "during": self.during})
                self.items.append(info)
                REPORT["calls"].append(info)
                if body:
                    safe = re.sub(r"[^A-Za-z0-9]+", "_", call_name(resp.url))[-40:]
                    save_text(OUT / "feeds" / f"{self.label}_{len(self.items):03d}_{safe}.txt", body)
            except Exception:
                pass
        page.on("response", on_response)


def accept_cookies(page):
    for name in CONSENT:
        try:
            page.get_by_role("button", name=re.compile(rf"^\s*{re.escape(name)}\s*$", re.I)).first.click(timeout=1500)
            return name
        except Exception:
            continue
    return None


def wait_cloudflare(page, max_s=150):
    """Wait until the Cloudflare interstitial text is gone. Returns seconds waited and whether it cleared."""
    t0 = time.time()
    while time.time() - t0 < max_s and left() > 60:
        try:
            text = page.inner_text("body")
        except Exception:
            text = ""
        if not re.search(r"just a moment|performing security verification|verify you are human", text, re.I):
            return round(time.time() - t0, 1), True
        page.wait_for_timeout(3000)
    return round(time.time() - t0, 1), False


def scroll_steps(page, rec, label, steps=SCROLL_STEPS):
    """Scroll in small steps; after each step log new calls and bookmakers seen. Stops after 3 quiet steps at page end."""
    quiet = 0
    last_h = 0
    all_books = set()
    for i in range(1, steps + 1):
        if left() < 60:
            break
        rec.during = f"{label} step {i}"
        before = len(rec.items)
        try:
            page.mouse.wheel(0, SCROLL_PX)
        except Exception:
            pass
        page.wait_for_timeout(1500)
        try:
            page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
        try:
            h = page.evaluate("document.body.scrollHeight")
            text = page.inner_text("body")
        except Exception:
            h, text = 0, ""
        books = books_in_text(text)
        all_books |= set(books)
        new = rec.items[before:]
        REPORT["scroll"].append(f"{label} step {i}: height {h}, new calls {len(new)} "
                                f"{[call_name(x['url']).split('/')[-1] for x in new][:5]}, bookmakers visible {books}")
        quiet = quiet + 1 if (not new and h == last_h) else 0
        last_h = h
        if quiet >= 3:
            break
    rec.during = ""
    return sorted(all_books)


def fetch_page(session, url, label, action, holder):
    rec = Recorder(label)
    holder["rec"] = rec  # must exist BEFORE the browser runs page_action

    def setup(page):
        rec.attach(page)
        return page

    kwargs = dict(network_idle=False, timeout=BROWSER_TIMEOUT_MS, wait=1500, page_action=action)
    try:
        return session.fetch(url, page_setup=setup, **kwargs), rec
    except TypeError:
        return session.fetch(url, **kwargs), rec


def shot(page, name):
    try:
        page.screenshot(path=str(OUT / f"{name}.png"), full_page=False)
    except Exception:
        pass


def part_a(session, state):
    url = f"{BASE}/basketball/odds"
    d = {"label": "A oddspedia basketball", "url": url}
    REPORT["pages"].append(d)
    holder = {}

    def action(page):
        try:
            holder["rec"].during = "load"
            accept_cookies(page)
            waited, cleared = wait_cloudflare(page)
            d["cf"] = not cleared
            d["cf_wait_s"] = waited
            page.wait_for_timeout(2500)
            d["final_url"] = page.url
            d["title"] = page.title()
            clicked = False
            if "basketball" not in page.url.lower():
                for how in ("link", "text"):
                    try:
                        if how == "link":
                            page.get_by_role("link", name=re.compile(r"basketball", re.I)).first.click(timeout=4000)
                        else:
                            page.get_by_text(re.compile(r"^\s*basketball\s*$", re.I)).first.click(timeout=4000)
                        clicked = True
                        break
                    except Exception:
                        continue
                page.wait_for_timeout(4000)
            d["clicked"] = clicked
            d["final_url"] = page.url
            shot(page, "A_before_scroll")
            books = scroll_steps(page, holder["rec"], "A")
            shot(page, "A_after_scroll")
            text = page.inner_text("body")
            d["nba"] = "NBA" in text
            i = text.find("NBA")
            d["nba_snippet"] = collapse(text[i:i + 500], 400) if i >= 0 else None
            hrefs = page.evaluate("Array.from(document.querySelectorAll('a[href]')).map(a => a.href)")
            links = pick_links(hrefs)
            d["links"] = len(links)
            state["links"] = links
            d["books"] = books
            state["cookies"] = page.context.cookies()
            state["ua"] = page.evaluate("navigator.userAgent")
        except Exception as exc:
            REPORT["errors"].append(f"part A action {type(exc).__name__}: {exc}")
        return page

    t0 = time.time()
    page, rec = fetch_page(session, url, "A", action, holder)
    d["status"] = getattr(page, "status", None)
    d["seconds"] = round(time.time() - t0, 1)
    step(f"part A: status {d['status']}, {d['seconds']} s, final {d.get('final_url')}, calls {len(rec.items)}, links {d.get('links')}")


def part_b(session, state, path):
    url = BASE + path
    m = {"url": url, "clicked": [], "tabs_found": [], "books": []}
    REPORT["match"] = m
    holder = {}

    def action(page):
        try:
            rec = holder["rec"]
            rec.during = "load"
            accept_cookies(page)
            wait_cloudflare(page)
            page.wait_for_timeout(2500)
            shot(page, "B_match_default")
            books = set(scroll_steps(page, rec, "B"))
            try:
                tabs = page.evaluate(
                    "Array.from(document.querySelectorAll('button,[role=tab],a')).map(e => (e.innerText||'').trim())"
                    ".filter(t => t && t.length < 28)")
            except Exception:
                tabs = []
            uniq = list(OrderedDict.fromkeys(tabs))
            m["tabs_found"] = uniq[:60]
            wanted = [t for t in uniq if TAB_WORDS.search(t)][:7]
            for t in wanted:
                if left() < 60:
                    break
                rec.during = f"click {t}"
                before = len(rec.items)
                try:
                    page.get_by_text(re.compile(rf"^\s*{re.escape(t)}\s*$")).first.click(timeout=3000)
                    page.wait_for_timeout(3500)
                    try:
                        page.wait_for_load_state("networkidle", timeout=5000)
                    except Exception:
                        pass
                    text = page.inner_text("body")
                    b = books_in_text(text)
                    books |= set(b)
                    new = rec.items[before:]
                    m["clicked"].append(f"{t}: new calls {[call_name(x['url']).split('/')[-1] for x in new][:5]}, bookmakers {b}")
                    shot(page, "B_tab_" + re.sub(r"[^A-Za-z0-9]+", "_", t)[:20])
                except Exception as exc:
                    m["clicked"].append(f"{t}: failed {type(exc).__name__}")
            rec.during = ""
            m["books"] = sorted(books)
            state["cookies"] = page.context.cookies()
        except Exception as exc:
            REPORT["errors"].append(f"part B action {type(exc).__name__}: {exc}")
        return page

    t0 = time.time()
    page, rec = fetch_page(session, url, "B", action, holder)
    m["status"] = getattr(page, "status", None)
    step(f"part B: status {m['status']}, {round(time.time() - t0, 1)} s, bookmakers {m.get('books')}, calls {len(rec.items)}")


# ---------------------------------------------------------------- plain HTTP parts
def http_get(url, cookies=None, ua=None, referer=None, timeout=HTTP_TIMEOUT_S):
    from scrapling.fetchers import Fetcher
    kw = dict(impersonate="chrome", timeout=timeout)
    headers = {}
    if ua:
        headers["User-Agent"] = ua
    if referer:
        headers["Referer"] = referer
    if headers:
        kw["headers"] = headers
    if cookies:
        kw["cookies"] = cookies
    if PROXY:
        kw["proxy"] = PROXY
    try:
        return Fetcher.get(url, **kw)
    except TypeError:
        kw.pop("proxy", None)
        return Fetcher.get(url, **kw)


def part_c(state):
    if not state.get("cookies"):
        REPORT["replay"].append("no cookies captured, skipped")
        return
    cookies = {c["name"]: c["value"] for c in state["cookies"]}
    cands = sorted([c for c in REPORT["calls"] if c["status"] == 200 and c["bytes"] > 300], key=lambda c: -c["bytes"])
    odds_like = [c for c in cands if re.search(r"odds|match|event|bookmaker|league", call_name(c["url"]), re.I)]
    picked, seen = [], set()
    for c in odds_like + cands:
        n = call_name(c["url"])
        if n not in seen:
            seen.add(n)
            picked.append(c)
        if len(picked) == 5:
            break
    for c in picked:
        if left() < 40:
            break
        try:
            t0 = time.time()
            r = http_get(c["url"], cookies, state.get("ua"), BASE + "/")
            info = classify_body(to_text(getattr(r, "body", b"")))
            REPORT["replay"].append(f"{call_name(c['url'])}: status {getattr(r, 'status', None)}, {info['bytes']} B "
                                    f"(browser saw {c['bytes']}), json={info['json']}, {round(time.time() - t0, 1)} s")
        except Exception as exc:
            REPORT["replay"].append(f"{call_name(c['url'])}: {type(exc).__name__}: {exc}")
    for c in picked[:2]:
        for key in geo_params(c["url"]):
            for val in ("UG", "KE", "NG"):
                if left() < 40:
                    break
                try:
                    r = http_get(with_param(c["url"], key, val), cookies, state.get("ua"), BASE + "/")
                    info = classify_body(to_text(getattr(r, "body", b"")))
                    REPORT["replay"].append(f"{call_name(c['url'])} with {key}={val}: status {getattr(r, 'status', None)}, "
                                            f"{info['bytes']} B, json={info['json']}, head {info['head'][:60]}")
                except Exception as exc:
                    REPORT["replay"].append(f"{call_name(c['url'])} {key}={val}: {type(exc).__name__}")
    write_report()


FEEDS = [
    ("1xBet LineFeed (basketball sport 3)", "https://1xbet.com/LineFeed/Get1x2_VZip?sports=3&count=20&lng=en&mode=4&getEmpty=true"),
    ("22Bet LineFeed (basketball sport 3)", "https://22bet.com/LineFeed/Get1x2_VZip?sports=3&count=20&lng=en&mode=4&getEmpty=true"),
    ("Melbet LineFeed (basketball sport 3)", "https://melbet.com/LineFeed/Get1x2_VZip?sports=3&count=20&lng=en&mode=4&getEmpty=true"),
    ("Betika api (reachability only)", "https://api.betika.com/v1/uo/matches?page=1&limit=5&sub_type_id=1,186&tab=upcoming"),
    ("SportyBet basketball (sr:sport:2)", "https://www.sportybet.com/api/ug/factsCenter/pcUpcomingEvents?sportId=sr%3Asport%3A2&marketId=1&pageSize=10&pageNum=1&option=1"),
]


def part_d():
    for label, url in FEEDS:
        if left() < 30:
            break
        try:
            t0 = time.time()
            r = http_get(url, timeout=20)
            body = to_text(getattr(r, "body", b""))
            info = classify_body(body)
            REPORT["feeds"].append(f"{label}: status {getattr(r, 'status', None)}, {info['bytes']} B, json={info['json']}, "
                                   f"keys={info['keys']}, head {info['head'][:70]}, {round(time.time() - t0, 1)} s")
            if info["json"]:
                save_text(OUT / "feeds" / ("feed_" + re.sub(r"[^A-Za-z0-9]+", "_", label)[:30] + ".txt"), body)
        except Exception as exc:
            REPORT["feeds"].append(f"{label}: {type(exc).__name__}: {str(exc)[:80]}")
        write_report()


def make_session():
    from scrapling.fetchers import StealthySession
    kw = dict(headless=True, solve_cloudflare=True)
    if PROXY:
        kw["proxy"] = PROXY
    if LEAN:
        kw["disable_resources"] = True
    while True:
        try:
            return StealthySession(**kw)
        except TypeError:
            # drop optional arguments one by one if this Scrapling version lacks them
            for opt in ("disable_resources", "proxy", "solve_cloudflare"):
                if opt in kw:
                    kw.pop(opt)
                    REPORT["errors"].append(f"StealthySession does not accept {opt}; running without it")
                    break
            else:
                raise


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    REPORT["started"] = utcnow().isoformat(timespec="seconds")
    state = {}
    step(f"start: proxy {REPORT['proxy']}, lean {LEAN}")
    try:
        import scrapling  # noqa: F401
    except Exception as exc:
        REPORT["errors"].append(f"scrapling import failed: {exc}")
        write_report()
        print(render_md())
        return 0
    # Part D first: it is quick and needs no browser, so it is never lost to a browser timeout.
    try:
        part_d()
        step(f"part D done: {len(REPORT['feeds'])} feed tests")
    except Exception as exc:
        REPORT["errors"].append(f"part D: {type(exc).__name__}: {exc}")
    try:
        with make_session() as session:
            if left() > 240:
                try:
                    part_a(session, state)
                except Exception as exc:
                    REPORT["errors"].append(f"part A: {type(exc).__name__}: {exc}\n{traceback.format_exc()[-500:]}")
                    write_report()
            target = (state.get("links") or [None])[0]
            if target and left() > 200:
                try:
                    part_b(session, state, target)
                except Exception as exc:
                    REPORT["errors"].append(f"part B: {type(exc).__name__}: {exc}\n{traceback.format_exc()[-500:]}")
                    write_report()
            else:
                step("no match link found or no time left; part B skipped")
        part_c(state)
        step("part C done")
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
