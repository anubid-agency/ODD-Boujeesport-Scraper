#!/usr/bin/env python3
"""
probe_basketball.py - Probe Oddspedia basketball (NBA) match odds for Uganda (UG)
and test direct bookmaker feed reachability.

Environment variables:
  PROBEBB_OUT           Output directory (default: out/probe_bb)
  PROBEBB_MATCH_KEY     Match key to inspect via getMatchOdds (default: 275944)
  PROBEBB_GROUPS        Comma-separated oddGroupIds to probe (default: 2,3,4)
  PROBEBB_GEO           Geo code for getMatchOdds (default: UG)
  PROBEBB_DEADLINE_MIN  Max runtime in minutes (default: 20)
  PROBEBB_PROXY         Optional proxy URL (default: none)
  PROBEBB_LEAN          1 to skip browser heavy assets when proxy set (default: 1 if proxy else 0)
"""
import json
import os
import re
import sys
import time
import traceback
import urllib.request
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

OUT = Path(os.environ.get("PROBEBB_OUT", "out/probe_bb"))
MATCH_KEY = os.environ.get("PROBEBB_MATCH_KEY", "275944").strip()
GROUPS = [g.strip() for g in os.environ.get("PROBEBB_GROUPS", "2,3,4").split(",") if g.strip()]
GEO = os.environ.get("PROBEBB_GEO", "UG").strip() or "UG"
DEADLINE = time.time() + 60 * int(os.environ.get("PROBEBB_DEADLINE_MIN", "20"))
PROXY = (os.environ.get("PROBEBB_PROXY") or "").strip() or None
LEAN = os.environ.get("PROBEBB_LEAN", "1" if PROXY else "0") == "1"

BASE = "https://oddspedia.com"
MATCH_URL_DEFAULT = f"{BASE}/basketball/miami-heat-washington-wizards-{MATCH_KEY}"
BROWSER_TIMEOUT_MS = 120_000
HTTP_TIMEOUT_S = 25
MAX_BODY = 1_500_000
MAX_REPORT = 40000
SCROLL_STEPS = 8
SCROLL_PX = 1400

BOOKS = [
    "1xBet", "22Bet", "Melbet", "Betway", "Betika", "SportyBet", "SportPesa", "BetPawa",
    "Mozzart", "Odibets", "MSport", "Bet9ja", "BetKing", "Stake", "Stake.com", "bet365",
    "888sport", "Pinnacle", "Betano", "Unibet", "Betsson", "Marathonbet", "Marathon Bet",
    "Parimatch", "Bwin", "William Hill", "Ladbrokes", "Betfair", "Dafabet", "Bodog",
    "BetMGM", "DraftKings", "FanDuel", "Caesars", "MyStake", "Powbet", "BC.GAME",
    "1Bet", "Goldenbet", "JackBit", "Freshbet"
]
OURS = {
    "1xBet", "22Bet", "Melbet", "Betway", "Betika", "SportyBet", "SportPesa",
    "BetPawa", "Mozzart", "Odibets", "MSport", "Bet9ja", "BetKing"
}
MATCH_RE = re.compile(r"^/basketball/[a-z0-9-]+-\d{4,}/?$")
CONSENT = ["I Accept", "Accept all", "Accept", "I agree", "Agree", "Got it", "OK"]

FEEDS = [
    ("1xBet LineFeed (sport 3)", "https://1xbet.com/LineFeed/Get1x2_VZip?sports=3&count=20&lng=en&mode=4&getEmpty=true"),
    ("22Bet LineFeed (sport 3)", "https://22bet.com/LineFeed/Get1x2_VZip?sports=3&count=20&lng=en&mode=4&getEmpty=true"),
    ("Melbet LineFeed (sport 3)", "https://melbet.com/LineFeed/Get1x2_VZip?sports=3&count=20&lng=en&mode=4&getEmpty=true"),
    ("Betika API", "https://api.betika.com/v1/uo/matches?page=1&limit=5&sub_type_id=1,186&tab=upcoming"),
    ("SportyBet UG (sr:sport:2)", "https://www.sportybet.com/api/ug/factsCenter/pcUpcomingEvents?sportId=sr%3Asport%3A2&marketId=1&pageSize=10&pageNum=1&option=1"),
]

REPORT = {
    "started": None,
    "geo": GEO,
    "match_key": MATCH_KEY,
    "proxy": "on" if PROXY else "off",
    "lean": LEAN,
    "steps": [],
    "ug_odds": [],
    "pages": [],
    "calls": [],
    "feeds": [],
    "errors": [],
    "bytes_all": 0,
}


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


