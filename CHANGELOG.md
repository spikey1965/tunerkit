# Changelog

## 0.5.6 (beta)
- Freeview's ordinary (SD) channels, and other MPEG-2 channels, now show a picture in Tunerkit's own player. Browsers can't show MPEG-2, so these channels had sound only. Tunerkit converts them while you watch. Each one counts towards "Transcodes at once" in Settings; H.264 channels are passed through as before.
- Channel line-ups take a full UK postcode. Only the first half ("SW1A") found anything before; now "SW1A 1AA" works too.
- An HDHomeRun added by its .local name plays. The box gives its streams a second .local name that Docker often can't look up, so Tunerkit uses the address you typed.

## 0.5.5 (beta)
- HDHomeRun channels find their TV guide. The box writes the number in front of each name ("1 BBC ONE"), so names didn't match a guide. Tunerkit now takes the number off the name and keeps it as the channel number. Channels you already have are corrected at the next refresh of the source; names you chose yourself stay as they are.
- New HDHomeRun sources: a channel's SD and HD versions with the same name become one channel, with the second as its backup, as with any other playlist. Channels you already have aren't merged.
- Names that differ only by spaces match the guide: 5USA and 5 USA, More 4 and More4, That's TV and Thats TV. Freeview's "5" finds Channel 5.

## 0.5.4 (beta)
- Saving a past show, or booking a show that's already on, starts straight away instead of at the recorder's next check (up to 10 seconds later).

## 0.5.3 (beta)
- Save a past show. A finished show with catch-up gets ⬇ Save to Recordings on its page and in the catch-up player. Tunerkit fetches it from the provider's archive into the recordings folder, named like any other recording, so Plex, Jellyfin and Emby pick it up. It is marked ↺ catch-up on the Recordings page. It uses one of the source's connections while it copies (and waits for one if they're all busy), which is often quicker than the show's length when the provider sends faster than real time. Viewer accounts can save too, into their own recordings. If Tunerkit restarts part way, the save starts again.
- If the provider stops sending part way through a save, Tunerkit gives up after a few minutes instead of waiting for ever: the file is kept and marked as possibly short, with a note on how to try again.

## 0.5.2 (beta)
- Films and series over the Xtream login. TiviMate, IPTV Smarters and similar apps now get Tunerkit's films and series too (get_vod_categories, get_vod_streams, get_vod_info, get_series_categories, get_series, get_series_info, and /movie/ and /series/ addresses), for admins and for viewers allowed Films and Series. Each title is listed once, from switched-on sources, and plays through the same proxy as the browser: it uses one of the source's connections and supports seeking. The Account page says when an account's app gets them.
- Films and episodes give their connection back on every exit, also when a player asks for a file and leaves before it starts (the same fix as catch-up in 0.5.1).

## 0.5.1 (beta)
- Catch-up. When your IPTV provider keeps an archive of a channel, past shows can be played again in the browser: they get a ↺ in the TV Guide, a show's page gets Watch again (or Watch from the start while it's still on), and Watch has Missed the start?. Skip back and forward 10 minutes at a time. Tunerkit records nothing itself: it asks the provider for the show, so it uses one of the source's connections while it plays. Read from Xtream logins (tv_archive) and from playlists with catchup tags (default, append, shift, flussonic and xc, with catchup-source and catchup-days). Sources shows how many streams have catch-up and for how many days. Tested against a test archive only: please report whether it works with your provider.
- Catch-up over the Xtream login: channels with catch-up are offered to Xtream apps such as TiviMate (tv_archive, has_archive in the guide, /timeshift/ and timeshift.php addresses), for the account's own channels only. Plex, Jellyfin and Emby don't get catch-up: their tuner and playlist outputs have no way to ask for the past.
- While a channel has catch-up, the TV guide keeps past listings for as long as the catch-up lasts (up to 14 days) instead of 6 hours.
- Tunerkit as an app. Get the app in the top bar puts Tunerkit on a phone's home screen or a computer's desktop (Install in Chrome and Edge, Share → Add to Home Screen on iPhone and iPad, Add to Dock in Safari on a Mac), with the steps for the device you're on. It opens in its own window, straight to the TV Guide. Nothing is stored on the device except a "Can't reach Tunerkit" page, shown after 10 seconds when the server can't be reached. Installing needs an https:// address; on plain http the button says what still works.
- Top bar: below about 1300 pixels wide the admin menu sits on its own row, so the bar no longer scrolls sideways on smaller laptops.

## 0.5.0 (beta)
- Accounts (Settings → Accounts). Add people as an admin or a viewer. A viewer sees only the TV Guide, Watch, their own recordings and, if allowed, Films and Series, for the channels of one server's list; everything else is refused. Each account has an Account page for its password.
- Xtream Codes login for apps like TiviMate and IPTV Smarters. Each account makes an app password on its Account page (shown once, separate from the web password). The app gets that account's channels with groups, logos, numbers and the TV guide. Wrong app passwords count towards the same sign-in lockout as the web page, and app passwords are masked in logs. Films and series over Xtream aren't in this version.
- One provider connection per channel. Before, Plex (with AAC sound) and Jellyfin on the same channel used two of your provider's connections. Now the channel is fetched once and each server's version is made from that copy.
- Transcoding. A server can be set to 1080p, 720p or 480p (server page → Picture): the picture is re-encoded to H.264 and the sound to AAC stereo. Viewers of the same channel at the same size share one transcode. Settings → Transcoding sets how many may run at once (default 2, 0 = off) and what does the work: the CPU, Intel/AMD graphics (VAAPI), Intel Quick Sync, or NVIDIA (NVENC). If a channel moves to a backup stream, its transcodes restart on it and viewers stay connected.
- New image for NVIDIA cards: `ghcr.io/spikey1965/tunerkit:latest-nvidia` (x86-64). The normal image is unchanged in size.

