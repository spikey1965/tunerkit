"""Info bubbles (ⓘ) and the one-line intro at the top of each page."""
from markupsafe import Markup, escape

_ALERT_AUTH_TIP = "Gotify: an application token (Apps → Create application). ntfy and webhooks: an access token if yours needs one, sent as 'Bearer'. Stored in Tunerkit's database, never shown again."   # help text, not a secret

TIPS = {
    # sources
    "max_streams": "How many channels your provider lets you watch at the same time. Check your plan: most allow 1 or 2. "
                   "Tunerkit never opens more than this, so a recording won't knock out someone watching. 0 means no limit.",
    "source_refresh": "How often Tunerkit reloads the channel list from your provider. Once a day (24) is plenty; 0 means only when you press Refresh.",
    "xtream_guide": "Xtream logins usually come with their own TV guide. Tick this and Tunerkit adds it under Guide data for you.",
    "merge": "Providers often list the same channel several times (\"UK: BBC One\", \"BBC One HD\"). Merging makes them one channel "
             "with backup streams: if the first one fails, Tunerkit tries the next.",
    "source_url": "For a playlist: its web address, or a file in Tunerkit's /config folder. For Xtream: the server address from your provider, "
                  "such as http://example.com:8080 (without /get.php).",
    # guide data
    "free_guide": "Free XMLTV guides made by volunteers. Pick your country; you can add two to fill gaps. "
                  "Tunerkit matches them to your channels by ID and name.",
    "epg_refresh": "How often Tunerkit downloads the guide again. Every 12 or 24 hours keeps a week of listings.",
    "epg_url": "The address of an XMLTV guide (.xml or .xml.gz), or a file in Tunerkit's /config folder.",
    # channels
    "channel_number": "The number your TV guide and media server show. Leave empty and Tunerkit fills it in. "
                      "Decimals like 101.1 are fine for extra copies of a channel.",
    "channel_group": "Groups come from your provider. You can type your own, e.g. \"Sport\", to keep channels together.",
    "remux": "Only for a channel that stutters or won't play in Plex. ffmpeg tidies the stream's timing first; it costs a little CPU.",
    "channel_state": "\"On, no guide\" finds switched-on channels with no listings. \"No streams\" finds channels your provider dropped.",
    "number_from": "Gives the switched-on channels in this group numbers in order, starting from this one. Line-ups are easier if your country has one.",
    # line-ups / reorder
    "lineup_scope": "Pick the server or group that holds this country's channels, so channels from other countries aren't matched by mistake.",
    "lineup_rest": "Channels that aren't in the line-up keep their numbers, or move up out of the way (from 1001, say) so nothing clashes.",
    "lineup_check": "\"check\" marks a near match, such as a slightly different name. Extra copies of a channel get .1, .2. Both start unticked: tick the ones that are right.",
    "postcode": "Some line-ups depend on where you live (US cable, UK regional BBC and ITV). Leave it empty for satellite line-ups like Sky or HD+.",
    "reorder_mode": "\"Keep their numbers\" swaps the numbers between channels as you reorder. \"Number them from\" counts up from the number you type.",
    # servers
    "tuner_count": "How many channels Plex thinks it can record or watch at once. Set it to your provider's connection count.",
    "numbering": "Use your channel numbers, or count up from the start number in the order the channels are listed.",
    "dummy_epg": "Channels with no listings get a placeholder guide (\"BBC One\" all day). Plex hides channels that have no guide at all.",
    "transcode": "Re-encode the picture to H.264 at most this tall, for weak players or slow links (sound becomes AAC stereo too). "
                 "Heavy on the CPU: the Transcoding settings say how many may run at once and what does the work. "
                 "Servers on the same channel still share one provider connection.",
    "audio_aac": "Plex in a browser can't play some TV sound (AC3, MP2) and drops the channel. This converts it to AAC stereo. Leave it on for Plex.",
    "audio_lang": "With Plex-friendly audio Plex gets one sound track. Where a channel has several languages, this one plays "
                  "(from the second time the channel is tuned).",
    "in_guide": "Adds a tab for this server's channels to Tunerkit's TV Guide.",
    "all_groups": "On: this server gets every switched-on channel. Off: only the groups you tick, so the kids' Jellyfin can have just the kids' channels.",
    "new_addresses": "If an address leaks, this makes new ones and the old ones stop working. You'll need to put the new ones into your media server.",
    "user_lineup": "The server whose channel list this account sees: in the TV Guide and Watch for a viewer, and in Xtream apps for everyone. Hidden channels and group choices on that server's page apply.",
    "xtream_app": "For TiviMate, IPTV Smarters and other Xtream apps. Use the app password, not your Tunerkit password: apps keep it in their settings and put it in stream addresses. Make a new one if a device is lost.",
    "keep_groups": "Only channels in these groups are loaded from this source. Comma separated, * matches anything, capitals don't matter: 'UK*, Sports*'. Empty = every group. Films and series aren't affected.",
    "skip_groups": "Channels in these groups are left out: '*XXX*, *PPV*, Radio'. If a change would take every stream away from a switched-on channel, Tunerkit asks first (tick Save anyway).",
    "stats_hours": "Hours each channel was streamed from your provider. Several people watching the same channel at once count once; recordings count too.",
    "stats_failing": "Streams that failed to start in this period. A stream that keeps failing slows the channel down while Tunerkit tries the next one: move it down or remove it on the channel's page.",
    "rec_clash": "More recordings overlap than this provider's connection limit (padding before and after included). One of them won't get a stream: cancel one, or record it from another source. Live viewers and Plex's own recordings also use connections and aren't counted here.",
    "alert_url": "Gotify: your server's address (https://gotify.example.com). ntfy: the topic's full address (https://ntfy.sh/my-tunerkit). Webhook: any address that takes a JSON POST with title and message (Home Assistant, Discord bridge…).",
    "alert_token": _ALERT_AUTH_TIP,
    "device_id": "Tuners have an ID with a check digit. IDs made before Tunerkit 0.4.4 may fail it, and apps that search the network (TK_DISCOVERY) can skip them. Adding the tuner by its address works either way.",
    "api_key": "Made in Jellyfin (Dashboard → API Keys) or Emby (Settings → Advanced → API Keys). Tunerkit uses it once and doesn't keep it.",
    "tk_base": "The address Jellyfin or Emby uses to reach Tunerkit. Change it only if they reach it another way, such as a Docker network name.",
}