def set_geo_params(url, geo):
    sp = urlsplit(url)
    q = parse_qsl(sp.query, keep_blank_values=True)
    targets = {"geocode", "bookmakergeocode"}
    seen = set()
    out_q = []
    for k, v in q:
        kl = k.lower()
        if kl in targets:
            out_q.append((k, geo))
            seen.add(kl)
        else:
            out_q.append((k, v))
    if "geocode" not in seen:
        out_q.append(("geoCode", geo))
    if "bookmakergeocode" not in seen:
        out_q.append(("bookmakerGeoCode", geo))
    return urlunsplit((sp.scheme, sp.netloc, sp.path, urlencode(out_q), sp.fragment))


def http_get(url, cookies=None, ua=None, referer=None, timeout=HTTP_TIMEOUT_S):
    try:
        from scrapling.fetchers import Fetcher
        kw = {"impersonate": "chrome", "timeout": timeout}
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
            resp = Fetcher.get(url, **kw)
        except TypeError:
            kw.pop("proxy", None)
            resp = Fetcher.get(url, **kw)
        body = to_text(getattr(resp, "body", b""))
        return getattr(resp, "status", None), body
    except Exception:
        headers = {
            "User-Agent": ua or "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Referer": referer or f"{BASE}/",
        }
        if cookies:
            if isinstance(cookies, dict):
                headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
            elif isinstance(cookies, list):
                pairs = [f"{c.get('name')}={c.get('value')}" for c in cookies if c.get("name")]
                if pairs:
                    headers["Cookie"] = "; ".join(pairs)
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return getattr(r, "status", 200), r.read().decode("utf-8", "replace")
        except Exception as exc:
            err_body = exc.read().decode("utf-8", "replace") if hasattr(exc, "read") else str(exc)
            return getattr(exc, "code", None), err_body


def extract_odds_summary(raw_json_text):
    summary = {
        "valid_json": False,
        "markets": [],
        "bookmakers": [],
        "sample_rows": [],
    }
    try:
        data = json.loads(raw_json_text)
    except Exception:
        return summary
    summary["valid_json"] = True
    root = data.get("data") if isinstance(data, dict) else data
    prematch = root.get("prematch") if isinstance(root, dict) else None
    if not isinstance(prematch, list):
        return summary

    bookies = set()
    for mkt in prematch:
        if not isinstance(mkt, dict):
            continue
        m_name = mkt.get("name") or mkt.get("id")
        periods = mkt.get("periods") or []
        p_names = []
        for p in periods:
            if not isinstance(p, dict):
                continue
            p_label = f"{p.get('name')} (ot={p.get('ot_id')})"
            p_names.append(p_label)
            for row in (p.get("odds") or []):
                if not isinstance(row, dict):
                    continue
                bname = row.get("bookie_name") or row.get("bookie_slug") or str(row.get("bid"))
                bookies.add(bname)
                if len(summary["sample_rows"]) < 8:
                    summary["sample_rows"].append({
                        "market": m_name,
                        "period": p_label,
                        "bookie": bname,
                        "o1": row.get("o1"),
                        "o2": row.get("o2"),
                        "h": row.get("handicap") or row.get("h"),
                    })
        summary["markets"].append({"market": m_name, "id": mkt.get("id"), "periods": p_names})
    summary["bookmakers"] = sorted(bookies)
    return summary


def probe_ug_match_odds():
    for grp in GROUPS:
        if left() < 30:
            break
        qs = urlencode({
            "wettsteuer": "0",
            "geoCode": GEO,
            "bookmakerGeoCode": GEO,
            "bookmakerGeoState": "",
            "matchKey": MATCH_KEY,
            "oddGroupId": grp,
            "inplay": "0",
            "language": "en",
        })
        url = f"{BASE}/api/v1/getMatchOdds?{qs}"
        t0 = time.time()
        status, body = http_get(url, referer=MATCH_URL_DEFAULT, timeout=HTTP_TIMEOUT_S)
        elapsed = round(time.time() - t0, 2)
        info = extract_odds_summary(body)
        if body:
            save_text(OUT / "feeds" / f"match_{MATCH_KEY}_group_{grp}_{GEO}.json", body)
        entry = {
            "match_key": MATCH_KEY,
            "odd_group_id": grp,
            "geo": GEO,
            "url": url,
            "status": status,
            "bytes": len(body),
            "seconds": elapsed,
            "valid_json": info["valid_json"],
            "markets": info["markets"],
            "bookmakers": info["bookmakers"],
            "sample_rows": info["sample_rows"],
            "head": collapse(mask_urls(body), 160),
        }
        REPORT["ug_odds"].append(entry)
        step(f"getMatchOdds key={MATCH_KEY} group={grp} geo={GEO}: status={status} bytes={len(body)} bookies={len(info['bookmakers'])}")


