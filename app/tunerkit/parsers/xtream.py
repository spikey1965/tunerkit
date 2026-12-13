"""Xtream Codes API client: live channels, films and series."""
import re

from .. import catchup
from urllib.parse import quote


def api_base(server):
    s = server.strip().rstrip("/")
    if not s.startswith(("http://", "https://")):
        s = "http://" + s
    return s


def _get(client, base, user, pw, action=None, **extra):
    params = {"username": user, "password": pw}
    if action:
        params["action"] = action
    params.update({k: str(v) for k, v in extra.items()})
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
        entries[-1]["catchup"], entries[-1]["catchup_src"], entries[-1]["catchup_days"] = catchup.from_xtream(s)
    return info, entries


def guide_url(server, user, pw):
    return f"{api_base(server)}/xmltv.php?username={quote(user, safe='')}&password={quote(pw, safe='')}"


# ---------------------------------------------------------------- films and series (VOD)

def _year(*vals):
    for v in vals:
        m = re.search(r"(19\d\d|20\d\d)", str(v or ""))
        if m:
            return int(m.group(1))
    return None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _name_year(name, *more):
    """'Big Adventure (2019) 1080p BluRay-X' -> ('Big Adventure', 2019); the year may also come from other fields."""
    from .m3u import clean_title
    title, year = clean_title(name)
    return title, year or _year(*more)


def vod(client, server, user, pw):
    """Return (films, series): lists of dicts in the shape vod.store() takes. Episodes are fetched later, per series."""
    base = api_base(server)
    u, p = quote(user, safe=""), quote(pw, safe="")

    def cats(action):
        return {str(c.get("category_id")): c.get("category_name") or "" for c in (_get(client, base, user, pw, action) or [])}

    films, series = [], []
    vc = cats("get_vod_categories")
    for s in _get(client, base, user, pw, "get_vod_streams") or []:
        sid = s.get("stream_id")
        if sid is None:
            continue
        ext = (s.get("container_extension") or "mp4").strip(".") or "mp4"
        name, year = _name_year((s.get("name") or s.get("title") or "").strip() or f"Film {sid}", s.get("year"), s.get("releasedate"))
        films.append({"ext_id": str(sid), "name": name, "year": year,
                      "category": vc.get(str(s.get("category_id")), ""), "poster": s.get("stream_icon") or "",
                      "plot": s.get("plot") or "", "rating": _num(s.get("rating")), "genre": s.get("genre") or "",
                      "container": ext, "added": int(_num(s.get("added")) or 0) or None,
                      "url": f"{base}/movie/{u}/{p}/{sid}.{ext}"})
    sc = cats("get_series_categories")
    for s in _get(client, base, user, pw, "get_series") or []:
        sid = s.get("series_id")
        if sid is None:
            continue
        name, year = _name_year((s.get("name") or "").strip() or f"Series {sid}", s.get("releaseDate"), s.get("release_date"))
        series.append({"ext_id": str(sid), "name": name, "year": year,
                       "category": sc.get(str(s.get("category_id")), ""), "poster": s.get("cover") or "",
                       "plot": s.get("plot") or "", "rating": _num(s.get("rating")), "genre": s.get("genre") or "",
                       "container": "", "added": int(_num(s.get("last_modified")) or 0) or None, "url": ""})
    return films, series


def series_episodes(client, server, user, pw, series_id):
    """Episodes of one series: [{ext_id, season, episode, name, plot, duration, container, url}]."""
    base = api_base(server)
    u, p = quote(user, safe=""), quote(pw, safe="")
    data = _get(client, base, user, pw, "get_series_info", series_id=series_id) or {}
    eps = data.get("episodes") or {}
    if isinstance(eps, list):          # some panels send a list of seasons
        eps = {str(i + 1): v for i, v in enumerate(eps)}
    out = []
    for season, items in eps.items():
        for e in items or []:
            eid = e.get("id")
            if eid is None:
                continue
            info = e.get("info") or {}
            ext = (e.get("container_extension") or "mp4").strip(".") or "mp4"
            out.append({"ext_id": str(eid), "season": int(_num(e.get("season") or season) or 0),
                        "episode": int(_num(e.get("episode_num")) or 0), "name": (e.get("title") or "").strip(),
                        "plot": info.get("plot") or "" if isinstance(info, dict) else "",
                        "duration": (info.get("duration") or "") if isinstance(info, dict) else "",
                        "container": ext, "url": f"{base}/series/{u}/{p}/{eid}.{ext}"})
    return out


def film_info(client, server, user, pw, vod_id):
    """Extra details for one film (plot, year, duration); {} when the panel has none."""
    base = api_base(server)
    data = _get(client, base, user, pw, "get_vod_info", vod_id=vod_id) or {}
    info = data.get("info") if isinstance(data, dict) else None
    if not isinstance(info, dict):
        return {}
    return {"plot": info.get("plot") or info.get("description") or "", "year": _year(info.get("releasedate"), info.get("year")),
            "duration": info.get("duration") or "", "genre": info.get("genre") or "", "rating": _num(info.get("rating")),
            "poster": info.get("movie_image") or info.get("cover_big") or ""}
