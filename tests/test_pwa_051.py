"""0.5.1: Tunerkit as a home screen / desktop app (PWA). The app files open without a login (a browser fetches them
before anyone signs in), the service worker covers the whole site and stores only the offline page."""
import json

from tunerkit import config
from test_app import client  # noqa: F401  (fixture)
from test_accounts_050 import two, _login, PW  # noqa: F401


def test_manifest_and_worker_open_without_login(client, monkeypatch):
    monkeypatch.setattr(config, "AUTH", True)
    client.post("/setup", data={"username": "admin", "password": PW, "password2": PW})
    client.cookies.clear()
    r = client.get("/manifest.webmanifest")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/manifest+json")
    m = json.loads(r.text)
    assert m["name"] == "Tunerkit" and m["display"] == "standalone" and m["start_url"] == "/guide" and m["scope"] == "/"
    assert {"any", "maskable"} <= {i["purpose"] for i in m["icons"]}
    for i in m["icons"]:
        assert client.get(i["src"]).status_code == 200
    sw = client.get("/sw.js")
    assert sw.status_code == 200 and sw.headers["content-type"].startswith("text/javascript")
    assert "tk-offline" in sw.text and "no-cache" in sw.headers["cache-control"]
    off = client.get("/static/pwa/offline.html")
    assert off.status_code == 200 and "tk-offline" in off.text and "<script" not in off.text
    assert client.get("/static/pwa/icon-180.png").status_code == 200
    assert client.get("/guide", follow_redirects=False).status_code == 303          # pages still need a login


def test_pages_link_the_app(client):
    html = client.get("/guide").text
    assert 'rel="manifest" href="/manifest.webmanifest"' in html and "apple-touch-icon" in html
    assert 'id="getApp"' in html and 'id="appDlg"' in html
    assert "<script>" not in html                                                     # CSP: no inline scripts
    js = client.get("/static/app.js").text
    assert 'serviceWorker.register("/sw.js")' in js and "beforeinstallprompt" in js


def test_viewer_gets_the_app_too(two):
    cl, _, _ = two
    _login(cl, "bob")
    assert 'id="getApp"' in cl.get("/guide").text
    assert cl.get("/manifest.webmanifest").status_code == 200 and cl.get("/sw.js").status_code == 200
