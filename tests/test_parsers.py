import gzip
import io

import httpx

from conftest import FIX
from tunerkit import matching
from tunerkit.parsers import m3u, xmltv, xtream


def test_m3u_parse():
    entries = list(m3u.with_ext_ids(m3u.parse(open(FIX / "sample.m3u", encoding="utf-8"))))
    assert len(entries) == 6
    bbc = entries[0]
    assert bbc["name"] == "UK: BBC One FHD"
    assert bbc["group"] == "UK | General, Main"          # comma inside a quoted attribute
    assert bbc["tvg_id"] == "BBCOne.uk" and bbc["logo"].endswith("bbc1.png")
    assert entries[2]["chno"] == "7"
    itv = entries[3]
    assert itv["group"] == "Entertainment"                # from #EXTGRP
    assert itv["headers"] == {"user_agent": "SpecialAgent/1.0", "referrer": "http://ref.invalid/"}
    assert entries[5]["name"] == "http://stream.invalid/bare.ts"
    assert len({e["ext_id"] for e in entries}) == 6


def test_ext_ids_repeat():
    es = list(m3u.with_ext_ids([{"name": "A", "group": "", "tvg_id": ""}, {"name": "A", "group": "", "tvg_id": ""}]))
    assert es[0]["ext_id"] != es[1]["ext_id"]


def test_matching_keys():
    assert matching.key("UK: BBC One FHD") == "bbc one"
    assert matching.key("|UK| BBC One HD") == "bbc one"
    assert matching.key("BBC One +1") == "bbc one +1"
    assert matching.clean_name("UKFHD BBC One Northern Ireland") == "BBC One Northern Ireland"
    assert matching.clean_name("UK FHD  BBC1") == "BBC1"
    assert matching.clean_name("UKSD: Crime Inv +1") == "Crime Inv +1"
    assert matching.clean_name("UK : Disney Jr") == "Disney Jr"
    assert matching.clean_name("UKFHD : RTE 1") == "RTE 1"
    assert matching.clean_name("ITV QUIZ") == "ITV QUIZ"
    assert matching.clean_name("ID+1") == "ID+1"
    assert matching.key("Sports Main Event 4K") == "sports main event"
    assert matching.key("E4 HD") == "e4"
    assert matching.key("Канал 1") == "канал 1"
    assert matching.clean_name("UK: BBC One FHD") == "BBC One"
    assert matching.clean_name("BBC One +1 HD") == "BBC One +1"
    assert matching.clean_name("Dunya News UK (720p) [Not 24/7]") == "Dunya News UK [Not 24/7]"
    assert matching.clean_name("GB News (1080p)") == "GB News"
    assert matching.fuzzy("bbc one london", ["bbc one london hd", "itv"], 0.8) == "bbc one london hd"
    # a different number is a different channel, however close the rest is
    assert matching.fuzzy("fuzzy network 5200 plus", ["fuzzy netwrk 520 plus tv"], 0.5) is None
    assert matching.fuzzy("sports 2", ["sport 1", "sport 2"]) == "sport 2"
    assert matching.fuzzy("bbc one", ["bbc one +1"], 0.5) is None


def test_xmltv_time():
    assert xmltv.parse_time("20260101120000 +0000") == 1767268800
    assert xmltv.parse_time("20260101130000 +0100") == 1767268800
    assert xmltv.parse_time("202601011200 +0000") == 1767268800
    assert xmltv.parse_time("20260101120000") == 1767268800
    assert xmltv.parse_time("20260701130000", "Europe/London") == xmltv.parse_time("20260701120000 +0000")
    assert xmltv.parse_time("rubbish") is None


def test_xmltv_parse(guide_file):
    with xmltv.open_maybe_gzip(guide_file) as f:
        items = list(xmltv.parse(f, window=(0, 4102444800)))
    chans = [d for k, d in items if k == "channel"]
    progs = [d for k, d in items if k == "programme"]
    assert [c["xml_id"] for c in chans] == ["BBCOne.uk", "C4.uk", "ITV1.uk", "f24"]
    assert chans[1]["names"] == ["Channel 4", "C4"]
    assert progs[0]["title"] == "News & Weather" and progs[0]["episode"] == "S01E05"
    assert progs[2]["sub_title"] == "Heat 3"
    assert len(progs) == 4


def test_xmltv_window_and_gzip(guide_file, tmp_path):
    gz = tmp_path / "g.xml.gz"
    gz.write_bytes(gzip.compress(guide_file.read_bytes()))
    with xmltv.open_maybe_gzip(gz) as f:
        progs = [d for k, d in xmltv.parse(f, window=(1700000000, 4102444800)) if k == "programme"]
    assert "Ancient" not in [p["title"] for p in progs] and len(progs) == 3


def test_xmltv_rejects_entities():
    bomb = b'<?xml version="1.0"?><!DOCTYPE tv [<!ENTITY a "aaaa">]><tv><channel id="x"><display-name>&a;</display-name></channel></tv>'
    try:
        list(xmltv.parse(io.BytesIO(bomb)))
    except Exception as e:
        assert "Entit" in type(e).__name__ or "entit" in str(e).lower()
    else:
        raise AssertionError("entity declaration was accepted")


def test_xtream_live():
    def handler(req):
        p = dict(req.url.params)
        if p.get("password") != "pw":
            return httpx.Response(200, json={"user_info": {"auth": 0}})
        if "action" not in p:
            return httpx.Response(200, json={"user_info": {"auth": 1, "status": "Active", "max_connections": "2"}})
        if p["action"] == "get_live_categories":
            return httpx.Response(200, json=[{"category_id": "5", "category_name": "UK News"}])
        return httpx.Response(200, json=[{"stream_id": 11, "name": "UK: News 24", "category_id": "5",
                                          "epg_channel_id": "News24.uk", "stream_icon": "http://i/x.png", "num": 1}])
    cl = httpx.Client(transport=httpx.MockTransport(handler))
    info, entries = xtream.live(cl, "prov.invalid:8080", "u s", "pw")
    assert info["user_info"]["max_connections"] == "2"
    assert entries[0]["url"] == "http://prov.invalid:8080/live/u%20s/pw/11.ts"
    assert entries[0]["group"] == "UK News" and entries[0]["ext_id"] == "11"
    try:
        xtream.live(cl, "prov.invalid", "u", "bad")
    except ValueError as e:
        assert "refused" in str(e)
    else:
        raise AssertionError
