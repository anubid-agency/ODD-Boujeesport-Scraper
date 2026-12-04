import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Set, Tuple

ODDSPEDIA_API_BASE = "https://oddspedia.com/api/v1"
ODDSPEDIA_WEB_BASE = "https://oddspedia.com"


def parse_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def parse_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def parse_csv_env(name: str, default: List[str]) -> List[str]:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return list(default)
    return [item.strip() for item in raw.split(",") if item.strip()]


def parse_sports_env() -> List[str]:
    raw = (os.getenv("SPORTS") or "both").strip().lower()
    if raw in {"both", "all", "football,basketball", "basketball,football"}:
        return ["football", "basketball"]
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    out: List[str] = []
    for p in parts:
        if p in {"fb", "soccer", "football"} and "football" not in out:
            out.append("football")
        elif p in {"bb", "nba", "hoops", "basketball"} and "basketball" not in out:
            out.append("basketball")
    return out or ["football", "basketball"]


def parse_match_spec(spec: str, fallback_sport: str) -> Optional[Dict[str, Any]]:
    s = (spec or "").strip()
    if not s:
        return None
    sport = fallback_sport
    if s.startswith("http://") or s.startswith("https://"):
        parsed = urllib.parse.urlparse(s)
        path_parts = [p for p in parsed.path.split("/") if p]
        if "basketball" in path_parts:
            sport = "basketball"
        elif "football" in path_parts:
            sport = "football"
        tail = path_parts[-1] if path_parts else ""
        m = re.search(r"(\d+)$", tail)
        match_key = m.group(1) if m else tail
        return {
            "match_key": str(match_key),
            "sport": sport,
            "url": s,
        }
    if ":" in s:
        left, right = s.split(":", 1)
        m_key = left.strip()
        slug_or_url = right.strip()
        if "/basketball/" in slug_or_url or slug_or_url.startswith("basketball"):
            sport = "basketball"
        elif "/football/" in slug_or_url or slug_or_url.startswith("football"):
            sport = "football"
        full_url = (
            slug_or_url
            if slug_or_url.startswith("http")
            else f"{ODDSPEDIA_WEB_BASE}/{slug_or_url.lstrip('/')}"
        )
        return {
            "match_key": m_key,
            "sport": sport,
            "url": full_url,
        }
    return {
        "match_key": s,
        "sport": sport,
        "url": "",
    }


