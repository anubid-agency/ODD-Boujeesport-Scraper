#!/usr/bin/env python3
"""
probe_basketball_diag.py - Read-only diagnostic probe for Oddspedia basketball/NBA odds.

Captures all /api/ or JSON responses across list scenarios (A1-A3), match pages (Part B),
best list-call replays across geos and cookie-reused Fetcher.get (Part C), and quick
Fetcher.get reachability checks on alternative sites (Part D). Never prints or saves
affiliate/link fields. Writes out/probe_bb2/report.md (<=14,000 chars), report.json,
screenshots, and JSON bodies, and appends report.md to GITHUB_STEP_SUMMARY.
"""
import argparse
import json
import os
import re
import sys
import time
import traceback
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

DEFAULT_OUT = Path(os.environ.get("PROBEBB2_OUT", "out/probe_bb2"))
MAX_REPORT_CHARS = 14_000
MAX_JSON_SAVE_BYTES = 1_500_000
MAX_REPORT_JSON_BYTES = 2_000_000
GLOBAL_DEADLINE_S = 19 * 60
STEP_WAIT_S = 4.0
BROWSER_TIMEOUT_MS = 75_000
HTTP_TIMEOUT_S = 30

EXAMPLE_MATCH_URL = "https://oddspedia.com/basketball/detroit-pistons-memphis-grizzlies-277631"
LIST_SCENARIOS = [
    ("A1", "https://oddspedia.com/basketball/odds", "desktop"),
    ("A2", "https://oddspedia.com/basketball/odds", "mobile"),
    ("A3", "https://oddspedia.com/basketball", "desktop"),
]
MATCH_TABS = [
    "Odds", "Offers", "Winner", "Moneyline", "Total", "Totals",
    "Over/Under", "Handicap", "Spread", "Match Info",
]
REPLAY_GEOS = ["UG", "KE", "NG"]
TARGET_BOOKS = [
    "Betika", "SportyBet", "22Bet", "1xBet", "Betway", "Melbet",
    "MSport", "SportPesa", "BetPawa", "Mozzart", "Odibets", "Bet9ja", "BetKing",
]
BOOK_PATTERNS = {
    "Betika": r"betika",
    "SportyBet": r"sporty",
    "22Bet": r"22\s?-?bet",
    "1xBet": r"1\s?-?x\s?-?bet",
    "Betway": r"bet\s?-?way",
    "Melbet": r"mel\s?-?bet",
    "MSport": r"msport",
    "SportPesa": r"sport\s?-?pesa",
    "BetPawa": r"bet\s?-?pawa",
    "Mozzart": r"mozzart",
    "Odibets": r"odi\s?-?bets?",
    "Bet9ja": r"bet\s?-?9ja",
    "BetKing": r"bet\s?-?king",
}
FORBIDDEN_KEYS = {"link", "url", "deeplink", "href", "affiliate"}
CF_MARKERS = ("just a moment", "cf-challenge", "attention required")
EMPTY_MARKERS = ("no matches", "no events", "no upcoming", "nothing to show", "no odds available")
MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
ALT_URLS = [
    "https://www.oddschecker.com/basketball/nba",
    "https://www.oddschecker.com/us/basketball/nba",
    "https://www.flashscore.com/basketball/usa/nba/",
    "https://www.surebetafrica.com/kenya/basketball",
    "https://www.surebetafrica.com/kenya/leagues/nba",
]


def utcnow():
    return datetime.now(timezone.utc)


def to_text(val):
    if val is None:
        return ""
    if isinstance(val, (bytes, bytearray)):
        return bytes(val).decode("utf-8", "replace")
    return str(val)


def collapse_ws(text, limit=None):
    cleaned = re.sub(r"\s+", " ", to_text(text)).strip()
    return cleaned[:limit] if limit is not None else cleaned


def safe_filename(name):
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name or "item").strip("._")
    return (cleaned or "item")[:80]


def last_path_segment(url):
    path = urlparse(url or "").path.rstrip("/")
    if not path:
        return "root"
    return path.rsplit("/", 1)[-1] or "root"


def is_forbidden_key(key):
    lk = str(key or "").lower()
    return lk in FORBIDDEN_KEYS or any(tok in lk for tok in ("affiliate", "deeplink"))


def scrub_data(obj, depth=0):
    """Recursively remove/mask affiliate and link-like keys before printing or saving."""
    if depth > 12:
        return "..."
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if is_forbidden_key(k):
                out[k] = "<hidden>"
            else:
                out[k] = scrub_data(v, depth + 1)
        return out
    if isinstance(obj, list):
        return [scrub_data(x, depth + 1) for x in obj[:25]]
    return obj