## 0.4.4 (beta)
- Stats page: hours and data for each channel, who watched (each server, the browser, recordings), data per day, and the streams that keep failing. Today, 7, 30 or 90 days; history is kept for 90 days.
- Alerts to Gotify, ntfy or any webhook (Settings → Alerts, with a test button). You hear about a failed recording, a source or guide that stopped refreshing, an IPTV account that is about to run out or has run out, and a recordings disk under 10 GB free. Each alert is sent once, not on every retry.
- Recording clashes: when more recordings overlap than your provider's connection limit allows (padding included), booking warns you, the Recordings page marks them, and a tip appears. Recordings of the same channel share a connection, so they don't count twice.
- Group filter on each source: "Keep only groups" and "Skip groups" (comma separated, with * wildcards, such as `UK*, Sports*` or `*XXX*`). If a change would take every stream away from a channel you've switched on, Tunerkit asks before saving.
- Guide matching prefers the channel's own country. A stream named "UK: Channel 4", or in a "United Kingdom" group, now gets the UK guide rather than another country's Channel 4. On a copy of a real UK line-up, 273 of 323 hand-checked channels matched the right guide, up from 236.
- Guides are served from a cached file, rebuilt in the background after a refresh or any change to channels, numbers, logos or servers. Plex and Jellyfin no longer wait while a big guide is built.
- Xtream accounts: Sources shows when the account runs out, and a tip appears 3 days before. Right after that time Tunerkit refreshes the account to catch a renewal; if it really has expired, its channels say so instead of trying every stream.
- Viewers are shown by server name ("Living room · 192.168.1.20") rather than just an address.
- New Plex tuners get a device ID with a valid HDHomeRun check digit. Older ones can get a new ID from the server's page (Plex then sees a new tuner).
- Quieter logs: films the Plex share cuts off on purpose no longer print an error each time.

## 0.4.3 (beta)
- Fixed: in dark mode the tips, page intros and ⓘ help bubbles were hard or impossible to read (light text on pale backgrounds). They now follow the page's light and dark colours.

## 0.4.2 (beta)
- Help bubbles: an ⓘ next to settings that aren't obvious (connection limits, tuners, Plex-friendly audio, audio language, numbering, line-up choices, guide refresh, remux, API keys and more). Tap it for a short explanation. On phones it stays on screen; it closes when you tap elsewhere or press Escape.
- Tips (💡): Tunerkit looks at how it's set up and suggests the next step, with a button that goes straight to the fix. For example: no connection limit set, no guide or channels without one, no channel numbers, missing logos, channels failing to play, more Plex tuners than your provider allows, Plex-friendly audio off, too many channels for Plex's guide, Jellyfin or Emby not set up yet, no recent backup. The Dashboard lists them and each page shows its own. Hide any you don't want.
- A one-line intro at the top of each page saying what it's for. Hide them in one click; Settings → Help brings hidden tips and intros back.
- Channels: a "Failing to play" filter.

## 0.4.1 (beta)
- Line-ups for every country Plex has a TV guide for (97), with each country's example postcode shown. The postcode is now optional: leave it empty and the capital's line-ups are used, which is fine for satellite and national line-ups.
- Better matching:
  - Germany and Italy (Das Erste, ProSieben, kabel eins, the regional "Fernsehen" channels, Rai, Mediaset and more).
  - Names with country tags ("DE:", "| RAW", "(D)").
  - The USA: matched by call sign as well as name; local stations by network and number ("ABC 7 New York" = WABC 7, "PIX11", "My9"), while Fox News, CBS Sports Network or PBS Kids are never taken for locals; US renames such as MSNBC → MS NOW. A New York test went from about 82 matched channels to 105–115 on Spectrum, DIRECTV, DISH, Fios and RCN.
- Free TV guides: Quick setup and Guide data list free XMLTV guides by country (EPGShare01 for about 30 countries, including US national, local and sports; epg.pw for 11), added with one click. Any other guide address still works.
- Audio language:
  - Tunerkit learns each channel's audio languages as it plays (no extra provider connection).
  - Servers with Plex-friendly audio get an Audio language setting: where a channel sends several languages, that one plays, main track before audio description.
  - The browser player has an Audio menu on channels with more than one track. Other servers still get every track and choose by their own language setting.
- Set Jellyfin or Emby up for me: paste the server's address and an API key, and Tunerkit adds its tuner and guide there and starts a guide refresh. Running it again updates the same tuner; after "Make new addresses" it replaces the old ones. The key is used once and not stored. Emby lists Live TV channels only with Emby Premiere.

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