def probe_feeds():
    for label, url in FEEDS:
        if left() < 25:
            break
        t0 = time.time()
        status, body = http_get(url, timeout=20)
        elapsed = round(time.time() - t0, 2)
        is_json = False
        top_keys = None
        try:
            parsed = json.loads(body)
            is_json = True
            if isinstance(parsed, dict):
                top_keys = sorted(parsed.keys())[:10]
            elif isinstance(parsed, list):
                top_keys = f"list({len(parsed)})"
        except Exception:
            pass
        if is_json and body:
            safe = re.sub(r"[^A-Za-z0-9]+", "_", label)[:32]
            save_text(OUT / "feeds" / f"feed_{safe}.json", body)
        REPORT["feeds"].append({
            "label": label,
            "status": status,
            "bytes": len(body),
            "json": is_json,
            "keys": top_keys,
            "seconds": elapsed,
            "head": collapse(mask_urls(body), 110),
        })


def render_md():
    R = REPORT
    lines = [
        "# Basketball Odds Probe Report",
        "",
        f"Started: {R['started']} UTC | Geo: {R['geo']} | MatchKey: {R['match_key']} | "
        f"Proxy: {R['proxy']} | Lean: {R['lean']} | Budget left: {int(max(left(), 0))}s",
        "",
        "## 1. Direct getMatchOdds Results",
    ]
    for item in R["ug_odds"] or [{"status": "not run"}]:
        if "url" not in item:
            lines.append("- Not run")
            continue
        lines.append(
            f"- Group `{item['odd_group_id']}` (key `{item['match_key']}`, geo `{item['geo']}`): "
            f"status={item['status']}, bytes={item['bytes']}, json={item['valid_json']}, {item['seconds']}s"
        )
        lines.append(f"  - Bookmakers ({len(item['bookmakers'])}): {item['bookmakers']}")
        if item["markets"]:
            lines.append(f"  - Markets: {item['markets']}")
        if item["sample_rows"]:
            lines.append(f"  - Sample rows: {item['sample_rows'][:4]}")
        if not item["valid_json"]:
            lines.append(f"  - Head: {item['head']}")

    lines.append("")
    lines.append("## 2. Direct Bookmaker Feed Checks")
    for f in R["feeds"] or [{"label": "not run"}]:
        if "status" not in f:
            lines.append(f"- {f['label']}")
            continue
        lines.append(
            f"- {f['label']}: status={f['status']}, bytes={f['bytes']}, json={f['json']}, "
            f"keys={f['keys']}, {f['seconds']}s | head: {f['head']}"
        )

    lines.append("")
    lines.append("## 3. Steps & Errors")
    for s in R["steps"][-30:]:
        lines.append(f"- {s}")
    for e in R["errors"][-15:]:
        lines.append(f"- ERROR: {e}")

    text = "\n".join(lines) + "\n"
    return text[:MAX_REPORT] + ("\n...(truncated)\n" if len(text) > MAX_REPORT else "")


def write_report():
    try:
        OUT.mkdir(parents=True, exist_ok=True)
        md = render_md()
        (OUT / "report.md").write_text(md, encoding="utf-8")
        (OUT / "report.json").write_text(
            json.dumps(REPORT, ensure_ascii=False, default=str, indent=2)[:2_000_000],
            encoding="utf-8",
        )
        return md
    except Exception as exc:
        print("report write failed:", exc, flush=True)
        return ""


def step(msg):
    REPORT["steps"].append(f"{utcnow().strftime('%H:%M:%S')} {msg}")
    print(msg, flush=True)
    write_report()


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    REPORT["started"] = utcnow().isoformat(timespec="seconds")
    step(f"start: match_key={MATCH_KEY}, groups={GROUPS}, geo={GEO}, proxy={REPORT['proxy']}")
    try:
        probe_ug_match_odds()
        probe_feeds()
    except Exception as exc:
        REPORT["errors"].append(f"{type(exc).__name__}: {exc}\n{traceback.format_exc()[-600:]}")
    md = write_report()
    print("\n" + md)
    gh = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh:
        with open(gh, "a", encoding="utf-8") as fh:
            fh.write(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
