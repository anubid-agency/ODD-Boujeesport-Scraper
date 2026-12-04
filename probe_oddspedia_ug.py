#!/usr/bin/env python3
"""
probe_oddspedia_ug.py - Probe Oddspedia (UG) odds for basketball and football.

Environment variables (optional):
  SPORTS        basketball | football | both   (default: both)
  GEO           region/geo code              (default: UG)
  BB_MATCHES    comma-separated matchKeys or match_key:slug pairs
  FB_MATCHES    comma-separated matchKeys or match_key:slug pairs
  BB_GROUPS     comma-separated oddGroupIds for basketball (default: 2,3,4)
  FB_GROUPS     comma-separated oddGroupIds for football   (default: 1,2,3,4)
  OUT_DIR       output directory             (default: out/probe_bb)
  SLEEP_S       delay between requests       (default: 0.6)
  TIMEOUT_S     request timeout in seconds   (default: 30)
"""
from collections import Counter, defaultdict
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

BASE_API = "https://oddspedia.com/api/v1/getMatchOdds"
BASE_SITE = "https://oddspedia.com"

SPORTS_ENV = (os.environ.get("SPORTS", "both") or "both").strip().lower()
GEO = (os.environ.get("GEO", "UG") or "UG").strip().upper()
OUT_DIR = os.environ.get("OUT_DIR", "out/probe_bb").strip()
SLEEP_S = float(os.environ.get("SLEEP_S", "0.6"))
TIMEOUT_S = int(os.environ.get("TIMEOUT_S", "30"))

DEFAULT_BB_GROUPS = [2, 3, 4]
DEFAULT_FB_GROUPS = [1, 2, 3, 4]

CHALLENGE_MARKERS = (
    "checking your browser before accessing",
    "cf-browser-verification",
    "challenge-platform",
    "attention required! | cloudflare",
    "just a moment...",
)


def log(*args):
    print(*args, flush=True)


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_int_list(raw, fallback):
    parts = [p.strip() for p in (raw or "").split(",") if p.strip()]
    out = []
    for p in parts:
        try:
            out.append(int(p))
        except ValueError:
            continue
    return out if out else list(fallback)


def parse_match_specs(raw, sport):
    """
    Accepts entries like '275944' or '275944:/basketball/nba/team-a-team-b-275944'.
    """
    specs = []
    for entry in (raw or "").split(","):
        item = entry.strip()
        if not item:
            continue
        if ":" in item and not item.startswith("http"):
            mk, path = item.split(":", 1)
            mk = mk.strip()
            path = path.strip()
            if not path.startswith("/"):
                path = f"/{sport}/{path}" if not path.startswith(f"/{sport}/") else path
            specs.append({"sport": sport, "match_key": mk, "url": BASE_SITE + path})
        else:
            specs.append({"sport": sport, "match_key": item, "url": f"{BASE_SITE}/{sport}/"})
    return specs


def active_sports():
    if SPORTS_ENV in ("all", "both", ""):
        return ["basketball", "football"]
    if SPORTS_ENV in ("bb", "basketball", "nba"):
        return ["basketball"]
    if SPORTS_ENV in ("fb", "football", "soccer"):
        return ["football"]
    return [s.strip() for s in SPORTS_ENV.split(",") if s.strip() in ("basketball", "football")]


def to_text(value):
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


def response_text(page):
    if page is None:
        return ""
    html_val = getattr(page, "html_content", None)
    if html_val:
        return to_text(html_val)
    return to_text(getattr(page, "body", b""))


def looks_challenged(status, text):
    if status in (403, 429, 503):
        return True
    low = (text or "").lower()
    return any(marker in low for marker in CHALLENGE_MARKERS)


