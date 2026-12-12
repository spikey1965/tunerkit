# Changelog

## 0.4.0 (beta)
- Quick setup: creating the login now signs you in and opens a five-step setup: IPTV (Xtream login or M3U link and how many connections your plan has; an Xtream login adds the provider's guide too), TV guide, channel groups to switch on, media server (Plex, Jellyfin, Emby or another player, with the exact addresses to paste), and channel numbers. Every step can be skipped. Reopen it from Settings or the empty dashboard.
- Channel line-ups (Channels → Line-ups): Sky Q, Virgin, Freeview, Freesat, EE TV, TalkTalk and more in the UK, and the cable, satellite and antenna line-ups for a US ZIP code (also Canada, Ireland, Australia), fetched from Plex's TV guide service with your Plex address and token. Your channels are matched by name (regional names, HD/FHD tags, BBC1 or BBC One...), you check and edit the list, then renumber. Extra copies of a channel get .1, .2 after it; near matches and copies start unticked. The other channels can keep their numbers or be numbered after the line-up. One-step undo.
- Reorder (Channels → Reorder): drag switched-on channels into order, or use ▲ ▼ and to top / to bottom; quick sorts A to Z, Z to A, favourites first. Saving either swaps the channels' own numbers or numbers them from a start number.
- See-through buttons on light pages (Clear finished, Reset, Copy link) are readable again.

## 0.3.0 (beta)
- Films and series: from Xtream Codes logins (films, series and episodes) and from playlists that list film or episode files (.mp4, .mkv, /movie/ and /series/ addresses; "Show S01E02" names become series). They get their own Films and Series pages with posters, categories, search and sorting, instead of becoming channels. Names are cleaned of release tags, and a title the source lists several times is shown once. Settings switch to hide them.
- Browser player for films and episodes with seeking and the next episode; a VLC link for formats browsers can't play. A film counts as one of the source's connections and shows under "Playing now".
- Downloads: a film, an episode, a season or a whole series into the recordings folder, Plex-style names. One at a time, gives way to live TV and recordings, resumes after interruptions and restarts, checks free space. Downloads list on the Recordings page.
- Plex share: the titles you add to the library, offered as folders of ordinary video files for rclone to serve to Plex over NFS (compose file and mount script in `plex-share/`). Uses at most one of a source's connections; stalled reads are cut after 10 s. Optional Plex address and token so Tunerkit asks Plex to rescan after changes. Stop button on the Dashboard.
- Jellyfin and Emby library: set `TK_VOD_LIBRARY` and Tunerkit writes .strm files for the titles you add.
- Fixed: a background job asked for while the same job was running was dropped.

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
