# Changelog

## 0.1.0 (beta)
First public release.
- Sources: M3U/M3U8 playlists (URL or file, including an HDHomeRun's `lineup.m3u`), Xtream Codes logins, single streams added by hand; refreshed on a timer.
- Guide data: XMLTV (plain or `.gz`), matched by ID, then name, or by hand.
- Outputs per server: HDHomeRun-style tuner (Plex), M3U + XMLTV (Jellyfin, Emby, players), each with its own channels and private addresses.
- TV guide with sections, favourites and search; watch in the browser; recordings (one-off and series).
- Shared stream proxy with fallback between a channel's streams; dashboard; built-in login.