class OddspediaClient:
    def __init__(self, timeout=30):
        self.timeout = timeout
        self._stealth = None
        self._stealth_entered = False

    def _ensure_stealth(self):
        if self._stealth is None:
            from scrapling.fetchers import StealthySession
            self._stealth = StealthySession(headless=True, solve_cloudflare=True)
        if not self._stealth_entered:
            self._stealth.__enter__()
            self._stealth_entered = True
        return self._stealth

    def close(self):
        if self._stealth is not None and self._stealth_entered:
            try:
                self._stealth.__exit__(None, None, None)
            except Exception:
                pass
            self._stealth_entered = False

    def get_json(self, url, referer=BASE_SITE + "/"):
        from scrapling.fetchers import Fetcher

        headers = {
            "Accept": "application/json, text/plain, */*",
            "Referer": referer,
            "Origin": BASE_SITE,
        }
        try:
            page = Fetcher.get(
                url,
                headers=headers,
                stealthy_headers=True,
                impersonate="chrome",
                timeout=self.timeout,
            )
            status = getattr(page, "status", None)
            raw = response_text(page)
            if status == 200 and not looks_challenged(status, raw):
                parsed = self._try_json(raw)
                if parsed is not None:
                    return parsed, "fast_http", status
        except Exception as exc:
            log(f"   fast_http error for {url}: {type(exc).__name__}: {exc}")

        try:
            session = self._ensure_stealth()
            page = session.fetch(url)
            status = getattr(page, "status", None)
            raw = response_text(page)
            parsed = self._try_json(raw)
            if parsed is not None:
                return parsed, "stealthy_session", status
            return {"raw_text": raw[:2000], "status": status}, "stealthy_session_non_json", status
        except Exception as exc:
            log(f"   stealthy_session error for {url}: {type(exc).__name__}: {exc}")
            return None, "failed", None

    @staticmethod
    def _try_json(raw):
        if not raw or not raw.strip():
            return None
        try:
            return json.loads(raw)
        except Exception:
            m = re.search(r"(\{.*\})", raw, re.S)
            if m:
                try:
                    return json.loads(m.group(1))
                except Exception:
                    return None
            return None


