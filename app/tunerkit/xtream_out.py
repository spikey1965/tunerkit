"""Xtream Codes output, so TiviMate, IPTV Smarters and similar apps can sign in to Tunerkit.

Each account signs in with its username and app password (never the web password) and sees one line-up: a
viewer's own, an admin's chosen one, or else the first server's. The channel list, numbers, hidden channels,
audio settings and guide are that server's, so Xtream apps match what Plex or Jellyfin see.
Field names and types follow what real panels send; apps are strict about them (ids as strings in categories,
stream_id as a number, epg_channel_id equal to the XMLTV channel id)."""
import base64
import time
import zlib
from datetime import datetime, timezone
from urllib.parse import quote

from . import outputs


def profile_for(c, acct):
    """The server whose line-up this account gets over Xtream, or None if there are no servers."""
    if acct.get("profile_id"):
        p = c.execute("SELECT * FROM profiles WHERE id=?", (acct["profile_id"],)).fetchone()
        if p or acct.get("role") != "admin":
            return p
    if acct.get("role") == "admin":
        return c.execute("SELECT * FROM profiles ORDER BY id LIMIT 1").fetchone()
    return None


def category_id(group):
    """A stable id per group name, so filters keep working when groups are added or removed."""
    return str(zlib.crc32((group or "").encode()) & 0x7FFFFFFF or 1)


def _num(ch, i):
    try:
        return int(float(ch["guide_number"]))
    except (TypeError, ValueError, KeyError):
        return i + 1


def info(acct, password, host, port, scheme, max_conns, active=0):
    now = int(time.time())
    return {
        "user_info": {"username": acct["username"], "password": password, "message": "Tunerkit", "auth": 1,
                      "status": "Active", "exp_date": None, "is_trial": "0", "active_cons": str(active),
                      "created_at": str(acct.get("created") or now), "max_connections": str(max_conns),
                      "allowed_output_formats": ["ts"]},
        "server_info": {"url": host, "port": str(port), "https_port": str(port) if scheme == "https" else "",
                        "server_protocol": scheme, "rtmp_port": "0", "timezone": "UTC", "timestamp_now": now,
                        "time_now": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), "process": True},
    }


def denied():
    return {"user_info": {"auth": 0, "status": "Disabled", "message": "Wrong username or app password"}}


def categories(chans):
    seen, out = set(), []
    for ch in chans:
        g = ch["group_title"] or "Other"
        if g not in seen:
            seen.add(g)
            out.append({"category_id": category_id(g), "category_name": g, "parent_id": 0})
    return out


def streams(chans, base, cat=None, archive=None):
    """archive: {channel id: days of catch-up}; those channels are offered for catch-up (tv_archive)."""
    archive = archive or {}
    out = []
    for i, ch in enumerate(chans):
        g = ch["group_title"] or "Other"
        cid = category_id(g)
        if cat and cat != cid:
            continue
        out.append({"num": _num(ch, i), "name": ch["name"], "stream_type": "live", "stream_id": ch["id"],
                    "stream_icon": outputs.logo_url(ch["logo"], base), "epg_channel_id": outputs.guide_id(ch),
                    "added": str(ch.get("created") or 0), "is_adult": 0, "category_id": cid,
                    "category_ids": [int(cid)], "custom_sid": "", "tv_archive": 1 if archive.get(ch["id"]) else 0,
                    "direct_source": "", "tv_archive_duration": archive.get(ch["id"], 0)})
    return out


def _b64(s):
    return base64.b64encode((s or "").encode()).decode()


def _utc(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def epg(c, ch, limit=None, now=None, days=0):
    """get_short_epg (limit given: now and next) or get_simple_data_table (the whole listing)."""
    now = int(now or time.time())
    if not ch["epg_xml_id"]:
        return {"epg_listings": []}
    q = """SELECT rowid, start, stop, title, sub_title, descr FROM programmes WHERE source_id=? AND xml_id=? AND stop>?
           ORDER BY start"""
    rows = c.execute(q + (f" LIMIT {int(limit)}" if limit else ""), (ch["epg_source_id"], ch["epg_xml_id"],
                                                                      now if limit else now - max(6 * 3600, days * 86400))).fetchall()
    out = []
    for r in rows:
        title = r["title"] + (f": {r['sub_title']}" if r["sub_title"] else "")
        item = {"id": str(r["rowid"]), "epg_id": str(ch["id"]), "title": _b64(title), "lang": "",
                "start": _utc(r["start"]), "end": _utc(r["stop"]), "description": _b64(r["descr"]),
                "channel_id": outputs.guide_id(ch), "start_timestamp": str(r["start"]), "stop_timestamp": str(r["stop"]),
                "stream_id": str(ch["id"])}
        if not limit:
            item["now_playing"] = 1 if r["start"] <= now < r["stop"] else 0
            item["has_archive"] = 1 if days and r["stop"] <= now and r["start"] >= now - days * 86400 else 0
        out.append(item)
    return {"epg_listings": out}


def m3u(chans, base, user, password, archive=None):
    archive = archive or {}
    u, p = quote(user, safe=""), quote(password, safe="")
    out = [f'#EXTM3U url-tvg="{base}/xmltv.php?username={u}&password={p}"']
    for i, ch in enumerate(chans):
        out.append(f'#EXTINF:-1 tvg-id="{outputs.guide_id(ch)}" tvg-name="{outputs._attr(ch["name"])}" '
                   f'tvg-logo="{outputs._attr(outputs.logo_url(ch["logo"], base))}" tvg-chno="{_num(ch, i)}" '
                   f'group-title="{outputs._attr(ch["group_title"] or "Other")}"'
                   + (f' catchup="xc" catchup-days="{archive[ch["id"]]}"' if archive.get(ch["id"]) else "") + f',{ch["name"]}')
        out.append(f"{base}/live/{u}/{p}/{ch['id']}.ts")
    return "\n".join(out) + "\n"