def parse_iso_to_epoch(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if num > 1e12:
            num /= 1000.0
        return num
    text = str(value).strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return dt.datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def format_iso_utc(epoch_sec: float) -> str:
    return (
        dt.datetime.fromtimestamp(epoch_sec, tz=dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def build_headers(geo: str, cookie: str, user_agent: str) -> Dict[str, str]:
    headers = {
        "User-Agent": user_agent,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": f"{ODDSPEDIA_WEB_BASE}/",
        "X-Geo": geo,
        "X-Country": geo,
    }
    if cookie:
        headers["Cookie"] = cookie
    return headers


def http_get_json(url: str, headers: Dict[str, str], timeout: int = 20) -> Optional[Any]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                return None
            return json.loads(raw)
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError):
        return None


def http_get_text(url: str, headers: Dict[str, str], timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError):
        return ""


def extract_match_keys_from_html(html: str, sport: str) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    pattern = re.compile(
        rf'href=["\'](https?://oddspedia\.com/{re.escape(sport)}/[^"\']*?-(\d+))["\']',
        re.IGNORECASE,
    )
    for match in pattern.finditer(html):
        url = match.group(1)
        m_key = match.group(2)
        if m_key not in seen:
            seen.add(m_key)
            found.append({"match_key": m_key, "sport": sport, "url": url})
    return found


def walk_for_matches(obj: Any, sport: str, min_ts: float, max_ts: float, out: List[Dict[str, Any]], seen: Set[str]) -> None:
    if isinstance(obj, dict):
        mk = obj.get("matchKey") or obj.get("match_key") or obj.get("id")
        home = obj.get("homeTeam") or obj.get("home_team") or obj.get("home") or obj.get("ht")
        away = obj.get("awayTeam") or obj.get("away_team") or obj.get("away") or obj.get("at")
        start_raw = (
            obj.get("startDate")
            or obj.get("start_date")
            or obj.get("kickoff")
            or obj.get("matchDate")
            or obj.get("date")
            or obj.get("timestamp")
        )
        ts = parse_iso_to_epoch(start_raw)
        if mk and isinstance(home, str) and isinstance(away, str) and home.strip() and away.strip():
            key_str = str(mk).strip()
            if key_str.isdigit() and key_str not in seen:
                in_window = True if ts is None else (min_ts <= ts <= max_ts)
                if in_window:
                    seen.add(key_str)
                    league_obj = obj.get("league") or obj.get("tournament") or {}
                    league_name = (
                        league_obj.get("name")
                        if isinstance(league_obj, dict)
                        else str(obj.get("leagueName") or obj.get("league") or "")
                    )
                    home_logo = (
                        obj.get("homeLogo")
                        or obj.get("home_logo")
                        or (home.get("logo") if isinstance(home, dict) else None)
                    )
                    away_logo = (
                        obj.get("awayLogo")
                        or obj.get("away_logo")
                        or (away.get("logo") if isinstance(away, dict) else None)
                    )
                    out.append(
                        {
                            "match_key": key_str,
                            "sport": sport,
                            "home": home.strip(),
                            "away": away.strip(),
                            "league": league_name.strip(),
                            "kickoff": format_iso_utc(ts) if ts is not None else "",
                            "home_logo": home_logo or "",
                            "away_logo": away_logo or "",
                            "url": str(obj.get("url") or obj.get("link") or ""),
                        }
                    )
        for v in obj.values():
            walk_for_matches(v, sport, min_ts, max_ts, out, seen)
    elif isinstance(obj, list):
        for item in obj:
            walk_for_matches(item, sport, min_ts, max_ts, out, seen)


def discover_matches_for_sport(
    sport: str,
    geo: str,
    days_ahead: int,
    max_matches: int,
    headers: Dict[str, str],
) -> List[Dict[str, Any]]:
    now = dt.datetime.now(tz=dt.timezone.utc)
    min_ts = (now - dt.timedelta(minutes=30)).timestamp()
    max_ts = (now + dt.timedelta(days=max(1, days_ahead))).timestamp()

    discovered: List[Dict[str, Any]] = []
    seen_keys: Set[str] = set()

    for offset in range(max(1, days_ahead + 1)):
        day_str = (now + dt.timedelta(days=offset)).strftime("%Y-%m-%d")
        api_candidates = [
            f"{ODDSPEDIA_API_BASE}/matches?sport={urllib.parse.quote(sport)}&geo={urllib.parse.quote(geo)}&date={day_str}",
            f"{ODDSPEDIA_API_BASE}/matches?sport={urllib.parse.quote(sport)}&date={day_str}",
            f"{ODDSPEDIA_API_BASE}/events?sport={urllib.parse.quote(sport)}&geo={urllib.parse.quote(geo)}&date={day_str}",
        ]
        for api_url in api_candidates:
            data = http_get_json(api_url, headers)
            if data is not None:
                walk_for_matches(data, sport, min_ts, max_ts, discovered, seen_keys)
            if len(discovered) >= max_matches:
                return discovered[:max_matches]

    web_paths = [
        f"{ODDSPEDIA_WEB_BASE}/{sport}/odds",
        f"{ODDSPEDIA_WEB_BASE}/{sport}",
    ]
    for page_url in web_paths:
        html = http_get_text(page_url, headers)
        if html:
            for item in extract_match_keys_from_html(html, sport):
                if item["match_key"] not in seen_keys:
                    seen_keys.add(item["match_key"])
                    discovered.append(item)
                    if len(discovered) >= max_matches:
                        return discovered[:max_matches]

    return discovered[:max_matches]


def to_float_or_none(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return f if f > 1.0 else None
    except (TypeError, ValueError):
        return None


def parse_match_odds_payload(
    payload: Any,
    seed: Dict[str, Any],
    geo: str,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if not isinstance(payload, dict):
        return rows

    data_root = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    match_info = data_root.get("match") if isinstance(data_root.get("match"), dict) else data_root

    home = (
        seed.get("home")
        or match_info.get("homeTeam")
        or match_info.get("home_team")
        or match_info.get("home")
        or ""
    )
    away = (
        seed.get("away")
        or match_info.get("awayTeam")
        or match_info.get("away_team")
        or match_info.get("away")
        or ""
    )
    league_obj = match_info.get("league") or match_info.get("tournament") or {}
    league = (
        seed.get("league")
        or (league_obj.get("name") if isinstance(league_obj, dict) else "")
        or str(match_info.get("leagueName") or "")
    )
    kickoff_raw = (
        seed.get("kickoff")
        or match_info.get("startDate")
        or match_info.get("start_date")
        or match_info.get("kickoff")
        or ""
    )
    ts = parse_iso_to_epoch(kickoff_raw)
    kickoff = format_iso_utc(ts) if ts is not None else str(kickoff_raw or "")

    home_logo = (
        seed.get("home_logo")
        or match_info.get("homeLogo")
        or match_info.get("home_logo")
        or ""
    )
    away_logo = (
        seed.get("away_logo")
        or match_info.get("awayLogo")
        or match_info.get("away_logo")
        or ""
    )

    bookmakers_map: Dict[str, Dict[str, Any]] = {}
    odds_list = data_root.get("odds") or data_root.get("bookmakers") or []
    if isinstance(odds_list, list):
        for entry in odds_list:
            if not isinstance(entry, dict):
                continue
            bk_name = (
                entry.get("bookmaker")
                or entry.get("bookmakerName")
                or entry.get("name")
                or entry.get("bk")
                or ""
            )
            bk_clean = str(bk_name).strip()
            if not bk_clean:
                continue
            rec = bookmakers_map.setdefault(
                bk_clean,
                {
                    "bookmaker": bk_clean,
                    "h": None,
                    "d": None,
                    "a": None,
                    "markets": {},
                },
            )
            if "h" in entry or "home" in entry or "1" in entry:
                val_h = to_float_or_none(entry.get("h") if entry.get("h") is not None else entry.get("home", entry.get("1")))
                if val_h is not None:
                    rec["h"] = val_h
            if "d" in entry or "draw" in entry or "x" in entry:
                val_d = to_float_or_none(entry.get("d") if entry.get("d") is not None else entry.get("draw", entry.get("x")))
                if val_d is not None:
                    rec["d"] = val_d
            if "a" in entry or "away" in entry or "2" in entry:
                val_a = to_float_or_none(entry.get("a") if entry.get("a") is not None else entry.get("away", entry.get("2")))
                if val_a is not None:
                    rec["a"] = val_a

            outcomes = entry.get("outcomes") or entry.get("markets")
            if isinstance(outcomes, dict):
                for m_key, m_val in outcomes.items():
                    if isinstance(m_val, dict):
                        rec["markets"][str(m_key)] = m_val
            elif isinstance(outcomes, list):
                for oc in outcomes:
                    if not isinstance(oc, dict):
                        continue
                    label = str(oc.get("label") or oc.get("name") or oc.get("outcome") or "").strip().lower()
                    price = to_float_or_none(oc.get("odds") if oc.get("odds") is not None else oc.get("price"))
                    if price is None:
                        continue
                    if label in {"1", "home", "h"}:
                        rec["h"] = price
                    elif label in {"x", "draw", "d"}:
                        rec["d"] = price
                    elif label in {"2", "away", "a"}:
                        rec["a"] = price

    for bk_name, rec in bookmakers_map.items():
        if rec["h"] is None and rec["a"] is None and not rec["markets"]:
            continue
        rows.append(
            {
                "match_key": str(seed["match_key"]),
                "sport": seed["sport"],
                "source": "oddspedia_ug",
                "geo": geo,
                "home": str(home).strip(),
                "away": str(away).strip(),
                "league": str(league).strip(),
                "kickoff": kickoff,
                "home_logo": home_logo or None,
                "away_logo": away_logo or None,
                "bookmaker": bk_name,
                "h": rec["h"],
                "d": rec["d"],
                "a": rec["a"],
                "markets": rec["markets"],
            }
        )

    return rows


def fetch_odds_for_match(
    seed: Dict[str, Any],
    geo: str,
    groups: List[str],
    headers: Dict[str, str],
) -> List[Dict[str, Any]]:
    mk = urllib.parse.quote(str(seed["match_key"]))
    grp_param = urllib.parse.quote(",".join(groups)) if groups else ""
    urls = [
        f"{ODDSPEDIA_API_BASE}/matches/{mk}/odds?geo={urllib.parse.quote(geo)}"
        + (f"&oddGroupIds={grp_param}" if grp_param else ""),
        f"{ODDSPEDIA_API_BASE}/matchOdds?matchKey={mk}&geo={urllib.parse.quote(geo)}"
        + (f"&oddGroupIds={grp_param}" if grp_param else ""),
        f"{ODDSPEDIA_API_BASE}/matches/{mk}?geo={urllib.parse.quote(geo)}",
    ]
    for url in urls:
        payload = http_get_json(url, headers)
        rows = parse_match_odds_payload(payload, seed, geo)
        if rows:
            return rows
    return []


def main() -> int:
    sports = parse_sports_env()
    geo = (os.getenv("GEO") or "UG").strip().upper() or "UG"
    days_ahead = max(1, parse_int_env("DAYS_AHEAD", 4))
    max_matches = max(1, parse_int_env("MAX_MATCHES", 40))
    auto_discover = parse_bool_env("AUTO_DISCOVER", True)
    dry_run = parse_bool_env("DRY_RUN", False)
    cookie = (os.getenv("ODDSPEDIA_COOKIE") or "").strip()
    user_agent = (
        os.getenv("USER_AGENT")
        or "Mozilla/5.0 (Linux; Android 14; TECNO CK7n) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Mobile Safari/537.36"
    ).strip()

    fb_groups = parse_csv_env("FB_GROUPS", ["1", "2", "3", "4"])
    bb_groups = parse_csv_env("BB_GROUPS", ["2", "3", "4"])

    explicit_fb = [
        parsed
        for item in parse_csv_env("FB_MATCHES", [])
        if (parsed := parse_match_spec(item, "football")) is not None
    ]
    explicit_bb = [
        parsed
        for item in parse_csv_env("BB_MATCHES", [])
        if (parsed := parse_match_spec(item, "basketball")) is not None
    ]

    headers = build_headers(geo, cookie, user_agent)
    seeds_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for item in explicit_fb + explicit_bb:
        if item["sport"] in sports:
            seeds_by_key[(item["sport"], item["match_key"])] = item

    if auto_discover:
        for sp in sports:
            discovered = discover_matches_for_sport(sp, geo, days_ahead, max_matches, headers)
            for item in discovered:
                key = (item["sport"], item["match_key"])
                if key not in seeds_by_key:
                    seeds_by_key[key] = item
                else:
                    for k, v in item.items():
                        if v and not seeds_by_key[key].get(k):
                            seeds_by_key[key][k] = v

    all_rows: List[Dict[str, Any]] = []
    for (sp, mk), seed in seeds_by_key.items():
        groups = bb_groups if sp == "basketball" else fb_groups
        rows = fetch_odds_for_match(seed, geo, groups, headers)
        all_rows.extend(rows)

    out_dir = (os.getenv("PROBE_OUT_DIR") or "out/probe_bb").strip()
    os.makedirs(out_dir, exist_ok=True)
    rows_path = os.path.join(out_dir, "oddspedia_ug_rows.json")
    summary_path = os.path.join(out_dir, "oddspedia_ug_probe.json")

    with open(rows_path, "w", encoding="utf-8") as f:
        json.dump(all_rows, f, indent=2)

    summary = {
        "sports": sports,
        "geo": geo,
        "days_ahead": days_ahead,
        "auto_discover": auto_discover,
        "dry_run": dry_run,
        "candidate_matches": len(seeds_by_key),
        "rows_written": len(all_rows),
        "basketball_rows": sum(1 for r in all_rows if r.get("sport") == "basketball"),
        "football_rows": sum(1 for r in all_rows if r.get("sport") == "football"),
    }
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)

    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
