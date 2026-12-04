#!/usr/bin/env python3
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

CF_API_TOKEN = (os.environ.get("CF_API_TOKEN") or "").strip()
CF_ACCOUNT_ID = (os.environ.get("CF_ACCOUNT_ID") or "").strip()
D1_DATABASE_ID = (os.environ.get("D1_DATABASE_ID") or "").strip()
PROBE_JSON = (os.environ.get("PROBE_JSON") or "out/probe_bb/oddspedia_ug_rows.json").strip()
SUREBET_JSON = (os.environ.get("SUREBET_JSON") or "").strip()
DRY_RUN = (os.environ.get("DRY_RUN") or "1").strip().lower() in ("1", "true", "yes")
BATCH_SIZE = int(os.environ.get("BATCH_SIZE") or "40")


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slug_team(name):
    s = re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")
    return s[:32] if s else "team"


def norm_sport(val):
    s = (val or "").strip().lower()
    if s in ("basketball", "bb", "nba"):
        return "basketball"
    return "football"


def norm_source(val, fallback="oddspedia_ug"):
    s = (val or "").strip().lower()
    if s in ("oddspedia_ug", "oddspedia"):
        return "oddspedia_ug"
    if s in ("surebetafrica", "surebet", "surebet247"):
        return "surebetafrica"
    return fallback


def load_rows(path):
    if not path or not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("rows"), list):
        return data["rows"]
    return []


def map_market_code(row):
    m_name = str(row.get("market_name") or "").strip().lower()
    gid = int(row.get("odd_group_id") or 0)
    if "btts" in m_name or "both teams to score" in m_name or "gg" in m_name:
        return "btts"
    if "double chance" in m_name or m_name == "dc":
        return "dc"
    if "over/under" in m_name or "over / under" in m_name or "total" in m_name or gid == 2:
        return "ou"
    if "spread" in m_name or "handicap" in m_name or gid == 3:
        return "spread"
    if "moneyline" in m_name or "1x2" in m_name or "winner" in m_name or gid == 1:
        return "ml"
    return re.sub(r"[^a-z0-9_]+", "_", m_name).strip("_") or f"g_{gid}"