def sanitize_url(url):
    """Strip any query param whose name looks like link/url/deeplink/href/affiliate."""
    try:
        parsed = urlparse(url or "")
        kept = [
            (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            if not is_forbidden_key(k)
        ]
        return urlunparse(parsed._replace(query=urlencode(kept)))
    except Exception:
        return to_text(url)


def collect_distinct_bookmaker_strings(obj, out_set, depth=0):
    """Collect string values from keys containing bookmaker/bookie/provider."""
    if depth > 14:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if is_forbidden_key(k):
                continue
            lk = str(k).lower()
            if any(tok in lk for tok in ("bookmaker", "bookie", "provider")):
                if isinstance(v, str) and v.strip():
                    out_set.add(v.strip())
                elif isinstance(v, dict):
                    for sub_k in ("name", "bookmaker_name", "provider_name", "title", "slug"):
                        sv = v.get(sub_k)
                        if isinstance(sv, str) and sv.strip():
                            out_set.add(sv.strip())
                            break
            collect_distinct_bookmaker_strings(v, out_set, depth + 1)
    elif isinstance(obj, list):
        for x in obj:
            collect_distinct_bookmaker_strings(x, out_set, depth + 1)


def match_target_bookmakers(names):
    found = set()
    for b in names:
        for canon, pat in BOOK_PATTERNS.items():
            if re.search(pat, b, re.I):
                found.add(canon)
    return sorted(found)


def _find_best_list_path(obj, path="root", depth=0):
    best_len = 0
    best_path = None
    best_list = []
    if depth > 10:
        return best_len, best_path, best_list
    if isinstance(obj, list):
        dict_count = sum(1 for x in obj[:20] if isinstance(x, dict))
        if len(obj) > best_len and dict_count > 0:
            best_len = len(obj)
            best_path = path
            best_list = obj
        for idx, item in enumerate(obj[:30]):
            sub_len, sub_path, sub_list = _find_best_list_path(item, f"{path}[{idx}]", depth + 1)
            if sub_len > best_len:
                best_len = sub_len
                best_path = sub_path
                best_list = sub_list
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if is_forbidden_key(k):
                continue
            sub_len, sub_path, sub_list = _find_best_list_path(v, f"{path}.{k}", depth + 1)
            if sub_len > best_len:
                best_len = sub_len
                best_path = sub_path
                best_list = sub_list
    return best_len, best_path, best_list


def _extract_price_fields(obj, depth=0):
    keys_found = set()
    if depth > 6:
        return keys_found
    if isinstance(obj, dict):
        for k, v in obj.items():
            if is_forbidden_key(k):
                continue
            lk = str(k).lower()
            if any(tok in lk for tok in ("odd", "price", "line", "handicap", "spread", "market", "outcome", "selection", "point", "total")):
                keys_found.add(str(k))
            keys_found.update(_extract_price_fields(v, depth + 1))
    elif isinstance(obj, list):
        for x in obj[:10]:
            keys_found.update(_extract_price_fields(x, depth + 1))
    return keys_found


def inspect_per_bookmaker_candidate(data):
    """
    Determine if a parsed JSON payload is a per-bookmaker price candidate (>=3 distinct
    bookmaker-like string names) and extract its structure without secret/link fields.
    """
    book_names = set()
    collect_distinct_bookmaker_strings(data, book_names)
    distinct_count = len(book_names)
    is_candidate = distinct_count >= 3

    _, book_list_path, book_list = _find_best_list_path(data)
    price_or_market_fields = sorted(_extract_price_fields(data))[:25]
    examples = []
    if isinstance(book_list, list):
        for item in book_list[:2]:
            examples.append(scrub_data(item))

    return {
        "is_per_bookmaker_candidate": is_candidate,
        "distinct_bookmaker_count": distinct_count,
        "distinct_bookmakers": sorted(book_names)[:30],
        "target_bookmakers": match_target_bookmakers(book_names),
        "bookmaker_list_path": book_list_path or "none",
        "market_or_line_fields": price_or_market_fields,
        "example_entries": examples,
    }


def analyze_json_response(status, url, content_type, text, save_dir=None, prefix="resp", seq=0):
    raw_text = to_text(text)
    body_bytes = len(raw_text.encode("utf-8", "replace"))
    clean_url = sanitize_url(url)
    call_name = last_path_segment(clean_url)

    book_names = set()
    top_keys = []
    parsed_ok = False
    parsed_data = None
    try:
        parsed_data = json.loads(raw_text)
        parsed_ok = True
        if isinstance(parsed_data, dict):
            top_keys = [str(k) for k in list(parsed_data.keys())[:25] if not is_forbidden_key(k)]
        elif isinstance(parsed_data, list):
            top_keys = [f"<list len={len(parsed_data)}>"]
        collect_distinct_bookmaker_strings(parsed_data, book_names)
    except Exception:
        parsed_ok = False

    saved_file = None
    if save_dir is not None and body_bytes > 0:
        try:
            Path(save_dir).mkdir(parents=True, exist_ok=True)
            ext = ".json" if parsed_ok else ".txt"
            fname = f"{seq:03d}_{safe_filename(call_name)}{ext}"
            fpath = Path(save_dir) / fname
            fpath.write_bytes(raw_text.encode("utf-8", "replace")[:MAX_JSON_SAVE_BYTES])
            saved_file = str(fpath)
        except Exception:
            saved_file = None

    preview_source = json.dumps(scrub_data(parsed_data), ensure_ascii=False) if parsed_ok else raw_text
    return {
        "call_name": call_name,
        "url": clean_url,
        "content_type": to_text(content_type)[:120],
        "status": status,
        "bytes": body_bytes,
        "parsed_json": parsed_ok,
        "top_keys": top_keys,
        "snippet_300": collapse_ws(preview_source, 300),
        "distinct_bookmaker_count": len(book_names),
        "distinct_bookmakers": sorted(book_names)[:30],
        "target_bookmakers": match_target_bookmakers(book_names),
        "saved_file": saved_file,
        "_data": parsed_data if parsed_ok else None,
    }


def detect_page_flags(html_text, body_text, final_url):
    h_low = to_text(html_text).lower()
    b_low = to_text(body_text).lower()
    cf_blocked = any(m in h_low or m in b_low for m in CF_MARKERS)
    empty_state = any(m in b_low for m in EMPTY_MARKERS)
    return {
        "final_url": sanitize_url(final_url),
        "cf_blocked": cf_blocked,
        "empty_state_visible": empty_state,
    }


def count_match_like_items(data):
    """Count dicts in largest list that look like match/event items."""
    _, _, items = _find_best_list_path(data)
    if not items:
        return 0, []
    match_like = []
    team_markers = ("home", "away", "team", "opponent", "match", "event", "fixture", "slug", "start")
    for it in items:
        if isinstance(it, dict):
            keys_low = " ".join(str(k).lower() for k in it.keys())
            if any(m in keys_low for m in team_markers):
                match_like.append(it)
    return len(match_like) if match_like else len(items), items


def _wait_step(page, step_name, captured_list, prev_count, step_logs, deadline):
    if time.monotonic() > deadline:
        step_logs.append(f"{step_name}: skipped (global deadline reached)")
        return prev_count
    try:
        if page is not None:
            page.wait_for_timeout(int(STEP_WAIT_S * 1000))
        else:
            time.sleep(STEP_WAIT_S)
    except Exception as exc:
        step_logs.append(f"{step_name}: wait error ({type(exc).__name__}: {exc})")
    now_count = len(captured_list)
    delta = max(0, now_count - prev_count)
    step_logs.append(f"{step_name}: +{delta} new API calls (total {now_count})")
    return now_count


def _click_accept_cookies(page, step_logs):
    selectors_and_labels = [
        ("role_accept_all", lambda: page.get_by_role("button", name=re.compile(r"accept\s*all", re.I)).first),
        ("role_accept", lambda: page.get_by_role("button", name=re.compile(r"^\s*accept\s*$", re.I)).first),
        ("role_agree", lambda: page.get_by_role("button", name=re.compile(r"(i\s*)?agree", re.I)).first),
        ("css_onetrust", lambda: page.locator("#onetrust-accept-btn-handler, button[id*='accept']").first),
        ("text_accept_all", lambda: page.get_by_text(re.compile(r"accept\s*all", re.I)).first),
    ]
    for label, getter in selectors_and_labels:
        try:
            el = getter()
            el.click(timeout=2000)
            step_logs.append(f"cookie click succeeded via {label}")
            return label
        except Exception:
            continue
    step_logs.append("cookie click: no matching button clicked")
    return None


def _take_screenshot(page, out_path, step_logs, tag):
    try:
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        try:
            page.screenshot(path=str(out_path), full_page=True, timeout=15000)
        except TypeError:
            page.screenshot(path=str(out_path))
        step_logs.append(f"screenshot saved ({tag}): {out_path}")
        return str(out_path)
    except Exception as exc:
        step_logs.append(f"screenshot failed ({tag}): {type(exc).__name__}: {exc}")
        return None


def _collect_links_and_text(page, scenario_result):
    try:
        html_str = to_text(page.content())
    except Exception:
        html_str = ""
    try:
        body_txt = to_text(page.inner_text("body"))
    except Exception:
        body_txt = re.sub(r"<[^>]+>", " ", html_str)
    try:
        title_txt = to_text(page.title())
    except Exception:
        title_txt = ""
    try:
        cur_url = to_text(page.url)
    except Exception:
        cur_url = scenario_result.get("url", "")

    all_links = []
    bb_hrefs = []
    try:
        raw_hrefs = page.evaluate(
            "Array.from(document.querySelectorAll('a')).map(a => a.getAttribute('href') || a.href || '')"
        )
        all_links = list(raw_hrefs or [])
        for h in all_links:
            if "/basketball/" in to_text(h):
                path_only = urlparse(to_text(h)).path if "://" in to_text(h) else to_text(h)
                if path_only not in bb_hrefs:
                    bb_hrefs.append(path_only)
    except Exception as exc:
        scenario_result["errors"].append(f"link extraction error: {type(exc).__name__}: {exc}")

    flags = detect_page_flags(html_str, body_txt, cur_url)
    scenario_result["title"] = title_txt
    scenario_result["final_url"] = flags["final_url"]
    scenario_result["cf_blocked"] = flags["cf_blocked"]
    scenario_result["empty_state_visible"] = flags["empty_state_visible"]
    scenario_result["body_text_1500"] = collapse_ws(body_txt, 1500)
    scenario_result["all_a_count"] = len(all_links)
    scenario_result["basketball_a_count"] = len(bb_hrefs)
    scenario_result["basketball_hrefs_sample"] = bb_hrefs[:12]
    scenario_result["basketball_hrefs_all"] = bb_hrefs


def run_scenario(scenario_id, url, mode, out_dir, deadline, StealthySession):
    scen_dir = Path(out_dir) / scenario_id
    scen_dir.mkdir(parents=True, exist_ok=True)
    res = {
        "scenario": scenario_id,
        "url": url,
        "mode": mode,
        "status": None,
        "seconds": 0.0,
        "title": "",
        "final_url": url,
        "cf_blocked": False,
        "empty_state_visible": False,
        "body_text_1500": "",
        "all_a_count": 0,
        "basketball_a_count": 0,
        "basketball_hrefs_sample": [],
        "basketball_hrefs_all": [],
        "dropdown_options": [],
        "screenshots": [],
        "steps_log": [],
        "api_calls": [],
        "errors": [],
        "cookies": [],
        "user_agent": None,
    }
    if time.monotonic() > deadline:
        res["steps_log"].append("skipped before start (global deadline exceeded)")
        return res

    captured = []
    seq_holder = [0]

    def page_setup(page):
        if mode == "mobile":
            try:
                page.set_viewport_size({"width": 390, "height": 844})
                res["steps_log"].append("mobile viewport 390x844 set in page_setup")
            except Exception as exc:
                res["errors"].append(f"mobile viewport failed: {type(exc).__name__}: {exc}")
            try:
                if hasattr(page, "context") and hasattr(page.context, "set_default_timeout"):
                    pass
                # Attempt mobile UA override via page/context if supported
                try:
                    page.set_extra_http_headers({"User-Agent": MOBILE_UA})
                    res["steps_log"].append("mobile User-Agent set via page.set_extra_http_headers")
                except Exception as exc_ua:
                    res["errors"].append(f"mobile UA not supported directly on page: {type(exc_ua).__name__}: {exc_ua}")
            except Exception as exc:
                res["errors"].append(f"mobile UA setup error: {type(exc).__name__}: {exc}")

        def on_response(resp):
            if time.monotonic() > deadline:
                return
            try:
                r_url = to_text(getattr(resp, "url", ""))
                headers = getattr(resp, "headers", None) or {}
                ctype = ""
                try:
                    ctype = to_text(headers.get("content-type", "") if hasattr(headers, "get") else "")
                except Exception:
                    ctype = ""
                if "/api/" in r_url.lower() or "json" in ctype.lower():
                    body_txt = ""
                    try:
                        body_txt = to_text(resp.text())
                    except Exception:
                        try:
                            body_txt = to_text(resp.body())
                        except Exception:
                            body_txt = ""
                    seq_holder[0] += 1
                    info = analyze_json_response(
                        getattr(resp, "status", None),
                        r_url,
                        ctype,
                        body_txt,
                        save_dir=scen_dir,
                        prefix=scenario_id,
                        seq=seq_holder[0],
                    )
                    captured.append(info)
            except Exception as exc:
                res["errors"].append(f"on_response error: {type(exc).__name__}: {exc}")

        try:
            page.on("response", on_response)
            res["steps_log"].append("response listener attached in page_setup")
        except Exception as exc:
            res["errors"].append(f"page.on('response') failed: {type(exc).__name__}: {exc}")
        return page

    def page_action(page):
        prev_cnt = len(captured)
        if mode == "mobile":
            try:
                page.reload(wait_until="domcontentloaded", timeout=20000)
                prev_cnt = _wait_step(page, "mobile reload", captured, prev_cnt, res["steps_log"], deadline)
            except Exception as exc:
                res["errors"].append(f"mobile reload error: {type(exc).__name__}: {exc}")

        # Step 1: click cookie banner "Accept all"
        _click_accept_cookies(page, res["steps_log"])
        prev_cnt = _wait_step(page, "step 1 (accept cookies)", captured, prev_cnt, res["steps_log"], deadline)
        ss1 = _take_screenshot(page, scen_dir / f"{scenario_id}_step1.png", res["steps_log"], "step 1")
        if ss1:
            res["screenshots"].append(ss1)

        # Step 2: wait for network idle
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
            res["steps_log"].append("networkidle reached")
        except Exception as exc:
            res["steps_log"].append(f"networkidle timeout/note: {type(exc).__name__}")
        prev_cnt = _wait_step(page, "step 2 (network idle)", captured, prev_cnt, res["steps_log"], deadline)

        # Step 3: scroll down in 3 steps
        for s_idx in range(1, 4):
            if time.monotonic() > deadline:
                break
            try:
                page.mouse.wheel(0, 1800)
            except Exception:
                try:
                    page.evaluate("window.scrollBy(0, 1800)")
                except Exception:
                    pass
            prev_cnt = _wait_step(page, f"step 3.{s_idx} (scroll {s_idx}/3)", captured, prev_cnt, res["steps_log"], deadline)

        # Step 4: click "Odds" tab if present
        clicked_odds = False
        for loc_fn in (
            lambda: page.get_by_role("tab", name=re.compile(r"^\s*odds\s*$", re.I)).first,
            lambda: page.get_by_role("button", name=re.compile(r"^\s*odds\s*$", re.I)).first,
            lambda: page.get_by_text(re.compile(r"^\s*odds\s*$", re.I)).first,
        ):
            try:
                loc_fn().click(timeout=1800)
                clicked_odds = True
                res["steps_log"].append("clicked 'Odds' tab")
                break
            except Exception:
                continue
        if not clicked_odds:
            res["steps_log"].append("'Odds' tab not clicked (not found or not clickable)")
        prev_cnt = _wait_step(page, "step 4 (odds tab)", captured, prev_cnt, res["steps_log"], deadline)
        ss4 = _take_screenshot(page, scen_dir / f"{scenario_id}_step4.png", res["steps_log"], "step 4")
        if ss4:
            res["screenshots"].append(ss4)

        # Step 5: click date arrow ">" once (tomorrow) and then once more
        for arrow_idx in (1, 2):
            if time.monotonic() > deadline:
                break
            clicked_arrow = False
            for loc_fn in (
                lambda: page.locator("button[aria-label*='next' i], button[class*='next' i]").first,
                lambda: page.get_by_role("button", name=re.compile(r"^(>|›|»|next)$", re.I)).first,
                lambda: page.locator("button").filter(has_text=re.compile(r"^\s*[>›»]\s*$")).first,
            ):
                try:
                    loc_fn().click(timeout=1800)
                    clicked_arrow = True
                    res["steps_log"].append(f"clicked date arrow '>' #{arrow_idx}")
                    break
                except Exception:
                    continue
            if not clicked_arrow:
                res["steps_log"].append(f"date arrow '>' #{arrow_idx} not found/clickable")
            prev_cnt = _wait_step(page, f"step 5.{arrow_idx} (date arrow {arrow_idx})", captured, prev_cnt, res["steps_log"], deadline)
        ss5 = _take_screenshot(page, scen_dir / f"{scenario_id}_step5.png", res["steps_log"], "step 5")
        if ss5:
            res["screenshots"].append(ss5)

        # Step 6: open market dropdown and log option labels (text only)
        opts_found = []
        opened_dd = False
        for loc_fn in (
            lambda: page.get_by_text(re.compile(r"full\s*time\s*result", re.I)).first,
            lambda: page.get_by_role("combobox").first,
            lambda: page.locator("[class*='dropdown' i], [class*='select' i], button[aria-haspopup='listbox']").first,
        ):
            try:
                loc_fn().click(timeout=1800)
                opened_dd = True
                page.wait_for_timeout(800)
                break
            except Exception:
                continue
        if opened_dd:
            try:
                raw_opts = page.evaluate(
                    "Array.from(document.querySelectorAll('[role=\"option\"], option, li, [class*=\"option\" i], [class*=\"menu-item\" i]'))"
                    ".map(el => (el.innerText || el.textContent || '').trim()).filter(Boolean).slice(0, 40)"
                )
                for o in raw_opts or []:
                    clean_o = collapse_ws(o, 80)
                    if clean_o and clean_o not in opts_found:
                        opts_found.append(clean_o)
            except Exception as exc:
                res["errors"].append(f"dropdown option read failed: {type(exc).__name__}: {exc}")
        res["dropdown_options"] = opts_found[:30]
        prev_cnt = _wait_step(page, f"step 6 (market dropdown: {len(opts_found)} labels)", captured, prev_cnt, res["steps_log"], deadline)

        # Step 7: collect page text, links, flags, cookies, UA
        _collect_links_and_text(page, res)
        try:
            res["cookies"] = list(page.context.cookies())
        except Exception:
            pass
        try:
            res["user_agent"] = to_text(page.evaluate("navigator.userAgent"))
        except Exception:
            pass
        res["steps_log"].append(
            f"step 7 collected: all_a={res['all_a_count']}, bb_a={res['basketball_a_count']}"
        )
        return page

    t0 = time.monotonic()
    try:
        try:
            sess_cm = StealthySession(headless=True, record_requests=True, solve_cloudflare=True)
        except TypeError:
            sess_cm = StealthySession(headless=True, solve_cloudflare=True)
        with sess_cm as session:
            kwargs = dict(
                network_idle=True,
                timeout=BROWSER_TIMEOUT_MS,
                wait=2000,
                page_setup=page_setup,
                page_action=page_action,
            )
            try:
                pg = session.fetch(url, **kwargs)
            except TypeError:
                kwargs.pop("page_setup", None)
                pg = session.fetch(url, **kwargs)
            res["status"] = getattr(pg, "status", None)
            if not res["body_text_1500"]:
                html_fallback = to_text(getattr(pg, "html_content", "") or getattr(pg, "body", ""))
                if html_fallback and not res["title"]:
                    m_t = re.search(r"<title[^>]*>(.*?)</title>", html_fallback, re.I | re.S)
                    if m_t:
                        res["title"] = collapse_ws(m_t.group(1), 160)
                flags = detect_page_flags(html_fallback, html_fallback, url)
                res["cf_blocked"] = res["cf_blocked"] or flags["cf_blocked"]
                res["empty_state_visible"] = res["empty_state_visible"] or flags["empty_state_visible"]
    except Exception as exc:
        res["errors"].append(f"scenario {scenario_id} failed: {type(exc).__name__}: {exc}")
        res["errors"].append(traceback.format_exc()[-600:])

    res["seconds"] = round(time.monotonic() - t0, 1)
    res["api_calls"] = captured
    return res


def run_match_page(match_url, label, out_dir, deadline, StealthySession):
    m_dir = Path(out_dir) / f"match_{safe_filename(label)}"
    m_dir.mkdir(parents=True, exist_ok=True)
    m_path = urlparse(match_url).path
    m_id_match = re.search(r"-(\d+)(?:/)?$", m_path)
    match_numeric_id = m_id_match.group(1) if m_id_match else ""

    out = {
        "label": label,
        "url": sanitize_url(match_url),
        "match_numeric_id": match_numeric_id,
        "status": None,
        "seconds": 0.0,
        "tabs_found_or_clicked": [],
        "screenshot": None,
        "api_calls": [],
        "id_matching_calls": [],
        "per_bookmaker_candidates": [],
        "errors": [],
    }
    if not match_url or time.monotonic() > deadline:
        out["errors"].append("skipped (missing URL or global deadline reached)")
        return out

    captured = []
    seq_holder = [0]

    def page_setup(page):
        def on_response(resp):
            if time.monotonic() > deadline:
                return
            try:
                r_url = to_text(getattr(resp, "url", ""))
                headers = getattr(resp, "headers", None) or {}
                ctype = to_text(headers.get("content-type", "") if hasattr(headers, "get") else "")
                if "/api/" in r_url.lower() or "json" in ctype.lower():
                    body_txt = ""
                    try:
                        body_txt = to_text(resp.text())
                    except Exception:
                        body_txt = ""
                    seq_holder[0] += 1
                    info = analyze_json_response(
                        getattr(resp, "status", None),
                        r_url,
                        ctype,
                        body_txt,
                        save_dir=m_dir,
                        prefix=label,
                        seq=seq_holder[0],
                    )
                    captured.append(info)
            except Exception as exc:
                out["errors"].append(f"match on_response error: {type(exc).__name__}: {exc}")

        try:
            page.on("response", on_response)
        except Exception as exc:
            out["errors"].append(f"match page.on error: {type(exc).__name__}: {exc}")
        return page

    def page_action(page):
        _click_accept_cookies(page, out["errors"])
        try:
            page.wait_for_timeout(int(STEP_WAIT_S * 1000))
        except Exception:
            pass
        for tab_name in MATCH_TABS:
            if time.monotonic() > deadline:
                break
            clicked = False
            for loc_fn in (
                lambda t=tab_name: page.get_by_role("tab", name=re.compile(rf"^\s*{re.escape(t)}\s*$", re.I)).first,
                lambda t=tab_name: page.get_by_role("button", name=re.compile(rf"^\s*{re.escape(t)}\s*$", re.I)).first,
                lambda t=tab_name: page.get_by_text(re.compile(rf"^\s*{re.escape(t)}\s*$", re.I)).first,
            ):
                try:
                    loc_fn().click(timeout=1200)
                    clicked = True
                    out["tabs_found_or_clicked"].append(tab_name)
                    page.wait_for_timeout(1500)
                    break
                except Exception:
                    continue
            if not clicked:
                pass
        for _ in range(3):
            if time.monotonic() > deadline:
                break
            try:
                page.mouse.wheel(0, 1500)
                page.wait_for_timeout(1000)
            except Exception:
                pass
        ss = _take_screenshot(page, m_dir / f"{safe_filename(label)}_match.png", out["errors"], "match")
        if ss:
            out["screenshot"] = ss
        return page

    t0 = time.monotonic()
    try:
        try:
            sess_cm = StealthySession(headless=True, record_requests=True, solve_cloudflare=True)
        except TypeError:
            sess_cm = StealthySession(headless=True, solve_cloudflare=True)
        with sess_cm as session:
            kwargs = dict(
                network_idle=True,
                timeout=BROWSER_TIMEOUT_MS,
                wait=2000,
                page_setup=page_setup,
                page_action=page_action,
            )
            try:
                pg = session.fetch(match_url, **kwargs)
            except TypeError:
                kwargs.pop("page_setup", None)
                pg = session.fetch(match_url, **kwargs)
            out["status"] = getattr(pg, "status", None)
    except Exception as exc:
        out["errors"].append(f"match fetch failed: {type(exc).__name__}: {exc}")

    out["seconds"] = round(time.monotonic() - t0, 1)
    for call in captured:
        q_str = urlparse(call["url"]).query
        has_id = bool(match_numeric_id and match_numeric_id in q_str)
        call_summary = {
            "call_name": call["call_name"],
            "url": call["url"],
            "status": call["status"],
            "bytes": call["bytes"],
            "distinct_bookmaker_count": call["distinct_bookmaker_count"],
            "has_match_id_in_query": has_id,
        }
        out["api_calls"].append(call_summary)
        if has_id:
            out["id_matching_calls"].append(call["url"])
        if call.get("_data") is not None:
            cand = inspect_per_bookmaker_candidate(call["_data"])
            if cand["is_per_bookmaker_candidate"]:
                cand["call_name"] = call["call_name"]
                cand["url"] = call["url"]
                out["per_bookmaker_candidates"].append(cand)
        call.pop("_data", None)

    return out


def _replace_geo_in_url(url, geo):
    parsed = urlparse(url)
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    keys = {k for k, _ in pairs}
    updated = []
    for k, v in pairs:
        if k in ("geoCode", "bookmakerGeoCode", "geo", "countryCode"):
            updated.append((k, geo))
        else:
            updated.append((k, v))
    if "geoCode" not in keys:
        updated.append(("geoCode", geo))
    if "bookmakerGeoCode" not in keys:
        updated.append(("bookmakerGeoCode", geo))
    return urlunparse(parsed._replace(query=urlencode(updated)))


def run_part_c_replay(best_call, cookies_list, user_agent, out_dir, deadline, StealthySession):
    part_c = {
        "best_list_call": sanitize_url(best_call["url"]) if best_call else None,
        "has_geo_param": False,
        "geo_replays": [],
        "fetcher_cookie_reuse": None,
        "errors": [],
    }
    if not best_call or not best_call.get("url"):
        part_c["errors"].append("no list-call candidate with match-like items found in Part A")
        return part_c
    if time.monotonic() > deadline:
        part_c["errors"].append("skipped Part C (global deadline reached)")
        return part_c

    orig_url = best_call["url"]
    q_keys = {k for k, _ in parse_qsl(urlparse(orig_url).query, keep_blank_values=True)}
    has_geo = bool(q_keys & {"geoCode", "bookmakerGeoCode", "geo", "countryCode"})
    part_c["has_geo_param"] = has_geo

    if has_geo:
        try:
            try:
                sess_cm = StealthySession(headless=True, record_requests=True, solve_cloudflare=True)
            except TypeError:
                sess_cm = StealthySession(headless=True, solve_cloudflare=True)
            with sess_cm as session:
                for geo in REPLAY_GEOS:
                    if time.monotonic() > deadline:
                        break
                    target_u = _replace_geo_in_url(orig_url, geo)
                    holder = {"status": None, "text": "", "err": None}

                    def replay_action(page, u=target_u):
                        try:
                            res_js = page.evaluate(
                                "async (fetchUrl) => {"
                                "  const r = await fetch(fetchUrl, {credentials: 'include'});"
                                "  const t = await r.text();"
                                "  return {status: r.status, text: t};"
                                "}",
                                u,
                            )
                            holder["status"] = res_js.get("status")
                            holder["text"] = to_text(res_js.get("text", ""))
                        except Exception as exc:
                            holder["err"] = f"{type(exc).__name__}: {exc}"
                        return page

                    try:
                        session.fetch(orig_url, network_idle=True, timeout=BROWSER_TIMEOUT_MS, wait=1000, page_action=replay_action)
                    except Exception as exc:
                        holder["err"] = holder["err"] or f"{type(exc).__name__}: {exc}"

                    item_cnt = 0
                    book_set = set()
                    try:
                        parsed = json.loads(holder["text"])
                        item_cnt, _ = count_match_like_items(parsed)
                        collect_distinct_bookmaker_strings(parsed, book_set)
                    except Exception:
                        pass

                    part_c["geo_replays"].append({
                        "geo": geo,
                        "status": holder["status"],
                        "bytes": len(holder["text"].encode("utf-8", "replace")),
                        "items": item_cnt,
                        "distinct_bookmakers_count": len(book_set),
                        "distinct_bookmakers": sorted(book_set)[:25],
                        "target_bookmakers": match_target_bookmakers(book_set),
                        "error": holder["err"],
                    })
        except Exception as exc:
            part_c["errors"].append(f"Part C browser replay error: {type(exc).__name__}: {exc}")

    # Test plain Fetcher.get with impersonate="chrome", same UA, and cookies from browser
    try:
        from scrapling.fetchers import Fetcher
        cookie_dict = {
            c["name"]: c["value"]
            for c in (cookies_list or [])
            if isinstance(c, dict) and c.get("name") and c.get("value") is not None
        }
        headers = {"User-Agent": user_agent} if user_agent else {}
        t0 = time.monotonic()
        resp = Fetcher.get(
            orig_url,
            impersonate="chrome",
            headers=headers,
            cookies=cookie_dict,
            timeout=HTTP_TIMEOUT_S,
        )
        elapsed = round(time.monotonic() - t0, 2)
        body_txt = to_text(getattr(resp, "body", b""))
        part_c["fetcher_cookie_reuse"] = {
            "status": getattr(resp, "status", None),
            "bytes": len(body_txt.encode("utf-8", "replace")),
            "seconds": elapsed,
        }
    except Exception as exc:
        part_c["fetcher_cookie_reuse"] = {"error": f"{type(exc).__name__}: {exc}"}

    return part_c


def run_part_d_alternatives(deadline):
    results = []
    try:
        from scrapling.fetchers import Fetcher
    except Exception as exc:
        return [{"url": u, "error": f"Fetcher import failed: {exc}"} for u in ALT_URLS]

    for url in ALT_URLS:
        if time.monotonic() > deadline:
            results.append({"url": url, "error": "skipped (global deadline reached)"})
            continue
        t0 = time.monotonic()
        row = {
            "url": url,
            "status": None,
            "bytes": 0,
            "title": "",
            "cf_text": False,
            "target_bookmakers_count": 0,
            "target_bookmakers": [],
            "error": None,
        }
        try:
            pg = Fetcher.get(url, impersonate="chrome", timeout=HTTP_TIMEOUT_S)
            elapsed = round(time.monotonic() - t0, 2)
            row["seconds"] = elapsed
            row["status"] = getattr(pg, "status", None)
            html_txt = to_text(getattr(pg, "html_content", "") or getattr(pg, "body", b""))
            row["bytes"] = len(html_txt.encode("utf-8", "replace"))
            m_title = re.search(r"<title[^>]*>(.*?)</title>", html_txt, re.I | re.S)
            if m_title:
                row["title"] = collapse_ws(m_title.group(1), 120)
            low_html = html_txt.lower()
            row["cf_text"] = any(m in low_html for m in CF_MARKERS)
            found_books = []
            for canon, pat in BOOK_PATTERNS.items():
                if re.search(pat, html_txt, re.I):
                    found_books.append(canon)
            row["target_bookmakers"] = found_books
            row["target_bookmakers_count"] = len(found_books)
        except Exception as exc:
            row["error"] = f"{type(exc).__name__}: {exc}"
        results.append(row)
    return results


def build_report_data(
    scenarios,
    match_results,
    part_c,
    part_d,
    best_list_call_meta,
    errors,
):
    agg_calls = defaultdict(lambda: {
        "call_name": "",
        "scenarios": set(),
        "methods": {"GET"},
        "statuses": set(),
        "count": 0,
        "max_bytes": 0,
        "distinct_books": set(),
    })

    for sc in scenarios:
        for c in sc.get("api_calls", []):
            key = c["call_name"]
            entry = agg_calls[key]
            entry["call_name"] = key
            entry["scenarios"].add(sc["scenario"])
            entry["statuses"].add(str(c.get("status")))
            entry["count"] += 1
            entry["max_bytes"] = max(entry["max_bytes"], int(c.get("bytes") or 0))
            for b in c.get("distinct_bookmakers", []):
                entry["distinct_books"].add(b)

    for mr in match_results:
        for c in mr.get("api_calls", []):
            key = c["call_name"]
            entry = agg_calls[key]
            entry["call_name"] = key
            entry["scenarios"].add(f"B:{mr['label']}")
            entry["statuses"].add(str(c.get("status")))
            entry["count"] += 1
            entry["max_bytes"] = max(entry["max_bytes"], int(c.get("bytes") or 0))
            for b in c.get("distinct_bookmakers", []):
                entry["distinct_books"].add(b)

    distinct_calls_table = []
    for k in sorted(agg_calls.keys()):
        v = agg_calls[k]
        distinct_calls_table.append({
            "call_name": k,
            "scenarios": sorted(v["scenarios"]),
            "method": "GET",
            "status": ",".join(sorted(v["statuses"])),
            "count": v["count"],
            "max_bytes": v["max_bytes"],
            "bookmaker_name_count": len(v["distinct_books"]),
        })

    return {
        "generated_at": utcnow().isoformat(timespec="seconds"),
        "distinct_api_calls": distinct_calls_table,
        "best_list_call": best_list_call_meta,
        "scenarios": [
            {k: v for k, v in sc.items() if k not in ("cookies", "user_agent", "basketball_hrefs_all")}
            for sc in scenarios
        ],
        "match_pages": match_results,
        "part_c": part_c,
        "part_d": part_d,
        "errors": errors,
    }


def render_markdown_report(report_data):
    """Render report.md in strict section order (1..7), truncating 6 & 7 first if >14,000 chars."""
    sec1 = [
        "# Oddspedia Basketball Diagnostic Report",
        "",
        "## 1. All Distinct API Calls",
        "| Call Name | Scenarios | Method | Status | Count | Max Bytes | Bookmaker Names |",
        "|---|---|---|---|---:|---:|---:|",
    ]
    d_calls = report_data.get("distinct_api_calls") or []
    if d_calls:
        for row in d_calls:
            sec1.append(
                f"| `{row['call_name']}` | {','.join(row['scenarios'])} | {row['method']} | "
                f"{row['status']} | {row['count']} | {row['max_bytes']} | {row['bookmaker_name_count']} |"
            )
    else:
        sec1.append("| none | - | - | - | 0 | 0 | 0 |")

    scenarios = report_data.get("scenarios") or []
    match_pages = report_data.get("match_pages") or []
    any_bb_links = any((sc.get("basketball_a_count") or 0) > 0 for sc in scenarios)
    any_not_empty = any(not sc.get("empty_state_visible") for sc in scenarios)
    any_nba_visible = any(
        "nba" in (sc.get("body_text_1500") or "").lower()
        or any("nba" in h.lower() for h in (sc.get("basketball_hrefs_sample") or []))
        for sc in scenarios
    )
    any_cf_block = any(bool(sc.get("cf_blocked")) for sc in scenarios)
    any_screenshots = any(bool(sc.get("screenshots")) for sc in scenarios) or any(
        bool(mp.get("screenshot")) for mp in match_pages
    )
    best_lc = report_data.get("best_list_call") or {}
    best_lc_name = best_lc.get("call_name") or "none"
    pb_cands = []
    for mp in match_pages:
        for c in mp.get("per_bookmaker_candidates") or []:
            pb_cands.append(c.get("call_name") or c.get("url"))
    pb_summary = ", ".join(dict.fromkeys(pb_cands)) if pb_cands else "none with >=3 distinct bookmakers"

    sec2 = [
        "",
        "## 2. Verdict",
        f"- Any NBA matches / basketball links visible in list scenarios: {'YES' if (any_nba_visible or any_bb_links or any_not_empty) else 'NO / UNCONFIRMED'} (basketball links seen: {'YES' if any_bb_links else 'NO'})",
        f"- List call with most match-like items: `{best_lc_name}` (items: {best_lc.get('match_like_items', 0)})",
        f"- Per-bookmaker price candidate call(s): {pb_summary}",
        f"- Cloudflare block detected in list scenarios: {'YES' if any_cf_block else 'NO'}",
        f"- Screenshots saved: {'YES' if any_screenshots else 'NO'}",
    ]

    sec3 = ["", "## 3. Part B Match Page Candidates & JSON Shape"]
    if not match_pages:
        sec3.append("- No match pages evaluated.")
    for mp in match_pages:
        sec3.append(
            f"- **{mp.get('label')}** (`{mp.get('url')}`, id=`{mp.get('match_numeric_id')}`, "
            f"status={mp.get('status')}, calls={len(mp.get('api_calls') or [])}, "
            f"id-matching calls={len(mp.get('id_matching_calls') or [])}, "
            f"tabs clicked={mp.get('tabs_found_or_clicked')})"
        )
        cands = mp.get("per_bookmaker_candidates") or []
        if not cands:
            sec3.append("  - Per-bookmaker candidates (>=3 distinct bookmakers): none")
        for c in cands:
            sec3.append(
                f"  - Candidate `{c.get('call_name')}`: {c.get('distinct_bookmaker_count')} distinct bookmakers "
                f"(target matches: {c.get('target_bookmakers')}), path=`{c.get('bookmaker_list_path')}`, "
                f"market/line fields={c.get('market_or_line_fields')[:12]}"
            )
            ex_str = json.dumps(c.get("example_entries") or [], ensure_ascii=False)[:400]
            sec3.append(f"    - Examples (links hidden): {ex_str}")

    part_c = report_data.get("part_c") or {}
    sec4 = [
        "",
        "## 4. Part C Replay Results",
        f"- Best list call: `{part_c.get('best_list_call') or 'none'}` | has geo param: {part_c.get('has_geo_param')}",
        "| Geo | Status | Bytes | Match-like Items | Bookmakers Count | Target Bookmakers | Error |",
        "|---|---:|---:|---:|---:|---|---|",
    ]
    geo_rows = part_c.get("geo_replays") or []
    if geo_rows:
        for gr in geo_rows:
            sec4.append(
                f"| {gr.get('geo')} | {gr.get('status')} | {gr.get('bytes')} | {gr.get('items')} | "
                f"{gr.get('distinct_bookmakers_count')} | {','.join(gr.get('target_bookmakers') or []) or '-'} | "
                f"{gr.get('error') or '-'} |"
            )
    else:
        sec4.append("| - | - | - | - | - | - | no geo replay run |")
    sec4.append(f"- Fetcher.get (impersonate=chrome + UA + cookies): {json.dumps(part_c.get('fetcher_cookie_reuse'), ensure_ascii=False)}")

    part_d = report_data.get("part_d") or []
    sec5 = [
        "",
        "## 5. Part D Alternative Sites (Fetcher.get)",
        "| URL | Status | Bytes | Title | CF Text | Target Books Count | Error |",
        "|---|---:|---:|---|---|---:|---|",
    ]
    if part_d:
        for dr in part_d:
            sec5.append(
                f"| {dr.get('url')} | {dr.get('status')} | {dr.get('bytes')} | "
                f"{collapse_ws(dr.get('title'), 50)} | {'YES' if dr.get('cf_text') else 'NO'} | "
                f"{dr.get('target_bookmakers_count', 0)} | {dr.get('error') or '-'} |"
            )
    else:
        sec5.append("| - | - | - | - | - | 0 | none |")

    sec6 = ["", "## 6. Per-Scenario Details"]
    for sc in scenarios:
        sec6.append(
            f"- **{sc.get('scenario')}** ({sc.get('mode')}, `{sc.get('final_url')}`, status={sc.get('status')}, "
            f"{sc.get('seconds')}s, title=`{collapse_ws(sc.get('title'), 70)}`, cf={sc.get('cf_blocked')}, "
            f"empty={sc.get('empty_state_visible')}, all_a={sc.get('all_a_count')}, bb_a={sc.get('basketball_a_count')})"
        )
        sec6.append(f"  - Sample /basketball/ hrefs: {sc.get('basketball_hrefs_sample')}")
        sec6.append(f"  - Dropdown options: {sc.get('dropdown_options')[:15]}")
        sec6.append(f"  - Steps: {' ; '.join(sc.get('steps_log') or [])[:500]}")
        sec6.append(f"  - Text snippet: {collapse_ws(sc.get('body_text_1500'), 300)}")

    sec7 = ["", "## 7. Errors"]
    all_errs = list(report_data.get("errors") or [])
    for sc in scenarios:
        for e in sc.get("errors") or []:
            all_errs.append(f"[{sc.get('scenario')}] {e}")
    for mp in match_pages:
        for e in mp.get("errors") or []:
            all_errs.append(f"[match:{mp.get('label')}] {e}")
    for e in part_c.get("errors") or []:
        all_errs.append(f"[part_c] {e}")
    if all_errs:
        for e in all_errs[:30]:
            sec7.append(f"- {collapse_ws(e, 240)}")
    else:
        sec7.append("- None")

    head_text = "\n".join(sec1 + sec2 + sec3 + sec4 + sec5) + "\n"
    tail_text = "\n".join(sec6 + sec7) + "\n"

    if len(head_text) >= MAX_REPORT_CHARS:
        return head_text[:MAX_REPORT_CHARS]

    remaining = MAX_REPORT_CHARS - len(head_text)
    if len(tail_text) <= remaining:
        return head_text + tail_text

    # Shorten section 7 first, then section 6, never touching sections 1-5
    sec7_compact = ["", "## 7. Errors", f"- Total errors: {len(all_errs)}"]
    if all_errs:
        sec7_compact.append(f"- First error: {collapse_ws(all_errs[0], 180)}")
    sec7_str = "\n".join(sec7_compact) + "\n"

    sec6_compact = ["", "## 6. Per-Scenario Details"]
    for sc in scenarios:
        sec6_compact.append(
            f"- {sc.get('scenario')}: status={sc.get('status')} bb_a={sc.get('basketball_a_count')} "
            f"cf={sc.get('cf_blocked')} empty={sc.get('empty_state_visible')}"
        )
    sec6_str = "\n".join(sec6_compact) + "\n"

    combined_compact = head_text + sec6_str + sec7_str
    if len(combined_compact) <= MAX_REPORT_CHARS:
        return combined_compact

    allowed_67 = max(0, MAX_REPORT_CHARS - len(head_text) - len(sec7_str))
    return head_text + sec6_str[:allowed_67] + sec7_str


def main(argv=None):
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args, _ = parser.parse_known_args(argv)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + GLOBAL_DEADLINE_S
    global_errors = []

    try:
        from scrapling.fetchers import StealthySession
    except Exception as exc:
        global_errors.append(f"StealthySession import failed: {type(exc).__name__}: {exc}")
        StealthySession = None

    scenarios = []
    best_list_call_meta = None
    best_match_like_count = -1
    best_cookies = []
    best_ua = None
    picked_nba_link = None

    if StealthySession is not None:
        for sc_id, sc_url, sc_mode in LIST_SCENARIOS:
            sc_res = run_scenario(sc_id, sc_url, sc_mode, out_dir, deadline, StealthySession)
            scenarios.append(sc_res)

            for href in sc_res.get("basketball_hrefs_all") or []:
                full_u = href if href.startswith("http") else f"https://oddspedia.com{href}"
                if "nba" in full_u.lower() and not picked_nba_link:
                    picked_nba_link = full_u
            if not picked_nba_link and sc_res.get("basketball_hrefs_all"):
                first_h = sc_res["basketball_hrefs_all"][0]
                picked_nba_link = first_h if first_h.startswith("http") else f"https://oddspedia.com{first_h}"

            for call in sc_res.get("api_calls") or []:
                p_data = call.get("_data")
                if p_data is not None:
                    m_cnt, _ = count_match_like_items(p_data)
                    if m_cnt > best_match_like_count:
                        best_match_like_count = m_cnt
                        best_list_call_meta = {
                            "scenario": sc_id,
                            "call_name": call["call_name"],
                            "url": call["url"],
                            "match_like_items": m_cnt,
                        }
                        best_cookies = sc_res.get("cookies") or []
                        best_ua = sc_res.get("user_agent")

    match_results = []
    if StealthySession is not None and time.monotonic() <= deadline:
        match_targets = [("example", EXAMPLE_MATCH_URL)]
        if picked_nba_link and picked_nba_link != EXAMPLE_MATCH_URL:
            match_targets.append(("upcoming_nba", picked_nba_link))
        for m_label, m_url in match_targets:
            match_results.append(run_match_page(m_url, m_label, out_dir, deadline, StealthySession))

    part_c = run_part_c_replay(
        best_list_call_meta,
        best_cookies,
        best_ua,
        out_dir,
        deadline,
        StealthySession,
    )
    part_d = run_part_d_alternatives(deadline)

    # Strip internal _data before serializing report.json
    for sc in scenarios:
        for c in sc.get("api_calls") or []:
            c.pop("_data", None)

    report_data = build_report_data(
        scenarios=scenarios,
        match_results=match_results,
        part_c=part_c,
        part_d=part_d,
        best_list_call_meta=best_list_call_meta,
        errors=global_errors,
    )

    md_text = render_markdown_report(report_data)
    (out_dir / "report.md").write_text(md_text, encoding="utf-8")

    json_str = json.dumps(report_data, ensure_ascii=False, default=str, indent=2)
    (out_dir / "report.json").write_text(json_str[:MAX_REPORT_JSON_BYTES], encoding="utf-8")

    gh_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh_summary:
        try:
            with open(gh_summary, "a", encoding="utf-8") as fh:
                fh.write("\n" + md_text + "\n")
        except Exception as exc:
            print(f"Warning: failed writing GITHUB_STEP_SUMMARY: {exc}", file=sys.stderr)

    print(md_text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
