"""SQLite storage. One short-lived connection per unit of work; WAL lets readers run during refreshes."""
import sqlite3
from contextlib import contextmanager

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS sources(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  kind TEXT NOT NULL,                     -- m3u | xtream | manual
  url TEXT NOT NULL DEFAULT '',           -- playlist URL / file path, or Xtream server
  username TEXT NOT NULL DEFAULT '',
  password TEXT NOT NULL DEFAULT '',
  max_streams INTEGER NOT NULL DEFAULT 0, -- 0 = no limit
  refresh_hours INTEGER NOT NULL DEFAULT 24,
  enabled INTEGER NOT NULL DEFAULT 1,
  last_refresh INTEGER,
  last_error TEXT,
  stream_count INTEGER NOT NULL DEFAULT 0,
  info TEXT
);

CREATE TABLE IF NOT EXISTS streams(
  id INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  ext_id TEXT NOT NULL,
  name TEXT NOT NULL,
  group_title TEXT NOT NULL DEFAULT '',
  tvg_id TEXT NOT NULL DEFAULT '',
  logo TEXT NOT NULL DEFAULT '',
  url TEXT NOT NULL,
  headers TEXT NOT NULL DEFAULT '',       -- JSON: user_agent / referrer from #EXTVLCOPT
  seen INTEGER NOT NULL DEFAULT 0,
  fails INTEGER NOT NULL DEFAULT 0,
  last_fail INTEGER,
  last_ok INTEGER,
  UNIQUE(source_id, ext_id)
);
CREATE INDEX IF NOT EXISTS streams_name ON streams(name);