def build_statements(rows):
    ts = now_iso()
    matches_map = {}
    odds_map = {}
    market_map = {}

    for r in rows:
        if not isinstance(r, dict):
            continue
        sport = norm_sport(r.get("sport"))
        source = norm_source(r.get("source"), "oddspedia_ug")
        match_key = str(r.get("match_key") or "").strip()
        bookmaker = str(r.get("bookmaker") or "").strip()
        if not match_key or not bookmaker:
            continue

        match_id = str(r.get("match_id") or f"od_{sport}_{match_key}").strip()
        home = str(r.get("home") or f"Home {match_key}").strip()
        away = str(r.get("away") or f"Away {match_key}").strip()
        league = str(r.get("league") or f"Oddspedia {sport.title()}").strip()
        kickoff = str(r.get("kickoff") or ts).strip()
        geo = str(r.get("geo") or r.get("region") or "UG").strip().upper()
        updated_at = str(r.get("fetched_at") or r.get("updated_at") or ts).strip()

        matches_map[match_id] = (
            match_id,
            sport,
            home,
            away,
            league,
            kickoff,
            r.get("home_logo"),
            r.get("away_logo"),
            updated_at,
        )

        o1 = r.get("o1")
        o2 = r.get("o2")
        o3 = r.get("o3")
        odd_group_id = int(r.get("odd_group_id") or 0)
        market_code = map_market_code(r)
        market_name = str(r.get("market_name") or market_code).strip()
        period = str(r.get("period_name") or r.get("period") or "").strip()
        line_val = r.get("handicap") if r.get("handicap") is not None else r.get("line")
        try:
            line_num = float(line_val) if line_val is not None else 0.0
        except (TypeError, ValueError):
            line_num = 0.0

        if market_code in ("ml", "1x2") or (odd_group_id == 1 and sport == "football"):
            o_key = (match_id, bookmaker)
            incoming = (
                match_id,
                bookmaker,
                sport,
                source,
                o1,
                o3 if sport == "football" else None,
                o2 if sport == "football" else o2,
                geo,
                updated_at,
            )
            prev = odds_map.get(o_key)
            if prev is None or (prev[3] != "oddspedia_ug") or (source == "oddspedia_ug"):
                odds_map[o_key] = incoming

        m_key = (match_id, bookmaker, market_code, line_num)
        m_incoming = (
            match_id,
            bookmaker,
            market_code,
            line_num,
            sport,
            source,
            period,
            odd_group_id,
            market_name,
            o1,
            o2,
            o3,
            geo,
            updated_at,
        )
        m_prev = market_map.get(m_key)
        if m_prev is None or (m_prev[5] != "oddspedia_ug") or (source == "oddspedia_ug"):
            market_map[m_key] = m_incoming

    statements = []

    match_sql = (
        "INSERT INTO matches (id, sport, home, away, league, kickoff, home_logo, away_logo, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET "
        "sport = excluded.sport, "
        "home = excluded.home, "
        "away = excluded.away, "
        "league = COALESCE(excluded.league, matches.league), "
        "kickoff = excluded.kickoff, "
        "home_logo = COALESCE(excluded.home_logo, matches.home_logo), "
        "away_logo = COALESCE(excluded.away_logo, matches.away_logo), "
        "updated_at = excluded.updated_at"
    )
    for params in matches_map.values():
        statements.append({"sql": match_sql, "params": list(params)})

    odds_sql = (
        "INSERT INTO odds (match_id, bookmaker, sport, source, h, d, a, region, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(match_id, bookmaker) DO UPDATE SET "
        "sport = CASE WHEN odds.source = 'oddspedia_ug' AND excluded.source != 'oddspedia_ug' THEN odds.sport ELSE excluded.sport END, "
        "source = CASE WHEN odds.source = 'oddspedia_ug' AND excluded.source != 'oddspedia_ug' THEN odds.source ELSE excluded.source END, "
        "h = CASE WHEN odds.source = 'oddspedia_ug' AND excluded.source != 'oddspedia_ug' THEN odds.h ELSE COALESCE(excluded.h, odds.h) END, "
        "d = CASE WHEN odds.source = 'oddspedia_ug' AND excluded.source != 'oddspedia_ug' THEN odds.d ELSE COALESCE(excluded.d, odds.d) END, "
        "a = CASE WHEN odds.source = 'oddspedia_ug' AND excluded.source != 'oddspedia_ug' THEN odds.a ELSE COALESCE(excluded.a, odds.a) END, "
        "region = CASE WHEN odds.source = 'oddspedia_ug' AND excluded.source != 'oddspedia_ug' THEN odds.region ELSE COALESCE(excluded.region, odds.region) END, "
        "updated_at = CASE WHEN odds.source = 'oddspedia_ug' AND excluded.source != 'oddspedia_ug' THEN odds.updated_at ELSE excluded.updated_at END"
    )
    for params in odds_map.values():
        statements.append({"sql": odds_sql, "params": list(params)})

    market_sql = (
        "INSERT INTO market_odds "
        "(match_id, bookmaker, market, line, sport, source, period, odd_group_id, market_name, p1, p2, p3, region, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(match_id, bookmaker, market, line) DO UPDATE SET "
        "sport = CASE WHEN market_odds.source = 'oddspedia_ug' AND excluded.source != 'oddspedia_ug' THEN market_odds.sport ELSE excluded.sport END, "
        "source = CASE WHEN market_odds.source = 'oddspedia_ug' AND excluded.source != 'oddspedia_ug' THEN market_odds.source ELSE excluded.source END, "
        "period = CASE WHEN market_odds.source = 'oddspedia_ug' AND excluded.source != 'oddspedia_ug' THEN market_odds.period ELSE excluded.period END, "
        "odd_group_id = CASE WHEN market_odds.source = 'oddspedia_ug' AND excluded.source != 'oddspedia_ug' THEN market_odds.odd_group_id ELSE excluded.odd_group_id END, "
        "market_name = CASE WHEN market_odds.source = 'oddspedia_ug' AND excluded.source != 'oddspedia_ug' THEN market_odds.market_name ELSE COALESCE(excluded.market_name, market_odds.market_name) END, "
        "p1 = CASE WHEN market_odds.source = 'oddspedia_ug' AND excluded.source != 'oddspedia_ug' THEN market_odds.p1 ELSE COALESCE(excluded.p1, market_odds.p1) END, "
        "p2 = CASE WHEN market_odds.source = 'oddspedia_ug' AND excluded.source != 'oddspedia_ug' THEN market_odds.p2 ELSE COALESCE(excluded.p2, market_odds.p2) END, "
        "p3 = CASE WHEN market_odds.source = 'oddspedia_ug' AND excluded.source != 'oddspedia_ug' THEN market_odds.p3 ELSE COALESCE(excluded.p3, market_odds.p3) END, "
        "region = CASE WHEN market_odds.source = 'oddspedia_ug' AND excluded.source != 'oddspedia_ug' THEN market_odds.region ELSE COALESCE(excluded.region, market_odds.region) END, "
        "updated_at = CASE WHEN market_odds.source = 'oddspedia_ug' AND excluded.source != 'oddspedia_ug' THEN market_odds.updated_at ELSE excluded.updated_at END"
    )
    for params in market_map.values():
        statements.append({"sql": market_sql, "params": list(params)})

    return statements, len(matches_map), len(odds_map), len(market_map)


def exec_d1_statement(sql, params):
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/d1/database/{D1_DATABASE_ID}/query"
    payload = json.dumps({"sql": sql, "params": params}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {CF_API_TOKEN}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if not body.get("success"):
        raise RuntimeError(f"D1 API error: {body.get('errors')}")
    return body


def main():
    rows = load_rows(PROBE_JSON)
    for r in rows:
        r.setdefault("source", "oddspedia_ug")

    fallback_rows = load_rows(SUREBET_JSON)
    for r in fallback_rows:
        r["sport"] = "football"
        r["source"] = "surebetafrica"

    combined = fallback_rows + rows
    statements, m_cnt, o_cnt, mk_cnt = build_statements(combined)

    print(
        f"prepared statements={len(statements)} matches={m_cnt} odds={o_cnt} market_odds={mk_cnt} dry_run={DRY_RUN}",
        flush=True,
    )

    if DRY_RUN or not statements:
        return 0

    if not (CF_API_TOKEN and CF_ACCOUNT_ID and D1_DATABASE_ID):
        print("missing CF_API_TOKEN, CF_ACCOUNT_ID, or D1_DATABASE_ID", file=sys.stderr, flush=True)
        return 1

    for idx, stmt in enumerate(statements, start=1):
        exec_d1_statement(stmt["sql"], stmt["params"])
        if idx % BATCH_SIZE == 0 or idx == len(statements):
            print(f"wrote {idx}/{len(statements)} statements", flush=True)

    return 0


if __name__ == "__main__":
    sys.exit(main())
