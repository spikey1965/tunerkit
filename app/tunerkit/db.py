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

CREATE TABLE IF NOT EXISTS vod_titles(          -- films and series from sources (episodes are in vod_episodes)
  id INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,                             -- 'film' or 'series'
  ext_id TEXT NOT NULL,
  name TEXT NOT NULL,
  year INTEGER,
  category TEXT NOT NULL DEFAULT '',
  poster TEXT NOT NULL DEFAULT '',
  plot TEXT NOT NULL DEFAULT '',
  genre TEXT NOT NULL DEFAULT '',
  rating REAL,
  duration TEXT NOT NULL DEFAULT '',
  url TEXT NOT NULL DEFAULT '',                   -- films only; never sent to a browser
  container TEXT NOT NULL DEFAULT '',
  headers TEXT NOT NULL DEFAULT '',
  added INTEGER,
  seen INTEGER NOT NULL,
  details_at INTEGER,                             -- when episodes / extra details were last fetched
  in_library INTEGER NOT NULL DEFAULT 0,          -- written to the .strm library folder
  UNIQUE(source_id, kind, ext_id)
);
CREATE INDEX IF NOT EXISTS vod_titles_kind ON vod_titles(kind, name COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS vod_episodes(
  id INTEGER PRIMARY KEY,
  title_id INTEGER NOT NULL REFERENCES vod_titles(id) ON DELETE CASCADE,
  ext_id TEXT NOT NULL,
  season INTEGER NOT NULL DEFAULT 0,
  episode INTEGER NOT NULL DEFAULT 0,
  name TEXT NOT NULL DEFAULT '',
  plot TEXT NOT NULL DEFAULT '',
  duration TEXT NOT NULL DEFAULT '',
  url TEXT NOT NULL,
  container TEXT NOT NULL DEFAULT '',
  headers TEXT NOT NULL DEFAULT '',
  seen INTEGER NOT NULL,
  UNIQUE(title_id, ext_id)
);
CREATE INDEX IF NOT EXISTS vod_episodes_title ON vod_episodes(title_id, season, episode);
CREATE TABLE IF NOT EXISTS lineups(              -- channel line-ups (Sky Q, Virgin, Freeview...) fetched from Plex
  id INTEGER PRIMARY KEY,
  uri TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL,
  country TEXT NOT NULL DEFAULT '',
  fetched INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS lineup_channels(
  lineup_id INTEGER NOT NULL REFERENCES lineups(id) ON DELETE CASCADE,
  vcn TEXT NOT NULL,
  title TEXT NOT NULL,
  call_sign TEXT NOT NULL DEFAULT '',
  hd INTEGER NOT NULL DEFAULT 0,
  radio INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS lineup_channels_l ON lineup_channels(lineup_id);
CREATE TABLE IF NOT EXISTS vod_downloads(       -- films ('f') and episodes ('e') saved into the recordings folder
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,
  item_id INTEGER NOT NULL,
  title_id INTEGER,
  path TEXT NOT NULL,                             -- relative to the recordings folder
  status TEXT NOT NULL,                           -- queued, downloading, paused, done, failed, cancelled
  bytes INTEGER NOT NULL DEFAULT 0,
  total INTEGER,
  error TEXT,
  created INTEGER NOT NULL,
  updated INTEGER NOT NULL,
  UNIQUE(kind, item_id)
);
CREATE TABLE IF NOT EXISTS users(username TEXT PRIMARY KEY, salt TEXT NOT NULL, hash TEXT NOT NULL, iterations INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, username TEXT NOT NULL, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS login_fail(ip TEXT PRIMARY KEY, count INTEGER NOT NULL, until INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS watch_log(          -- one row per finished channel stream, for the Stats page (kept 90 days)
  id INTEGER PRIMARY KEY,
  channel_id INTEGER,
  channel_name TEXT NOT NULL DEFAULT '',
  source_name TEXT NOT NULL DEFAULT '',
  viewers TEXT NOT NULL DEFAULT '',       -- who watched (server names, browser, recording), comma separated
  start INTEGER NOT NULL,
  stop INTEGER NOT NULL,
  bytes INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS watch_log_start ON watch_log(start);
CREATE TABLE IF NOT EXISTS out_gen(id INTEGER PRIMARY KEY CHECK(id=1), n INTEGER NOT NULL);  -- bumped by triggers below
INSERT OR IGNORE INTO out_gen(id, n) VALUES(1, 0);
"""

# Anything that can change what a media server reads (channels, numbers, names, logos, groups, guide matches, profiles,
# refreshed guides/sources, address settings) bumps out_gen, so cached guide files know they are out of date.
OUT_TABLES = ("channels", "channel_streams", "profiles", "profile_groups", "profile_hidden", "epg_sources", "sources")
OUT_TRIGGERS = "".join(
    f"CREATE TRIGGER IF NOT EXISTS og_{t}_{op[0].lower()} AFTER {op} ON {t} BEGIN UPDATE out_gen SET n=n+1 WHERE id=1; END;\n"
    for t in OUT_TABLES for op in ("INSERT", "UPDATE", "DELETE")) + "".join(
    f"CREATE TRIGGER IF NOT EXISTS og_settings_{op[0].lower()} AFTER {op} ON settings WHEN {row}.key LIKE 'cfg.%' "
    f"BEGIN UPDATE out_gen SET n=n+1 WHERE id=1; END;\n" for op, row in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")))


def out_gen(c):
    return c.execute("SELECT n FROM out_gen WHERE id=1").fetchone()[0]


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
        c.executescript(OUT_TRIGGERS)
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
        if "old_tokens" not in cols:                     # Jellyfin/Emby set-up (0.4.13)
            c.execute("ALTER TABLE profiles ADD COLUMN old_tokens TEXT NOT NULL DEFAULT ''")   # replaced addresses
            c.execute("ALTER TABLE profiles ADD COLUMN media_server TEXT NOT NULL DEFAULT ''") # its address, no key
            c.commit()
        if "audio_lang" not in cols:                     # preferred audio language (0.4.12)
            c.execute("ALTER TABLE profiles ADD COLUMN audio_lang TEXT NOT NULL DEFAULT ''")
            c.commit()
        if "transcode" not in cols:                      # '' or a transcode.PRESETS name (0.5.0)
            c.execute("ALTER TABLE profiles ADD COLUMN transcode TEXT NOT NULL DEFAULT ''")
            c.commit()
        stcols = {r[1] for r in c.execute("PRAGMA table_info(streams)")}
        if "audio_langs" not in stcols:
            c.execute("ALTER TABLE streams ADD COLUMN audio_langs TEXT NOT NULL DEFAULT ''")   # learnt from ffmpeg
            c.commit()
        if "catchup" not in stcols:                      # provider catch-up (0.5.1): see catchup.py
            c.execute("ALTER TABLE streams ADD COLUMN catchup TEXT NOT NULL DEFAULT ''")       # '' | xc | default | ...
            c.execute("ALTER TABLE streams ADD COLUMN catchup_src TEXT NOT NULL DEFAULT ''")   # playlist template
            c.execute("ALTER TABLE streams ADD COLUMN catchup_days INTEGER NOT NULL DEFAULT 0")
            c.commit()
        c.execute("CREATE INDEX IF NOT EXISTS streams_catchup ON streams(id) WHERE catchup!=''")
        scols = {r[1] for r in c.execute("PRAGMA table_info(sources)")}
        if "keep_groups" not in scols:                   # import filter (0.4.16)
            c.execute("ALTER TABLE sources ADD COLUMN keep_groups TEXT NOT NULL DEFAULT ''")
            c.execute("ALTER TABLE sources ADD COLUMN skip_groups TEXT NOT NULL DEFAULT ''")
            c.commit()
        ucols = {r[1] for r in c.execute("PRAGMA table_info(users)")}
        if "role" not in ucols:                          # more than one account (0.5.0)
            c.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'admin'")       # admin | viewer
            c.execute("ALTER TABLE users ADD COLUMN profile_id INTEGER")                       # their line-up (a server)
            c.execute("ALTER TABLE users ADD COLUMN vod INTEGER NOT NULL DEFAULT 1")           # films and series allowed
            c.execute("ALTER TABLE users ADD COLUMN app_hash TEXT NOT NULL DEFAULT ''")        # Xtream app password, sha256
            c.execute("ALTER TABLE users ADD COLUMN created INTEGER NOT NULL DEFAULT 0")
            c.commit()
        for table in ("recordings", "record_rules"):     # who booked it (0.5.0); NULL = from before accounts
            if "owner" not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
                c.execute(f"ALTER TABLE {table} ADD COLUMN owner TEXT")
                c.commit()
        if "catchup" not in {r[1] for r in c.execute("PRAGMA table_info(recordings)")}:   # saved from catch-up (0.5.3)
            c.execute("ALTER TABLE recordings ADD COLUMN catchup INTEGER NOT NULL DEFAULT 0")
            c.commit()
        for table in ("vod_titles", "vod_episodes"):     # file sizes, for the Plex share (0.4.4)
            if "size" not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
                c.execute(f"ALTER TABLE {table} ADD COLUMN size INTEGER")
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
