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
