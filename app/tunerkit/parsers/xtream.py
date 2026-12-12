"""Xtream Codes API client (live channels)."""
from urllib.parse import quote


def api_base(server):
    s = server.strip().rstrip("/")
    if not s.startswith(("http://", "https://")):
        s = "http://" + s
    return s


def _get(client, base, user, pw, action=None):
    params = {"username": user, "password": pw}
    if action:
        params["action"] = action
    r = client.get(f"{base}/player_api.php", params=params)
    r.raise_for_status()
    return r.json()


def account(client, server, user, pw):
    """Login check. Returns the user_info/server_info dict; raises ValueError on a bad login."""
    base = api_base(server)
    info = _get(client, base, user, pw)
    ui = (info or {}).get("user_info") or {}
    if not ui or str(ui.get("auth", "1")) == "0":
        raise ValueError("Xtream login was refused (check server, username and password)")
    status = str(ui.get("status", "Active"))
    if status.lower() not in ("active", ""):
        raise ValueError(f"Xtream account status is '{status}'")
    return info


def live(client, server, user, pw):
    """Return (account_info, [entries]) for every live channel on the account."""
    base = api_base(server)
    info = account(client, server, user, pw)
    cats = {}
    for c in _get(client, base, user, pw, "get_live_categories") or []:
        cats[str(c.get("category_id"))] = c.get("category_name") or ""
    entries = []
    for s in _get(client, base, user, pw, "get_live_streams") or []:
        sid = s.get("stream_id")
        if sid is None:
            continue
        entries.append({
            "ext_id": str(sid),
            "name": (s.get("name") or "").strip() or f"Stream {sid}",
            "group": cats.get(str(s.get("category_id")), ""),
            "tvg_id": s.get("epg_channel_id") or "",
            "logo": s.get("stream_icon") or "",
            "chno": str(s.get("num") or ""),
            "url": f"{base}/live/{quote(user, safe='')}/{quote(pw, safe='')}/{sid}.ts",
            "headers": {},
        })
    return info, entries


def guide_url(server, user, pw):
    return f"{api_base(server)}/xmltv.php?username={quote(user, safe='')}&password={quote(pw, safe='')}"
