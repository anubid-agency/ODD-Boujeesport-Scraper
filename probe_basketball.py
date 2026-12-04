#!/usr/bin/env python3
"""
fetch_ug_basketball_odds.py - Fetch basketball match odds across multiple
bookmakers for Uganda (UG), automatically solving Cloudflare challenges
via StealthySession when fast HTTP hits a challenge page.

Environment variables:
  ODDS_OUT          Output directory (default: out/ug_basketball)
  ODDS_MATCH_KEYS   Comma-separated match keys (default: 275944)
  ODDS_MATCH_URL    Optional match URL for Referer/warmup
  ODDS_GROUPS       Comma-separated oddGroupIds (default: 2,3,4)
  ODDS_GEO          Geo code for geoCode & bookmakerGeoCode (default: UG)
  ODDS_BOOKMAKERS   Optional comma-separated filter (e.g. "Stake.com,22BET,bet365")
  ODDS_PROXY        Optional proxy URL (default: none)
  ODDS_TIMEOUT_S    HTTP timeout in seconds (default: 25)
"""
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

BASE = "https://oddspedia.com"
OUT = Path(os.environ.get("ODDS_OUT", "out/ug_basketball"))
MATCH_KEYS = [k.strip() for k in os.environ.get("ODDS_MATCH_KEYS", "275944").split(",") if k.strip()]
MATCH_URL = (os.environ.get("ODDS_MATCH_URL") or "").strip() or f"{BASE}/basketball/match-{MATCH_KEYS[0]}"
GROUPS = [g.strip() for g in os.environ.get("ODDS_GROUPS", "2,3,4").split(",") if g.strip()]
GEO = (os.environ.get("ODDS_GEO") or "UG").strip() or "UG"
BOOKIE_FILTER = [b.strip().lower() for b in os.environ.get("ODDS_BOOKMAKERS", "").split(",") if b.strip()]
PROXY = (os.environ.get("ODDS_PROXY") or "").strip() or None
HTTP_TIMEOUT_S = int(os.environ.get("ODDS_TIMEOUT_S", "25"))


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def to_text(val):
    if val is None:
        return ""
    if isinstance(val, (bytes, bytearray)):
        return bytes(val).decode("utf-8", "replace")
    return str(val)


def is_cloudflare_block(status, body):
    low = to_text(body).lower()
    if status in (403, 429, 503):
        return True
    markers = (
        "just a moment...",
        "checking your browser",
        "cf-browser-verification",
        "/cdn-cgi/challenge-platform",
    )
    return any(m in low for m in markers)


def fast_http_get(url, referer=None, timeout=HTTP_TIMEOUT_S):
    try:
        from scrapling.fetchers import Fetcher

        kwargs = {"impersonate": "chrome", "timeout": timeout}
        if referer:
            kwargs["headers"] = {"Referer": referer}
        if PROXY:
            kwargs["proxy"] = PROXY
        try:
            resp = Fetcher.get(url, **kwargs)
        except TypeError:
            kwargs.pop("proxy", None)
            resp = Fetcher.get(url, **kwargs)

        body = to_text(getattr(resp, "body", b""))
        status = getattr(resp, "status", None)
        return status, body, "fetcher"
    except Exception:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Referer": referer or f"{BASE}/",
        }
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return getattr(resp, "status", 200), resp.read().decode("utf-8", "replace"), "urllib"
        except Exception as exc:
            err_body = exc.read().decode("utf-8", "replace") if hasattr(exc, "read") else str(exc)
            return getattr(exc, "code", None), err_body, "urllib"


def unwrap_browser_body(resp):
    body = to_text(getattr(resp, "body", b""))
    if not body:
        html_attr = getattr(resp, "html_content", None)
        if callable(html_attr):
            try:
                body = to_text(html_attr())
            except Exception:
                body = ""
        elif html_attr is not None:
            body = to_text(html_attr)

    pre_match = re.search(r"<pre[^>]*>(.*?)</pre>", body, flags=re.S | re.I)
    if pre_match:
        body = pre_match.group(1)
    return body.strip()


def fetch_batch_solving_cf(url_items, referer=None):
    """
    url_items: list of (key_id, url)
    Returns dict mapping key_id -> (status, body, via)
    """
    results = {}
    blocked = []

    for key_id, url in url_items:
        status, body, via = fast_http_get(url, referer=referer)
        if is_cloudflare_block(status, body):
            blocked.append((key_id, url))
        else:
            results[key_id] = (status, body, via)

    if not blocked:
        return results

    try:
        from scrapling.fetchers import StealthySession
    except ImportError as exc:
        for key_id, _ in blocked:
            results[key_id] = (403, f"StealthySession unavailable: {exc}", "missing_stealth")
        return results

    session_kwargs = {"solve_cloudflare": True, "headless": True}
    if PROXY:
        session_kwargs["proxy"] = PROXY

    try:
        with StealthySession(**session_kwargs) as session:
            warmup_url = referer or f"{BASE}/basketball/odds"
            try:
                session.fetch(warmup_url, solve_cloudflare=True)
            except TypeError:
                session.fetch(warmup_url)
            except Exception:
                pass

            for key_id, url in blocked:
                try:
                    try:
                        resp = session.fetch(url, solve_cloudflare=True)
                    except TypeError:
                        resp = session.fetch(url)
                    body = unwrap_browser_body(resp)
                    status = getattr(resp, "status", 200 if body else None)
                    results[key_id] = (status, body, "stealth_session")
                except Exception as exc:
                    results[key_id] = (None, str(exc), "stealth_error")
    except Exception as exc:
        for key_id, _ in blocked:
            if key_id not in results:
                results[key_id] = (None, f"StealthySession failed: {exc}", "stealth_session_error")

    return results