CREATE TABLE IF NOT EXISTS epg_sources(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  url TEXT NOT NULL,
  refresh_hours INTEGER NOT NULL DEFAULT 24,
  enabled INTEGER NOT NULL DEFAULT 1,
  last_refresh INTEGER,
  last_error TEXT,
  channel_count INTEGER NOT NULL DEFAULT 0,
  programme_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS channels(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  match_key TEXT NOT NULL DEFAULT '',
  group_title TEXT NOT NULL DEFAULT '',
  logo TEXT NOT NULL DEFAULT '',
  tvg_id TEXT NOT NULL DEFAULT '',
  number REAL,
  enabled INTEGER NOT NULL DEFAULT 0,
  remux INTEGER NOT NULL DEFAULT 0,
  epg_source_id INTEGER REFERENCES epg_sources(id) ON DELETE SET NULL,
  epg_xml_id TEXT,
  epg_manual INTEGER NOT NULL DEFAULT 0,
  name_manual INTEGER NOT NULL DEFAULT 0,  -- name chosen by hand or on Tidy names: no more suggestions
  created INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS channels_key ON channels(match_key);
CREATE INDEX IF NOT EXISTS channels_tvg ON channels(tvg_id);
CREATE INDEX IF NOT EXISTS channels_group ON channels(group_title);
CREATE INDEX IF NOT EXISTS channels_enabled ON channels(enabled);

CREATE TABLE IF NOT EXISTS channel_streams(
  channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
  stream_id INTEGER NOT NULL REFERENCES streams(id) ON DELETE CASCADE,
  priority INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(channel_id, stream_id)
);
CREATE INDEX IF NOT EXISTS cs_stream ON channel_streams(stream_id);

CREATE TABLE IF NOT EXISTS epg_channels(
  source_id INTEGER NOT NULL REFERENCES epg_sources(id) ON DELETE CASCADE,
  xml_id TEXT NOT NULL,
  display_name TEXT NOT NULL DEFAULT '',
  icon TEXT NOT NULL DEFAULT '',
  match_key TEXT NOT NULL DEFAULT '',     -- one key per display-name, newline separated
  PRIMARY KEY(source_id, xml_id)
);
CREATE INDEX IF NOT EXISTS epgch_key ON epg_channels(match_key);

CREATE TABLE IF NOT EXISTS programmes(
  source_id INTEGER NOT NULL REFERENCES epg_sources(id) ON DELETE CASCADE,
  xml_id TEXT NOT NULL,
  start INTEGER NOT NULL,
  stop INTEGER NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  sub_title TEXT NOT NULL DEFAULT '',
  descr TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT '',
  episode TEXT NOT NULL DEFAULT '',
  icon TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS prog_ch ON programmes(source_id, xml_id, start);
CREATE INDEX IF NOT EXISTS prog_title ON programmes(title);

CREATE TABLE IF NOT EXISTS favourites(
  username TEXT NOT NULL,
  channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
  PRIMARY KEY(username, channel_id)
);

CREATE TABLE IF NOT EXISTS recordings(
  id INTEGER PRIMARY KEY,
  channel_id INTEGER REFERENCES channels(id) ON DELETE SET NULL,
  channel_name TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL,
  sub_title TEXT NOT NULL DEFAULT '',
  episode TEXT NOT NULL DEFAULT '',
  descr TEXT NOT NULL DEFAULT '',
  start INTEGER NOT NULL,
  stop INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'scheduled',   -- scheduled | recording | done | failed | cancelled
  path TEXT NOT NULL DEFAULT '',
  bytes INTEGER NOT NULL DEFAULT 0,
  error TEXT NOT NULL DEFAULT '',
  rule_id INTEGER,
  created INTEGER NOT NULL DEFAULT 0,
  UNIQUE(channel_id, start)
);
CREATE INDEX IF NOT EXISTS rec_status ON recordings(status, start);

CREATE TABLE IF NOT EXISTS record_rules(       -- "record every episode": new listings are picked up on each guide refresh
  id INTEGER PRIMARY KEY,
  channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
  title TEXT NOT NULL,
  created INTEGER NOT NULL DEFAULT 0,
  UNIQUE(channel_id, title)
);

-- staging copies (no foreign keys) so a guide refresh swaps in all at once
CREATE TABLE IF NOT EXISTS programmes_stage(
  source_id INTEGER NOT NULL, xml_id TEXT NOT NULL, start INTEGER NOT NULL, stop INTEGER NOT NULL,
  title TEXT NOT NULL DEFAULT '', sub_title TEXT NOT NULL DEFAULT '', descr TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT '', episode TEXT NOT NULL DEFAULT '', icon TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS progstage_src ON programmes_stage(source_id);

CREATE TABLE IF NOT EXISTS profiles(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'generic',   -- generic | jellyfin | emby | plex (only changes the help text)
  token TEXT NOT NULL UNIQUE,
  device_id TEXT NOT NULL,
  numbering TEXT NOT NULL DEFAULT 'channel', -- channel | sequential
  start_number INTEGER NOT NULL DEFAULT 1,
  tuner_count INTEGER NOT NULL DEFAULT 2,
  dummy_epg INTEGER NOT NULL DEFAULT 1,
  all_groups INTEGER NOT NULL DEFAULT 1,
  audio_aac INTEGER NOT NULL DEFAULT 0,    -- convert audio to AAC stereo (Plex web drops live TV it must re-encode)
  in_guide INTEGER NOT NULL DEFAULT 1      -- give this output's channels a tab in the TV Guide
);
CREATE TABLE IF NOT EXISTS profile_groups(
  profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
  group_title TEXT NOT NULL,
  PRIMARY KEY(profile_id, group_title)
);
CREATE TABLE IF NOT EXISTS profile_hidden(
  profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
  channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
  PRIMARY KEY(profile_id, channel_id)
);

CREATE TABLE IF NOT EXISTS users(username TEXT PRIMARY KEY, salt TEXT NOT NULL, hash TEXT NOT NULL, iterations INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, username TEXT NOT NULL, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS login_fail(ip TEXT PRIMARY KEY, count INTEGER NOT NULL, until INTEGER NOT NULL);
"""


def _connect():
    c = sqlite3.connect(config.DB_PATH, timeout=60)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA busy_timeout=60000")
    return c


@contextmanager
def conn():
    c = _connect()
    try:
        yield c
        c.commit()
    except BaseException:
        c.rollback()
        raise
    finally:
        c.close()


def init():
    config.DATA.mkdir(parents=True, exist_ok=True)
    c = _connect()
    try:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        # columns added after 0.1.0
        cols = {r[1] for r in c.execute("PRAGMA table_info(profiles)")}
        if "audio_aac" not in cols:
            c.execute("ALTER TABLE profiles ADD COLUMN audio_aac INTEGER NOT NULL DEFAULT 0")
            c.execute("UPDATE profiles SET audio_aac=1 WHERE kind='plex'")
            c.commit()
        if "in_guide" not in cols:
            c.execute("ALTER TABLE profiles ADD COLUMN in_guide INTEGER NOT NULL DEFAULT 1")
            c.commit()
        if "name_manual" not in {r[1] for r in c.execute("PRAGMA table_info(channels)")}:
            c.execute("ALTER TABLE channels ADD COLUMN name_manual INTEGER NOT NULL DEFAULT 0")
            c.commit()
    finally:
        c.close()
    try:
        config.DB_PATH.chmod(0o600)
    except OSError:
        pass


def get_setting(key, default=None):
    with conn() as c:
        r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def set_setting(key, value):
    with conn() as c:
        c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, str(value)))


def load_config():
    """Apply values saved on the Settings page over the environment's."""
    with conn() as c:
        saved = {r["key"][4:]: r["value"] for r in c.execute("SELECT key, value FROM settings WHERE key LIKE 'cfg.%'")}
    config.apply(saved)


def backup(keep=7, force=False):
    """Consistent copy of the database to DATA/backups/tunerkit-YYYYMMDD.db (safe to copy while running); keeps the newest `keep`."""
    import time as _t
    d = config.DATA / "backups"
    d.mkdir(parents=True, exist_ok=True)
    target = d / f"tunerkit-{_t.strftime('%Y%m%d')}.db"
    if target.exists() and not force:
        return None
    tmp = target.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    c = _connect()
    try:
        c.execute("VACUUM INTO ?", (str(tmp),))
    finally:
        c.close()
    tmp.replace(target)
    for old in sorted(d.glob("tunerkit-*.db"))[:-keep]:
        old.unlink()
    return target
