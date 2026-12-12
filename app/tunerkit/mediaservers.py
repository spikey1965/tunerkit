"""Set Jellyfin or Emby up for a Tunerkit server: its M3U tuner and XMLTV guide, added through their own API with
an API key the user makes there. The key is used for that one call and never stored or shown."""
import httpx

TIMEOUT = 20


class SetupError(Exception):
    pass


def _clean(url):
    url = (url or "").strip().rstrip("/")
    if url and not url.lower().startswith(("http://", "https://")):
        url = "http://" + url
    return url


class _Api:
    def __init__(self, kind, server, key):
        self.kind = kind
        self.base = _clean(server)
        if kind == "emby" and not self.base.lower().endswith("/emby"):
            self.base += "/emby"
        auth = {"Authorization": f'MediaBrowser Token="{key}"'} if kind == "jellyfin" else {"X-Emby-Token": key}
        self.c = httpx.Client(timeout=TIMEOUT, headers={**auth, "Accept": "application/json"})

    def call(self, method, path, **kw):
        try:
            r = self.c.request(method, self.base + path, **kw)
        except httpx.HTTPError as e:
            raise SetupError(f"Couldn't reach {'Jellyfin' if self.kind == 'jellyfin' else 'Emby'} at that address "
                             f"({type(e).__name__}).")
        if r.status_code in (401, 403):
            raise SetupError("The server refused the API key. Make a new one and paste it in.")
        if r.status_code >= 400:
            raise SetupError(f"The server said HTTP {r.status_code} to {path}.")
        return r.json() if r.content and "json" in r.headers.get("content-type", "") else None

    def close(self):
        self.c.close()


def _is_ours(url, token, old_tokens):
    """An address of this Tunerkit server: its current token, or one it had before 'Make new addresses'."""
    return any(t and f"/o/{t}/" in (url or "") for t in (token, *old_tokens))


def connect(kind, server, key, m3u, xmltv, token, old_tokens=(), name="Tunerkit", tuners=2):
    """Add (or update) the tuner and guide. Returns a list of what was done."""
    if kind not in ("jellyfin", "emby"):
        raise SetupError("Only Jellyfin and Emby can be set up automatically.")
    if not _clean(server) or not key.strip():
        raise SetupError("Fill in the server address and the API key.")
    api = _Api(kind, server, key.strip())
    done = []
    try:
        api.call("GET", "/System/Info")                 # checks the address and the key first
        conf = api.call("GET", "/System/Configuration/livetv") or {}
        for t in conf.get("TunerHosts") or []:
            if _is_ours(t.get("Url"), token, old_tokens) and t.get("Url") != m3u:
                api.call("DELETE", "/LiveTv/TunerHosts", params={"id" if kind == "jellyfin" else "Id": t["Id"]})
                done.append("removed the old tuner")
        for p in conf.get("ListingProviders") or []:
            if _is_ours(p.get("Path"), token, old_tokens) and p.get("Path") != xmltv:
                api.call("DELETE", "/LiveTv/ListingProviders", params={"id" if kind == "jellyfin" else "Id": p["Id"]})
                done.append("removed the old guide")
        tuner = next((t for t in conf.get("TunerHosts") or [] if t.get("Url") == m3u), None)
        body = dict(tuner or {})
        body.update({"Type": "m3u", "Url": m3u, "FriendlyName": name, "TunerCount": int(tuners), "ImportFavoritesOnly": False,
                     "AllowHWTranscoding": False, "Source": "Tunerkit"})
        if kind == "jellyfin":
            body.update({"EnableStreamLooping": False, "IgnoreDts": True, "AllowStreamSharing": True})
        else:
            body.update({"PreferEpgChannelNumbers": False, "PreferEpgChannelImages": False, "ImportGuideData": False})
        api.call("POST", "/LiveTv/TunerHosts", json=body)
        done.append("updated the tuner" if tuner else "added the tuner")
        if not any(p.get("Path") == xmltv for p in conf.get("ListingProviders") or []):
            api.call("POST", "/LiveTv/ListingProviders", json={"Type": "xmltv", "Path": xmltv, "EnableAllTuners": True},
                     params={"validateListings": "false", "validateLogin": "false"} if kind == "jellyfin" else None)
            done.append("added the guide")
        else:
            done.append("the guide was already there")
        tasks = api.call("GET", "/ScheduledTasks") or []
        task = next((t for t in tasks if t.get("Key") == "RefreshGuide"), None)
        if task:
            api.call("POST", f"/ScheduledTasks/Running/{task['Id']}")
            done.append("started a guide refresh")
    finally:
        api.close()
    return done