def _num_or_none(val):
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def _extract_bookmaker(item):
    for key in ("bookie_name", "bookmaker_name", "bookmakerName", "bookieName", "bookie", "bookmaker"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            for sub in ("name", "slug", "title"):
                if isinstance(val.get(sub), str) and val.get(sub).strip():
                    return val.get(sub).strip()
    for key in ("bookieSlug", "bookie_slug", "bookmakerSlug", "bookmaker_slug"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_prices_and_handicap(item):
    o1 = _num_or_none(
        item.get("o1") if item.get("o1") is not None else
        item.get("odd1") if item.get("odd1") is not None else
        item.get("home") if item.get("home") is not None else
        item.get("odds")
    )
    o2 = _num_or_none(
        item.get("o2") if item.get("o2") is not None else
        item.get("odd2") if item.get("odd2") is not None else
        item.get("away")
    )
    o3 = _num_or_none(
        item.get("o3") if item.get("o3") is not None else
        item.get("odd3") if item.get("odd3") is not None else
        item.get("draw")
    )
    if o1 is None:
        raw_odd = item.get("odd") if item.get("odd") is not None else item.get("price")
        if isinstance(raw_odd, (list, tuple)):
            if len(raw_odd) >= 1:
                o1 = _num_or_none(raw_odd[0])
            if len(raw_odd) >= 2:
                o2 = _num_or_none(raw_odd[1])
            if len(raw_odd) >= 3:
                o3 = _num_or_none(raw_odd[2])
        else:
            o1 = _num_or_none(raw_odd)

    handicap = _num_or_none(
        item.get("handicap") if item.get("handicap") is not None else
        item.get("h") if item.get("h") is not None else
        item.get("line")
    )
    return o1, o2, o3, handicap


def walk_for_odds(node, context, rows, path=""):
    """
    Fallback walker when a group does not expose standard prematch -> periods -> odds.
    Preserves parent market/period context instead of dropping it.
    """
    if isinstance(node, dict):
        next_ctx = dict(context)
        if "market_id" in node or "marketId" in node:
            next_ctx["market_id"] = node.get("market_id") if node.get("market_id") is not None else node.get("marketId")
        if "market_name" in node or "marketName" in node:
            next_ctx["market_name"] = node.get("market_name") or node.get("marketName")
        if "ot_id" in node or "otId" in node:
            next_ctx["ot_id"] = node.get("ot_id") if node.get("ot_id") is not None else node.get("otId")
        if "period_name" in node or "periodName" in node:
            next_ctx["period_name"] = node.get("period_name") or node.get("periodName")

        bookie = _extract_bookmaker(node)
        o1, o2, o3, handicap = _extract_prices_and_handicap(node)
        if bookie and (o1 is not None or o2 is not None or o3 is not None):
            rows.append({
                "market_id": next_ctx.get("market_id"),
                "market_name": next_ctx.get("market_name"),
                "ot_id": next_ctx.get("ot_id"),
                "period_name": next_ctx.get("period_name"),
                "bookmaker": bookie,
                "o1": o1,
                "o2": o2,
                "o3": o3,
                "handicap": handicap if handicap is not None else 0.0,
                "extraction_mode": "fallback_walk",
                "path": path,
            })

        for k, v in node.items():
            walk_for_odds(v, next_ctx, rows, f"{path}.{k}" if path else str(k))
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            walk_for_odds(item, context, rows, f"{path}[{idx}]")


def extract_group_rows(payload, sport, match_key, odd_group_id, geo, fetched_at):
    """
    Walks data -> prematch -> periods -> odds directly first.
    Falls back to walk_for_odds only if prematch is absent or yields zero rows.
    """
    data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else (
        payload if isinstance(payload, dict) else {}
    )
    prematch_list = data.get("prematch")
    extracted = []

    if isinstance(prematch_list, list) and prematch_list:
        for m_idx, mkt_obj in enumerate(prematch_list):
            if not isinstance(mkt_obj, dict):
                continue
            market_id = mkt_obj.get("id") if mkt_obj.get("id") is not None else mkt_obj.get("market_id")
            market_name = mkt_obj.get("name") or mkt_obj.get("market_name") or ""
            periods = mkt_obj.get("periods")
            if not isinstance(periods, list):
                continue

            for p_idx, period_obj in enumerate(periods):
                if not isinstance(period_obj, dict):
                    continue
                ot_id = period_obj.get("ot_id") if period_obj.get("ot_id") is not None else period_obj.get("id")
                period_name = period_obj.get("name") or period_obj.get("period_name") or ""
                odds_list = period_obj.get("odds")
                if not isinstance(odds_list, list):
                    continue

                for o_idx, odd_obj in enumerate(odds_list):
                    if not isinstance(odd_obj, dict):
                        continue
                    bookmaker = _extract_bookmaker(odd_obj)
                    if not bookmaker:
                        continue
                    o1, o2, o3, handicap = _extract_prices_and_handicap(odd_obj)
                    if o1 is None and o2 is None and o3 is None:
                        continue

                    extracted.append({
                        "sport": sport,
                        "source": "oddspedia_ug",
                        "geo": geo,
                        "match_key": str(match_key),
                        "odd_group_id": int(odd_group_id),
                        "market_id": market_id,
                        "market_name": market_name,
                        "ot_id": ot_id,
                        "period_name": period_name,
                        "bookmaker": bookmaker,
                        "o1": o1,
                        "o2": o2,
                        "o3": o3,
                        "handicap": handicap if handicap is not None else 0.0,
                        "extraction_mode": "prematch_periods_odds",
                        "path": f"data.prematch[{m_idx}].periods[{p_idx}].odds[{o_idx}]",
                        "fetched_at": fetched_at,
                    })

    if not extracted:
        fallback_rows = []
        walk_for_odds(data, {}, fallback_rows, "data")
        for r in fallback_rows:
            r.update({
                "sport": sport,
                "source": "oddspedia_ug",
                "geo": geo,
                "match_key": str(match_key),
                "odd_group_id": int(odd_group_id),
                "fetched_at": fetched_at,
            })
        extracted = fallback_rows

    return extracted


def build_odds_url(match_key, odd_group_id, geo):
    return (
        f"{BASE_API}?matchKey={match_key}"
        f"&oddGroupId={odd_group_id}"
        f"&geoCode={geo}"
        f"&bookmakerGeoCode={geo}"
    )


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    run_ts = now_iso()
    sports_to_run = active_sports()
    bb_groups = parse_int_list(os.environ.get("BB_GROUPS", ""), DEFAULT_BB_GROUPS)
    fb_groups = parse_int_list(os.environ.get("FB_GROUPS", ""), DEFAULT_FB_GROUPS)

    bb_specs = parse_match_specs(os.environ.get("BB_MATCHES", ""), "basketball")
    fb_specs = parse_match_specs(os.environ.get("FB_MATCHES", ""), "football")

    all_targets = []
    if "basketball" in sports_to_run:
        for spec in bb_specs:
            for gid in bb_groups:
                all_targets.append((spec, gid))
    if "football" in sports_to_run:
        for spec in fb_specs:
            for gid in fb_groups:
                all_targets.append((spec, gid))

    log(f"== probe_oddspedia_ug {run_ts} | sports={sports_to_run} | geo={GEO} | targets={len(all_targets)}")
    if not all_targets:
        log("No match targets configured (set BB_MATCHES and/or FB_MATCHES). Writing empty probe report.")
        empty_report = {
            "run_at": run_ts,
            "geo": GEO,
            "sports": sports_to_run,
            "targets_count": 0,
            "rows_count": 0,
            "rows": [],
        }
        with open(os.path.join(OUT_DIR, "probe_report.json"), "w", encoding="utf-8") as fh:
            json.dump(empty_report, fh, indent=2)
        return 0

    client = OddspediaClient(timeout=TIMEOUT_S)
    all_rows = []
    by_bookmaker = defaultdict(list)
    transport_counts = Counter()
    mode_counts = Counter()
    results_summary = []

    try:
        for spec, gid in all_targets:
            url = build_odds_url(spec["match_key"], gid, GEO)
            payload, transport, status = client.get_json(url, referer=spec["url"])
            transport_counts[transport] += 1

            if not isinstance(payload, dict):
                log(f"   [{spec['sport']}] match={spec['match_key']} group={gid}: failed ({transport}, status={status})")
                results_summary.append({
                    "sport": spec["sport"],
                    "match_key": spec["match_key"],
                    "odd_group_id": gid,
                    "transport": transport,
                    "status": status,
                    "rows": 0,
                })
                time.sleep(SLEEP_S)
                continue

            rows = extract_group_rows(payload, spec["sport"], spec["match_key"], gid, GEO, run_ts)
            for r in rows:
                mode_counts[r.get("extraction_mode", "unknown")] += 1
                by_bookmaker[r["bookmaker"]].append(r)
            all_rows.extend(rows)

            books_here = sorted({r["bookmaker"] for r in rows})
            log(
                f"   [{spec['sport']}] match={spec['match_key']} group={gid} "
                f"via {transport} (status={status}): {len(rows)} rows across {len(books_here)} bookmakers"
            )
            results_summary.append({
                "sport": spec["sport"],
                "match_key": spec["match_key"],
                "odd_group_id": gid,
                "transport": transport,
                "status": status,
                "rows": len(rows),
                "bookmakers": books_here,
            })
            time.sleep(SLEEP_S)
    finally:
        client.close()

    parsed_dir = os.path.join(OUT_DIR, "parsed")
    os.makedirs(parsed_dir, exist_ok=True)

    rows_path = os.path.join(OUT_DIR, "oddspedia_ug_rows.json")
    with open(rows_path, "w", encoding="utf-8") as fh:
        json.dump(all_rows, fh, indent=2)

    by_book_path = os.path.join(parsed_dir, f"by_bookmaker_{GEO}.json")
    with open(by_book_path, "w", encoding="utf-8") as fh:
        json.dump(dict(sorted(by_bookmaker.items())), fh, indent=2)

    report = {
        "run_at": run_ts,
        "geo": GEO,
        "sports": sports_to_run,
        "targets_count": len(all_targets),
        "rows_count": len(all_rows),
        "bookmakers_count": len(by_bookmaker),
        "bookmakers": sorted(by_bookmaker.keys()),
        "transports": dict(transport_counts),
        "extraction_modes": dict(mode_counts),
        "targets": results_summary,
    }
    report_path = os.path.join(OUT_DIR, "probe_report.json")
    with open(report_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)

    log(
        f"== done: {len(all_rows)} rows, {len(by_bookmaker)} bookmakers, "
        f"transports={dict(transport_counts)}, modes={dict(mode_counts)}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
