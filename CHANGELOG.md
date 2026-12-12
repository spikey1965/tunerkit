# Changelog

## 0.2.0 (beta)
- Logos page: every switched-on channel's logo, filtered to the ones missing a logo, by group or name; one-click "Use guide icon".
- Each channel page has a Logo box: upload an image (PNG, JPG, GIF or WebP, up to 2 MB; kept in `/config/logos` and sent to Plex, Jellyfin and players as a full address), paste a link, use the guide's icon, or remove it.
- Tidy names page: suggested names (tags removed, capitals fixed, or the guide's name), applied only when you pick them. Names you pick, or type on a channel page, aren't suggested again.
- Settings page: Tunerkit's address, trusted proxies, stream wait and linger, user agent, guide days and time zone, recording start early / run over, stream merging. Applied straight away, no restart; environment values are the starting values and each changed setting has Reset.
- Change your password, back up now and download backups from the Settings page.

## 0.1.0 (beta)
First public release.
- Sources: M3U/M3U8 playlists (URL or file, including an HDHomeRun's `lineup.m3u`), Xtream Codes logins, single streams added by hand; refreshed on a timer.
- Guide data: XMLTV (plain or `.gz`), matched by ID, then name, or by hand.
- Outputs per server: HDHomeRun-style tuner (Plex), M3U + XMLTV (Jellyfin, Emby, players), each with its own channels and private addresses.
- TV guide with sections, favourites and search; watch in the browser; recordings (one-off and series).
- Shared stream proxy with fallback between a channel's streams; dashboard; built-in login.