def parse_bookmaker_odds(raw_text, bookie_filter=None):
    text = to_text(raw_text).strip()
    if not text:
        return {"valid_json": False, "markets": [], "by_bookmaker": {}}

    try:
        payload = json.loads(text)
    except Exception:
        return {"valid_json": False, "markets": [], "by_bookmaker": {}}

    root = payload.get("data") if isinstance(payload, dict) else payload
    prematch = root.get("prematch") if isinstance(root, dict) else None
    if not isinstance(prematch, list):
        return {"valid_json": True, "markets": [], "by_bookmaker": {}}

    markets_meta = []
    by_bookmaker = {}

    for mkt in prematch:
        if not isinstance(mkt, dict):
            continue
        market_id = mkt.get("id")
        market_name = mkt.get("name") or str(market_id)
        odds_names = mkt.get("oddsnames") or []
        periods = mkt.get("periods") or []
        period_labels = []

        for period in periods:
            if not isinstance(period, dict):
                continue
            ot_id = period.get("ot_id")
            period_name = period.get("name") or str(ot_id)
            period_labels.append(f"{period_name} (ot_id={ot_id})")

            for row in (period.get("odds") or []):
                if not isinstance(row, dict):
                    continue
                bookie = row.get("bookie_name") or row.get("bookie_slug") or str(row.get("bid"))
                if bookie_filter and not any(f in bookie.lower() for f in bookie_filter):
                    continue

                item = {
                    "market_id": market_id,
                    "market": market_name,
                    "odds_names": odds_names,
                    "period": period_name,
                    "ot_id": ot_id,
                    "bid": row.get("bid"),
                    "bookie_slug": row.get("bookie_slug"),
                    "o1": row.get("o1"),
                    "o2": row.get("o2"),
                    "handicap": row.get("handicap") if "handicap" in row else row.get("h"),
                    "offer_id": row.get("offer_id"),
                }
                by_bookmaker.setdefault(bookie, []).append(item)

        markets_meta.append({
            "id": market_id,
            "name": market_name,
            "periods": period_labels,
        })

    sorted_books = {k: by_bookmaker[k] for k in sorted(by_bookmaker.keys())}
    return {
        "valid_json": True,
        "markets": markets_meta,
        "by_bookmaker": sorted_books,
    }


def build_odds_url(match_key, odd_group_id, geo):
    query = urlencode({
        "wettsteuer": "0",
        "geoCode": geo,
        "bookmakerGeoCode": geo,
        "bookmakerGeoState": "",
        "matchKey": match_key,
        "oddGroupId": odd_group_id,
        "inplay": "0",
        "language": "en",
    })
    return f"{BASE}/api/v1/getMatchOdds?{query}"


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    raw_dir = OUT / "raw"
    parsed_dir = OUT / "parsed"
    raw_dir.mkdir(parents=True, exist_ok=True)
    parsed_dir.mkdir(parents=True, exist_ok=True)

    requests_plan = []
    for match_key in MATCH_KEYS:
        for grp in GROUPS:
            req_id = f"{match_key}_g{grp}_{GEO}"
            requests_plan.append((req_id, match_key, grp, build_odds_url(match_key, grp, GEO)))

    fetched = fetch_batch_solving_cf(
        [(req_id, url) for req_id, _, _, url in requests_plan],
        referer=MATCH_URL,
    )

    summary = {
        "fetched_at": now_iso(),
        "geo": GEO,
        "match_keys": MATCH_KEYS,
        "groups": GROUPS,
        "bookmaker_filter": BOOKIE_FILTER,
        "results": [],
    }

    for req_id, match_key, grp, url in requests_plan:
        status, body, via = fetched.get(req_id, (None, "", "missing"))
        raw_path = raw_dir / f"{req_id}.json"
        if body:
            raw_path.write_text(body, encoding="utf-8")

        parsed = parse_bookmaker_odds(body, bookie_filter=BOOKIE_FILTER)
        bookie_names = list(parsed["by_bookmaker"].keys())

        if parsed["valid_json"]:
            save_json(parsed_dir / f"{req_id}_by_bookmaker.json", parsed["by_bookmaker"])

        entry = {
            "id": req_id,
            "match_key": match_key,
            "odd_group_id": grp,
            "geo": GEO,
            "via": via,
            "status": status,
            "bytes": len(body),
            "valid_json": parsed["valid_json"],
            "bookmaker_count": len(bookie_names),
            "bookmakers": bookie_names,
            "markets": parsed["markets"],
        }
        summary["results"].append(entry)

        print(
            f"[{req_id}] via={via} status={status} bytes={len(body)} "
            f"json={parsed['valid_json']} bookmakers={len(bookie_names)}"
        )
        for bname in bookie_names:
            rows = parsed["by_bookmaker"][bname]
            sample = ", ".join(
                f"{r['market']} ({r['period']}): o1={r['o1']}, o2={r['o2']}"
                + (f", h={r['handicap']}" if r["handicap"] is not None else "")
                for r in rows[:3]
            )
            print(f"   - {bname}: {sample}")

    save_json(OUT / "summary.json", summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
