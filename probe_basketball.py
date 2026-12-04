#!/usr/bin/env python3
"""
probe_basketball.py - Fetch Oddspedia basketball match odds for UG,
automatically solving Cloudflare via StealthySession when needed,
and inspecting/extracting bookmakers across whatever JSON shape Oddspedia returns.
"""
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

BASE = "https://oddspedia.com"
OUT = Path(os.environ.get("PROBEBB_OUT", os.environ.get("ODDS_OUT", "out/probe_bb")))
MATCH_KEYS = [
    k.strip()
    for k in os.environ.get("PROBEBB_MATCH_KEY", os.environ.get("ODDS_MATCH_KEYS", "275944")).split(",")
    if k.strip()
]
MATCH_URL = (
    (os.environ.get("ODDS_MATCH_URL") or "").strip()
    or f"{BASE}/basketball/miami-heat-washington-wizards-{MATCH_KEYS[0]}"
)
GROUPS = [
    g.strip()
    for g in os.environ.get("PROBEBB_GROUPS", os.environ.get("ODDS_GROUPS", "2,3,4")).split(",")
    if g.strip()
]
GEO = (os.environ.get("PROBEBB_GEO") or os.environ.get("ODDS_GEO") or "UG").strip() or "UG"
BOOKIE_FILTER = [b.strip().lower() for b in os.environ.get("ODDS_BOOKMAKERS", "").split(",") if b.strip()]
PROXY = (os.environ.get("PROBEBB_PROXY") or os.environ.get("ODDS_PROXY") or "").strip() or None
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


def walk_for_odds(node, by_bookmaker, bookie_filter=None, context_path=""):
    """Recursively find any dicts that carry bookmaker info or odds fields."""
    if isinstance(node, list):
        for idx, item in enumerate(node):
            walk_for_odds(item, by_bookmaker, bookie_filter, f"{context_path}[{idx}]")
    elif isinstance(node, dict):
        bookie = node.get("bookie_name") or node.get("bookmaker_name") or node.get("bookieSlug") or node.get("bookie_slug")
        has_odd_fields = any(k in node for k in ("o1", "o2", "odds", "odd", "price", "handicap", "h"))
        if bookie and has_odd_fields:
            bname = str(bookie)
            if not bookie_filter or any(f in bname.lower() for f in bookie_filter):
                entry = {
                    "path": context_path,
                    "bid": node.get("bid") or node.get("bookie_id"),
                    "o1": node.get("o1"),
                    "o2": node.get("o2"),
                    "handicap": node.get("handicap") if "handicap" in node else node.get("h"),
                    "odds": node.get("odds") if "odds" in node else node.get("odd"),
                }
                by_bookmaker.setdefault(bname, []).append(entry)

        for k, v in node.items():
            if k in ("bookie_name", "bookmaker_name", "bookie_slug", "o1", "o2"):
                continue
            walk_for_odds(v, by_bookmaker, bookie_filter, f"{context_path}.{k}" if context_path else str(k))


def parse_bookmaker_odds(raw_text, bookie_filter=None):
    text = to_text(raw_text).strip()
    if not text:
        return {"valid_json": False, "top_keys": [], "by_bookmaker": {}}

    try:
        payload = json.loads(text)
    except Exception:
        return {"valid_json": False, "top_keys": [], "by_bookmaker": {}}

    top_keys = sorted(payload.keys()) if isinstance(payload, dict) else []
    data_keys = []
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        data_keys = sorted(payload["data"].keys())

    by_bookmaker = {}
    walk_for_odds(payload, by_bookmaker, bookie_filter=bookie_filter)
    sorted_books = {k: by_bookmaker[k] for k in sorted(by_bookmaker.keys())}

    return {
        "valid_json": True,
        "top_keys": top_keys,
        "data_keys": data_keys,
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
    OUT.mkdir(parents=True, exist_ok=True)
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
    md_lines = [
        "# Basketball Odds Probe Report",
        "",
        f"Fetched: {summary['fetched_at']} | Geo: {GEO} | Matches: {MATCH_KEYS} | Groups: {GROUPS}",
        "",
    ]

    for req_id, match_key, grp, url in requests_plan:
        status, body, via = fetched.get(req_id, (None, "", "missing"))
        if body:
            (raw_dir / f"{req_id}.json").write_text(body, encoding="utf-8")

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
            "top_keys": parsed["top_keys"],
            "data_keys": parsed["data_keys"],
            "bookmaker_count": len(bookie_names),
            "bookmakers": bookie_names,
            "by_bookmaker": parsed["by_bookmaker"],
        }
        summary["results"].append(entry)

        line = (
            f"[{req_id}] via={via} status={status} bytes={len(body)} "
            f"json={parsed['valid_json']} bookmakers={len(bookie_names)} "
            f"data_keys={parsed['data_keys']}"
        )
        print(line)
        md_lines.append(f"- {line}")
        if bookie_names:
            md_lines.append(f"  - Bookmakers: {bookie_names}")
        for bname in bookie_names:
            rows = parsed["by_bookmaker"][bname]
            sample = ", ".join(
                f"o1={r['o1']}, o2={r['o2']}"
                + (f", h={r['handicap']}" if r["handicap"] is not None else "")
                for r in rows[:3]
            )
            print(f"   - {bname}: {sample}")

    save_json(OUT / "summary.json", summary)
    (OUT / "report.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
