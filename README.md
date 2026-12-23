<p align="center"><img src="assets/icon.svg" width="72" alt=""></p>
<h1 align="center">Tunerkit</h1>
<p align="center">Your live TV in one place: a TV guide, a browser player, recordings, films and series, and tuner feeds for Plex, Jellyfin and Emby.</p>

[![Build image](https://github.com/spikey1965/tunerkit/actions/workflows/docker.yml/badge.svg?branch=main)](https://github.com/spikey1965/tunerkit/actions/workflows/docker.yml) [![Release](https://img.shields.io/github/v/release/spikey1965/tunerkit?include_prereleases)](https://github.com/spikey1965/tunerkit/releases) [![Docker image](https://img.shields.io/badge/ghcr.io-tunerkit-2496ED?logo=docker&logoColor=white)](https://github.com/spikey1965/tunerkit/pkgs/container/tunerkit) [![Licence: AGPL-3.0](https://img.shields.io/github/license/spikey1965/tunerkit)](https://github.com/spikey1965/tunerkit/blob/main/LICENSE) [![Stars](https://img.shields.io/github/stars/spikey1965/tunerkit?style=flat)](https://github.com/spikey1965/tunerkit/stargazers) [![Setup guide](https://img.shields.io/badge/guide-mymediabuild.uk-2bc6b4)](https://mymediabuild.uk/tunerkit-live-tv-docker/) [![Features](https://img.shields.io/badge/features-with%20screenshots-2bc6b4)](https://mymediabuild.uk/tunerkit-features/) [![Demo](https://img.shields.io/badge/demo-try%20it-2bc6b4)](https://mymediabuild.uk/tunerkit-demo/) [![Buy me a coffee](https://img.shields.io/badge/Buy%20me%20a%20coffee-support-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/bobgreggr)

<p align="center"><img src="assets/screenshot-guide.png" alt="Tunerkit's TV guide with UK Freeview channels" width="900"></p>

Tunerkit sits between your TV sources and everything that plays them. Add an HDHomeRun tuner or an M3U playlist once, choose the channels, and Tunerkit gives every app the same tidy channel list with a guide.

> **Beta (0.5.6).** Tested in Docker on Debian 13 and TrueNAS with Plex (as a tuner and through the Plex share) and Jellyfin 12.4, with an HDHomeRun CONNECT DUO on UK Freeview, and with an Xtream Codes login's catalogue of about 19,000 films and 4,000 series. Please report anything that goes wrong.

## What it does

- A TV guide in the browser, with sections, favourites and search. Click a show that's on to watch it, or a later one to record it.
- A browser player: flick through channels with ◀ ▶.
- Recordings, one-off or every episode, saved to a folder your media server already watches.
- A tuner for Plex. Plex's Live TV & DVR only accepts tuners, so Tunerkit looks like an HDHomeRun to it.
- An M3U playlist and XMLTV guide for Jellyfin, Emby and player apps (Kodi, TiviMate, VLC).
- A separate channel list for each server, with its own numbers and private addresses.
- Accounts: add people as admins or viewers. A viewer gets the TV guide, the player and their own recordings (and films and series if you allow it) for the channels of one server's list, and nothing else.
- An Xtream Codes login for apps like TiviMate and IPTV Smarters. Each account makes its own app password and gets its own channel list and guide, plus films and series if you allow it.
- Catch-up (beta): when your IPTV provider keeps an archive of a channel, shows you missed play again from the TV guide, and in Xtream apps such as TiviMate. You can also save a finished show to Recordings, where Plex and Jellyfin find it. Read from Xtream logins and from playlists with catchup tags.
- An app for your phone or computer: Get the app puts Tunerkit on your home screen or desktop, opening straight to the TV guide (needs an https:// address).
- Transcoding, if you want it: a server can get its channels as 1080p, 720p or 480p H.264 with AAC stereo sound, for weak players or slow links. On the CPU, or on an Intel, AMD or NVIDIA graphics chip.
- Quick setup: after you create your login, five short steps take you through your IPTV (Xtream login or M3U link), the TV guide, which channel groups to switch on, your media server, and channel numbers. Every step can be skipped.
- Channel numbers from real line-ups in 97 countries: Sky Q, Virgin, Freeview, Freesat and others in the UK; HD+, Sky and Vodafone in Germany; Sky Italia and Tivù Sat; cable, satellite and antenna line-ups in the USA and Canada; and more. Tunerkit matches your channels by name (and by call sign in North America), shows the list for you to check, then renumbers them. One-step undo. (The line-ups come from Plex's TV guide service, so this needs a Plex token; a free Plex account is enough.)
- Free TV guides by country, added with one click (EPGShare01, epg.pw), or any XMLTV address of your own.
- Audio language: pick the language Plex gets on channels that send several, and switch tracks in the browser player.
- Jellyfin and Emby set themselves up: paste the server's address and an API key, and Tunerkit adds its tuner and guide there.
- Help as you go: ⓘ bubbles explain settings, and tips suggest what to set up next (a connection limit, a guide, channel numbers, logos, channels that stopped playing).
- Reorder: drag channels into order, or use ▲ ▼, A to Z, or favourites first.
- Guide matching by XMLTV ID, then by name. You can also pick a match by hand.
- One connection per channel, shared by everyone watching it, whatever sound or picture size each server gets. If a channel has several streams and one dies, it moves to the next.
- Channel logos: see which channels are missing one, upload your own image, paste a link or use the guide's icon. Uploaded logos are kept inside Tunerkit.
- Tidy names: suggestions for names like "UK: BBC ONE FHD" (tags removed, capitals fixed, or the guide's name). Nothing changes until you pick.
- A Settings page for addresses, stream timings, the guide and recordings. Changes apply straight away, no restart. You can also change your password and download backups there.
- Films and series, if your source has them (Xtream Codes logins, and playlists that list .mp4/.mkv files or /movie/ and /series/ addresses): poster pages with search and categories, a browser player that moves on to the next episode, and downloads into your recordings folder.
- Films and series in Plex without downloading: the "Plex share" offers the ones you pick as ordinary folders, through a small rclone container ([plex-share](plex-share/README.md)). Jellyfin and Emby can use .strm files instead.
- A dashboard showing what's playing, failing streams and when each source last refreshed.
- A Stats page: most-watched channels, who watched, data per day, and streams that keep failing.
- Alerts to your phone through Gotify, ntfy or a webhook: failed recordings, sources that stopped refreshing, an IPTV account about to run out, a full recordings disk.
- A warning when booked recordings need more connections at once than your provider allows.
- Keep or skip channel groups when loading a big playlist (`UK*, Sports*`).

It isn't a source of channels. You bring your own: an HDHomeRun or other network tuner, or playlists you're allowed to use. It doesn't remove DRM.

## Screenshots

| Watch | Server addresses |
|---|---|
| <img src="assets/screenshot-watch.png" width="440" alt="Watching ITV1 in the browser, with what's on now and next"> | <img src="assets/screenshot-servers.png" width="440" alt="A server's tuner and guide addresses"> |

<img src="assets/screenshot-recordings.png" width="900" alt="The Recordings page: a film recording from BBC One, two more shows booked">

The TV guide and the Recordings page show UK Freeview from an HDHomeRun on an aerial (one channel name shortened). The Watch page shows ITV1. Tunerkit comes with no channels; channel names, logos and programmes belong to their owners.

## Install (Docker Compose)

1. Make a folder and save [compose.yaml](compose.yaml) in it.
2. Change the lines marked `CHANGE` (time zone, this machine's address, PUID/PGID).
3. Start it:

```sh
docker compose up -d
```

4. Open `http://<your-server>:8795` and **create the admin account straight away**. The first person to open the page sets the login.

Images are built for amd64 and arm64: `ghcr.io/spikey1965/tunerkit:latest`.

### Settings

Most settings can be changed later on Tunerkit's **Settings** page, without a restart. The values below are the starting values; a setting changed on the page wins until you press **Reset**. `TK_RECORDINGS`, `TK_AUTH`, `PUID`/`PGID` and the port can only be set here.

| Variable | Default | What it's for |
|---|---|---|
| `TK_BASE_URL` | from each request | The address media servers use to reach Tunerkit, e.g. `http://192.168.1.10:8795` |
| `TK_RECORDINGS` | | Folder (inside the container) to save recordings to. Recording is off until it's set |
| `TK_EPG_DAYS` | `7` | Days of guide kept and served |
| `TK_EPG_DEFAULT_TZ` | `UTC` | Time zone for guide times that don't say |
| `TK_AUTH` | `on` | `off` only if something else (a proxy login) protects the page |
| `TK_TRUSTED_PROXIES` | | Your reverse proxy's address or range, so the real client address is logged |
| `TK_LINGER` | `5` | Seconds a channel stays connected after the last viewer leaves (quick channel flips) |
| `TK_MAX_TRANSCODES` | `2` | Transcodes running at once (each channel at each size counts once). `0` switches transcoding off |
| `TK_ENCODER` | `cpu` | What does the transcoding: `cpu`, `vaapi` (Intel/AMD), `qsv` (Intel Quick Sync) or `nvenc` (NVIDIA, needs the `-nvidia` image) |
| `TK_VAAPI_DEVICE` | `/dev/dri/renderD128` | Graphics device for `vaapi` |
| `PUID` / `PGID` | `1000` | Owner of `/config` (and recordings) |

## First steps

After you create your login, **Quick setup** walks you through the steps below. You can reopen it any time from **Settings → Quick setup**. To do it by hand:

1. **Sources → Add a source.** For an HDHomeRun, use its playlist: `http://<hdhomerun-ip>/lineup.m3u`. Any M3U/M3U8 URL or file works the same way.
2. **Guide data → Add.** Pick a free guide for your country, or any XMLTV file or URL (plain or `.gz`).
3. **Channels:** new channels start switched off. Pick a group and press **Switch all on**. Then number them: **Channels → Line-ups** gives them Sky Q, Freeview, US cable or other numbers, and **Channels → Reorder** lets you drag them into your own order.
4. **Servers → Add a server** for each app. Its page shows the exact addresses to paste.

## Hooking up your apps

- **Plex** (needs Plex Pass): Settings → Live TV & DVR → Set up Plex DVR → enter the tuner address by hand (`http://host:8795/hdhr/<token>`), then choose the XMLTV guide option and paste the guide address.
- **Jellyfin:** Dashboard → Live TV → Tuner devices → M3U Tuner (playlist address). Then TV guide data providers → XMLTV (guide address).
- **Emby:** Live TV → M3U Tuner + XMLTV guide provider. Emby lists Live TV channels only with Emby Premiere.
- **Jellyfin or Emby, automatically:** on the server's page in Tunerkit (or Quick setup), use **Set it up for me** with the server's address and an API key (Jellyfin: Dashboard → API Keys; Emby: Settings → Advanced → API Keys). The key is used once and not stored.
- **Players** (Kodi, TiviMate, VLC): the playlist and guide addresses.
- **Xtream apps** (TiviMate, IPTV Smarters and others): on your **Account** page, press **Make an app password**. In the app choose Xtream Codes and enter the server address, your username and that app password. It's shown once; make a new one if you lose it.

Anyone with these addresses can watch your channels, so keep them private. **Make new addresses** on a server's page replaces them.

## Films and series

If a source offers films and series, Tunerkit lists them on its **Films** and **Series** pages instead of mixing them into your channels. Switch this off on the Settings page if you don't want them.

- **Watch:** open a film or episode and press Play. Most films are H.264 and play in any browser; for the rest, **Copy link** gives an address for VLC.
- **Keep:** **⬇ Download** saves a film, an episode, a season or a whole series into your recordings folder (`TK_RECORDINGS`), named the way Plex, Jellyfin and Emby expect: `Films/Title (Year)/Title (Year).mp4` and `Series/Show/Season 01/Show S01E01.mkv`. Downloads run one at a time, pause for live TV, and carry on where they stopped after a restart. The files stay yours once they're saved.
- **Plex without downloading:** tick **Plex share** on the Settings page, press **Add to library** on the films and series you want, and follow [plex-share/README.md](plex-share/README.md). Plex then sees normal folders; each film streams from your source when it plays. Add your Plex address and token on the Settings page and Tunerkit tells Plex to rescan when you add or remove titles.
- **In TiviMate and other Xtream apps:** an account's app password brings its films and series into the app's Movies and Series sections, for admins and for viewers you allow Films and Series. Each one you play uses one of the source's connections, like in the browser.
- **Jellyfin and Emby without downloading:** set `TK_VOD_LIBRARY` to a folder they can read. Tunerkit writes a small `.strm` file for each title you add to the library. Add its `Films` folder as a Movies library and `Series` as a Shows library.

Playing, downloading and the Plex share each use one of the source's connections, the same as a live channel. Downloads give way to anyone watching, and the Plex share never takes more than one connection, so live TV and recordings keep the rest.

## Accounts and transcoding

**Accounts.** Settings → Accounts. An admin can change everything. A viewer can only use the TV Guide, Watch and Recordings (their own), plus Films and Series if ticked, for the channels of the server picked as their line-up. Each account has an Account page for its password and its Xtream app password.

**Transcoding.** On a server's page, set Picture to 1080p, 720p or 480p. Only do it where a player or link needs it. Everyone watching the same channel at the same size shares one transcode, and the provider still sees one connection per channel. At live speed one 1080i channel took about 0.8 of a CPU core and 280 MB at 1080p, 0.6 of a core and 170 MB at 720p, and 0.45 of a core and 120 MB at 480p (Ryzen 7 5700G). Allow for that in the container's memory limit.

A graphics chip takes most of the work off the CPU:

- **Intel or AMD:** pass the device in (`devices: ["/dev/dri:/dev/dri"]`, plus `group_add` with the group that owns `/dev/dri/renderD128`) and set the encoder to `vaapi` (or `qsv` for Intel). The normal image includes both.
- **NVIDIA:** use `ghcr.io/spikey1965/tunerkit:latest-nvidia` (x86-64 only, about 390 MB), give it the card, and set the encoder to `nvenc`:

  ```yaml
      environment:
        - TK_ENCODER=nvenc
      deploy:
        resources:
          reservations:
            devices:
              - driver: nvidia
                count: 1
                capabilities: [gpu, video, compute, utility]
  ```

  On a GTX 1660 a 1080i channel transcodes about 10 times faster than live, using under half a CPU core.

Tunerkit tries the chosen encoder once with a 2-second test picture. If it doesn't work (for example the card isn't passed in), it uses the CPU, says why in the log, and shows it on the Settings page.

## Catch-up

Catch-up needs a provider that keeps an archive, and most don't for every channel. Tunerkit reads it from the source:

- **Xtream logins:** the channels the provider marks with `tv_archive`, and for how many days.
- **M3U playlists:** `catchup`, `catchup-source` and `catchup-days` on each `#EXTINF` line or on the `#EXTM3U` line (modes `default`, `append`, `shift`, `flussonic`, `xc`; placeholders such as `{utc}`, `{utcend}`, `{duration}`, `{offset}`, `{Y}{m}{d}{H}{M}` and `${start}`).

**Sources** shows how many streams have catch-up. A past show then gets a ↺ in the TV Guide and **Watch again** on its page, and the player has **Missed the start?** for the show that's on now. Playing a past show uses one of the source's connections, like a live channel. While a channel has catch-up, the guide keeps its past listings for that many days (up to 14) instead of 6 hours.

A finished show also gets **⬇ Save to Recordings**. Tunerkit copies it from the provider's archive into your recordings folder (`TK_RECORDINGS`), named like any recording, so Plex, Jellyfin and Emby pick it up. It uses one connection while it copies, which is usually quicker than watching it, and shows on the Recordings page marked ↺ catch-up.

Catch-up plays in the browser and in Xtream apps such as TiviMate. Plex, Jellyfin and Emby don't get it: their tuner and playlist outputs have no way to ask for the past. So far it has only been tested against a test archive, not a real provider. If it doesn't work with yours, or past shows start at the wrong hour, please open an issue.

## FAQ

**Plex says it can't find the tuner.** Enter the address by hand, including `/hdhr/<token>`, and make sure `TK_BASE_URL` is an address Plex can reach (not `localhost`).

**Channels have no guide.** Open the channel and pick its guide entry by hand, or add an XMLTV source that covers it. The Dashboard links to every switched-on channel with no guide.

**A channel won't play in the browser.** Browsers can't play every video format. Tunerkit converts MPEG-2 (ordinary Freeview channels) for you, up to the "Transcodes at once" limit in Settings. Channels sent as HEVC (H.265) may only play in Plex, Jellyfin or VLC. Plex and Jellyfin convert them for you.

**How many people can watch at once?** As many as your source allows per channel. Everyone on the same channel shares one tuner or connection, even when one server gets it transcoded.

**Where do uploaded logos and backups go?** In `./config/logos` and `./config/backups`. Tunerkit backs up its database once a day and keeps the last 7; the Settings page has a **Back up now** button and download links.

**I forgot my password.** If another admin can sign in, they can set a new one under Settings → Accounts. Otherwise: there's no reset email. Stop Tunerkit and copy a backup from `./config/backups` over `./config/tunerkit.db` (one from before the password change), or move `tunerkit.db` away to start again from the setup page.

**A film won't play in the browser.** It's probably HEVC or an .mkv/.avi file, which most browsers can't play. Use **Copy link** and open it in VLC, add it to the Plex share, or download it.

**Plex reads my whole film library through the share.** Some Plex options read every file from start to end. Switch them off in the share library's Advanced tab before its first scan: video preview thumbnails, chapter thumbnails, intro, credits and ad detection, and loudness analysis. Plex's "Perform extensive media analysis during maintenance" (Settings → Scheduled Tasks) does the same every night for all libraries.

**My playlist has 40,000 channels.** On Sources, open the source's Edit and fill in "Keep only groups" (for example `UK*, Sports*`) or "Skip groups". Only matching channels are loaded at the next refresh.

**How do alerts work?** Settings → Alerts. For Gotify, make an application in Gotify and paste its token; for ntfy, use your topic's full address. Press **Send a test alert** to check. Each problem is reported once, not on every retry.

**Can I put it on the internet?** Don't open the port directly. Use a VPN, or a reverse proxy with its own login in front.

## Updating

```sh
docker compose pull && docker compose up -d
```

Your settings, channels and guide stay in `./config`.

## Development

```sh
docker run --rm -v "$PWD":/src -w /src python:3.12-alpine3.24 \
  sh -c 'pip install -q -r requirements-dev.txt && PYTHONPATH=app python -m pytest -q tests'
```

## Licence

AGPL-3.0-or-later. See [LICENSE](LICENSE).

Made by [My Media Build](https://mymediabuild.uk). If it's useful to you, you can [buy me a coffee](https://buymeacoffee.com/bobgreggr).
