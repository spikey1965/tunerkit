"""Free XMLTV guides by country, offered on Quick setup and the Guide data page (any other address can be typed)."""

EPGSHARE = "https://epgshare01.online/epgshare01/epg_ripper_{}.xml.gz"
EPGPW = "https://epg.pw/xmltv/epg_{}.xml.gz"

# (country, [(label, url)])
GUIDES = [
    ("United Kingdom", [("EPGShare01", EPGSHARE.format("UK1")), ("epg.pw", EPGPW.format("GB"))]),
    ("Ireland", [("EPGShare01", EPGSHARE.format("IE1"))]),
    ("United States", [("EPGShare01 (national channels)", EPGSHARE.format("US2")),
                       ("EPGShare01 (local stations)", EPGSHARE.format("US_LOCALS1")),
                       ("EPGShare01 (sports)", EPGSHARE.format("US_SPORTS1")), ("epg.pw", EPGPW.format("US"))]),
    ("Canada", [("EPGShare01", EPGSHARE.format("CA2")), ("epg.pw", EPGPW.format("CA"))]),
    ("Australia", [("EPGShare01", EPGSHARE.format("AU1")), ("epg.pw", EPGPW.format("AU"))]),
    ("New Zealand", [("EPGShare01", EPGSHARE.format("NZ1")), ("epg.pw", EPGPW.format("NZ"))]),
    ("Germany", [("EPGShare01", EPGSHARE.format("DE1")), ("epg.pw", EPGPW.format("DE"))]),
    ("Austria", [("EPGShare01", EPGSHARE.format("AT1"))]),
    ("Switzerland", [("EPGShare01", EPGSHARE.format("CH1"))]),
    ("Italy", [("EPGShare01", EPGSHARE.format("IT1"))]),
    ("France", [("EPGShare01", EPGSHARE.format("FR1")), ("epg.pw", EPGPW.format("FR"))]),
    ("Spain", [("EPGShare01", EPGSHARE.format("ES1")), ("epg.pw", EPGPW.format("ES"))]),
    ("Portugal", [("EPGShare01", EPGSHARE.format("PT1"))]),
    ("Netherlands", [("EPGShare01", EPGSHARE.format("NL1"))]),
    ("Belgium", [("EPGShare01", EPGSHARE.format("BE2"))]),
    ("Poland", [("EPGShare01", EPGSHARE.format("PL1"))]),
    ("Sweden", [("EPGShare01", EPGSHARE.format("SE1"))]),
    ("Denmark", [("EPGShare01", EPGSHARE.format("DK1"))]),
    ("Norway", [("EPGShare01", EPGSHARE.format("NO1"))]),
    ("Finland", [("EPGShare01", EPGSHARE.format("FI1"))]),
    ("Greece", [("EPGShare01", EPGSHARE.format("GR1"))]),
    ("Turkey", [("EPGShare01", EPGSHARE.format("TR1"))]),
    ("Romania", [("EPGShare01", EPGSHARE.format("RO1"))]),
    ("Croatia", [("EPGShare01", EPGSHARE.format("HR1"))]),
    ("Czech Republic", [("EPGShare01", EPGSHARE.format("CZ1"))]),
    ("Hungary", [("EPGShare01", EPGSHARE.format("HU1"))]),
    ("Mexico", [("EPGShare01", EPGSHARE.format("MX1"))]),
    ("Brazil", [("EPGShare01", EPGSHARE.format("BR1")), ("epg.pw", EPGPW.format("BR"))]),
    ("Argentina", [("EPGShare01", EPGSHARE.format("AR1"))]),
    ("India", [("EPGShare01", EPGSHARE.format("IN1")), ("epg.pw", EPGPW.format("IN"))]),
    ("South Africa", [("EPGShare01", EPGSHARE.format("ZA1")), ("epg.pw", EPGPW.format("ZA"))]),
    ("Sports channels (many countries)", [("EPGShare01 beIN", EPGSHARE.format("BEIN1"))]),
]

KNOWN = {url: f"{country}: {label}" for country, items in GUIDES for label, url in items}


def name_for(url):
    return KNOWN.get(url, "TV guide")