# most specific first
INTROS = [
    ("/stats", "What's been watched, how much data it used, and which streams keep failing."),
    ("/channels/reorder", "Drag channels into the order you want, then save. Use the arrows on a phone."),
    ("/channels/lineups", "Give your channels the numbers from a real TV line-up, such as Sky Q, Freeview or your US cable company."),
    ("/channels/", "Everything about one channel: its name and number, its streams in the order they're tried, and its guide."),
    ("/channels", "Every channel from your sources. Switch on the ones you want, then number them; only switched-on channels reach your media servers."),
    ("/names", "Suggested tidier names for your channels. Nothing changes until you pick a name and press Apply."),
    ("/logos", "Channels and their logos. Fill gaps with the guide's icon, a link or an image of your own."),
    ("/sources", "Where your channels come from: an IPTV login (Xtream), a playlist (M3U) or single streams."),
    ("/epg", "TV guide data (XMLTV). Tunerkit matches it to your channels so the guide shows what's on."),
    ("/profiles/", "This server's addresses and settings. Each server can have its own channels."),
    ("/profiles", "Your media servers and players. Each gets its own private addresses and choice of channels."),
    ("/settings", "How Tunerkit works: addresses, stream timings, the guide, recordings, films, accounts and backups."),
    ("/account", "Your password, and the details for Xtream apps such as TiviMate."),
    ("/recordings", "Recordings you've booked or made. Book one from the TV Guide by clicking a show."),
    ("/guide/search", "Search the guide for a show, film or match, and record it."),
    ("/guide", "What's on, on your switched-on channels. Click a show that's on to watch it, or a later one to record it."),
    ("/watch", "Watch live TV in this browser. ◀ ▶ (or the arrow keys) change channel."),
    ("/films", "Films from your sources. Watch, download, or add them to your Plex or Jellyfin library."),
    ("/series", "Series from your sources. Watch, download a season, or add them to your library."),
    ("/", "How Tunerkit is doing, what's playing, and tips for what to set up next."),
]


def tip(key):
    text = TIPS.get(key)
    if not text:
        return ""
    return Markup('<span class="tip"><button type="button" class="tip-btn" aria-label="What is this?" aria-expanded="false">i</button>'
                  '<span class="tip-box" role="tooltip" hidden>') + escape(text) + Markup("</span></span>")


def intro(path):
    if path.startswith(("/start", "/setup", "/login", "/vod/play")):
        return ""
    for prefix, text in INTROS:
        if (path == prefix) if prefix in ("/", "/channels", "/profiles", "/guide") else path.startswith(prefix):
            return text
    return ""
