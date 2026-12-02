CREATE TABLE IF NOT EXISTS matches (
  id         TEXT PRIMARY KEY,
  home       TEXT NOT NULL,
  away       TEXT NOT NULL,
  league     TEXT,
  kickoff    TEXT NOT NULL,
  home_logo  TEXT,
  away_logo  TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS odds (
  match_id   TEXT NOT NULL,
  bookmaker  TEXT NOT NULL,
  h          REAL,
  d          REAL,
  a          REAL,
  region     TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (match_id, bookmaker)
);

CREATE TABLE IF NOT EXISTS teams (
  code       TEXT PRIMARY KEY,
  name       TEXT NOT NULL,
  logo_url   TEXT,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_matches_kickoff ON matches (kickoff);













CREATE TABLE IF NOT EXISTS market_odds ( match_id TEXT NOT NULL, bookmaker TEXT NOT NULL, market TEXT NOT NULL, line REAL NOT NULL DEFAULT 0, p1 REAL, p2 REAL, p3 REAL, region TEXT, updated_at TEXT NOT NULL, PRIMARY KEY (match_id, bookmaker, market, line) ); CREATE INDEX IF NOT EXISTS idx_market_odds_match ON market_odds (match_id);
