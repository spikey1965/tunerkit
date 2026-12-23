"""Name normalisation used for de-duplicating channels across providers and for matching guide data."""
import difflib
import re
import unicodedata

# "UK: ", "|UK| ", "[UK] ", "UK | " style country prefixes (checked before lower-casing)
# also provider styles like "UKFHD BBC One", "UK FHD  BBC1", "UKSD: Crime Inv", "UK : Disney Jr"
_PREFIX = re.compile(
    r"^\s*(?:[\[\(|]?\s*[A-Z]{2,3}\s*(?:(?:F|U)?HD|SD|4K|HEVC)?\s*[\]\)|:]\s*[-|:]?\s*"
    r"|[A-Z]{2}\s?(?:(?:F|U)?HD|SD|4K|HEVC)\s*[:|-]?\s+)+")
_QUALITY = re.compile(
    r"(?<![a-z0-9])(?:uhd|fhd|hd|sd|4k|8k|hevc|h\.?26[45]|1080[pi]?|720p?|576[pi]?|50fps|60fps|raw|backup|vip|hq|lq)(?![a-z0-9])",
    re.I)


def key(name: str) -> str:
    """Comparable form of a channel name: 'UK: BBC One FHD' -> 'bbc one'."""
    if not name:
        return ""
    s = _PREFIX.sub("", name)
    folded = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    # accents fold to plain letters; non-Latin names (where folding drops the letters) keep their own
    if sum(ch.isalpha() for ch in folded) * 2 >= sum(ch.isalpha() for ch in s):
        s = folded
    s = s.lower().replace("&", " and ")
    s = _QUALITY.sub(" ", s)
    s = re.sub(r"[^\w+]+", " ", s)
    s = " ".join(s.split())
    return s or name.strip().lower()


def clean_name(name: str) -> str:
    """Display name without the country prefix and quality tags: 'UK: BBC One FHD' -> 'BBC One'."""
    s = _PREFIX.sub("", name or "")
    s = _QUALITY.sub(" ", s)
    s = re.sub(r"\(\s*\)|\[\s*\]", " ", s)
    s = " ".join(s.split()).strip(" |:-")
    return s or (name or "").strip()


def id_key(tvg_id: str) -> str:
    """Comparable form of an XMLTV channel id: 'BBCOne.uk' -> 'bbcone.uk'."""
    return (tvg_id or "").strip().lower()


def tight(k):
    """A key without its spaces, for names written apart in one place and together in the other: '5USA' and '5 USA', 'More 4' and
    'More4', "That's TV" and 'Thats TV'. Freeview calls Channel 5 just '5', and guides shorten South to Sth."""
    k = re.sub(r"\bsth\b", "south", k)
    k = re.sub(r"^5(?= ?\+1$|$)", "channel 5", k)
    return k.replace(" ", "")


def numbers(k):
    """The numbers in a key ('sports 2', 'bbc one +1' -> ('+1',)). Names that differ only by a number are
    different channels, so fuzzy matching only compares keys with the same numbers."""
    return tuple(sorted(re.findall(r"\+?\d+", k)))


class Fuzzy:
    """Close-name lookup, bucketed by the numbers in each key."""

    def __init__(self, keys):
        self.buckets = {}
        for k in keys:
            self.buckets.setdefault(numbers(k), []).append(k)

    def match(self, target, cutoff=0.88):
        if not target:
            return None
        m = difflib.get_close_matches(target, self.buckets.get(numbers(target), []), n=1, cutoff=cutoff)
        return m[0] if m else None


def fuzzy(target, candidates, cutoff=0.88):
    """Best close match for target among candidate keys (same numbers only), or None."""
    return Fuzzy(candidates).match(target, cutoff)


# ---------------------------------------------------------------- countries
# Guides from many countries share channel names (Channel 4 in the UK and Germany, Sky in the UK, Germany and New
# Zealand). When a stream says which country it's from, guide entries for that country win, and entries that are
# clearly for another country are not used.

_CC_ALIAS = {"uk": "uk", "gb": "uk", "gbr": "uk", "eng": "uk", "us": "us", "usa": "us", "ca": "ca", "can": "ca",
             "au": "au", "aus": "au", "nz": "nz", "ie": "ie", "irl": "ie", "de": "de", "ger": "de", "deu": "de",
             "fr": "fr", "fra": "fr", "es": "es", "esp": "es", "it": "it", "ita": "it", "nl": "nl", "be": "be",
             "pt": "pt", "por": "pt", "pl": "pl", "pol": "pl", "se": "se", "swe": "se", "no": "no", "nor": "no",
             "dk": "dk", "den": "dk", "fi": "fi", "fin": "fi", "at": "at", "aut": "at", "ch": "ch", "sui": "ch",
             "in": "in", "ind": "in", "za": "za", "br": "br", "bra": "br", "mx": "mx", "mex": "mx", "ar": "ar",
             "tr": "tr", "tur": "tr", "gr": "gr", "ro": "ro", "hu": "hu", "cz": "cz", "sk": "sk", "hr": "hr",
             "rs": "rs", "bg": "bg", "ua": "ua", "ru": "ru", "ae": "ae", "sa": "sa", "ph": "ph", "my": "my",
             "sg": "sg", "id": "id", "th": "th", "vn": "vn", "jp": "jp", "kr": "kr", "cn": "cn", "hk": "hk",
             "tw": "tw", "il": "il", "eg": "eg", "ng": "ng", "pk": "pk", "lk": "lk", "cl": "cl", "co": "co",
             "pe": "pe", "ve": "ve", "al": "al", "si": "si", "lt": "lt", "lv": "lv", "ee": "ee", "is": "is",
             "lu": "lu", "mt": "mt", "cy": "cy"}
_CC_NAMES = {"united kingdom": "uk", "britain": "uk", "england": "uk", "scotland": "uk", "wales": "uk",
             "freeview": "uk", "sky q": "uk", "sky glass": "uk", "usa": "us", "united states": "us", "america": "us",
             "canada": "ca", "australia": "au", "new zealand": "nz", "ireland": "ie", "germany": "de",
             "deutschland": "de", "france": "fr", "spain": "es", "espana": "es", "italy": "it", "italia": "it",
             "netherlands": "nl", "holland": "nl", "belgium": "be", "portugal": "pt", "poland": "pl", "sweden": "se",
             "norway": "no", "denmark": "dk", "finland": "fi", "austria": "at", "switzerland": "ch", "india": "in",
             "south africa": "za", "brazil": "br", "mexico": "mx", "turkey": "tr", "greece": "gr"}
# words that look like a country code at the start of a name but aren't ("IT Crowd" is rare; "NO" and "IS" are not)
_CC_PREFIX = re.compile(r"^\s*[\[\(|]?\s*([A-Za-z]{2}|[A-Za-z]{3})(?:\s*(?:F|U)?HD|\s*SD|\s*4K)?\s*[\]\)|:]")
_CC_LEAD = re.compile(r"^\s*([A-Z]{2}|[A-Z]{3})(?:\s?(?:F|U)?HD|\s?SD|\s?4K)?\s+\S")
_NAMES_RE = re.compile(r"\b(" + "|".join(sorted(map(re.escape, _CC_NAMES), key=len, reverse=True)) + r")\b")


def country(*texts):
    """Country code a stream name or group points at ('UK: BBC One' -> 'uk', 'Canada (Bell)' -> 'ca'), or ''."""
    for t in texts:
        if not t:
            continue
        m = _CC_PREFIX.match(t)
        if m and m.group(1).lower() in _CC_ALIAS:
            return _CC_ALIAS[m.group(1).lower()]
        m = _CC_LEAD.match(t)            # "UKFHD BBC One", "UK BBC One" (capitals only, so "It Takes Two" isn't Italy)
        if m and m.group(1).lower() in _CC_ALIAS and m.group(1).lower() not in ("no", "is", "my", "id", "co"):
            return _CC_ALIAS[m.group(1).lower()]
        m = _NAMES_RE.search(t.lower())
        if m:
            return _CC_NAMES[m.group(1)]
    return ""


def xml_country(xml_id):
    """Country a guide id ends with ('BBCOne.uk' -> 'uk', 'Channel4.de@HD' -> 'de', 'ABC7.us' -> 'us'), or ''."""
    s = (xml_id or "").split("@", 1)[0].strip().lower()
    if "." not in s:
        return ""
    tail = s.rsplit(".", 1)[1]
    return _CC_ALIAS.get(tail, "")


def pick_for_country(rows, cc, id_of=lambda r: r["xml_id"], exact=True):
    """From guide entries sharing a name, the one for country cc. With no country known: the first one.
    With a country known: one for that country, else one with no country in its id. Failing both, an exact name
    that only one other country's guide has is still that channel (Star Plus on a UK list is India's Star Plus);
    a name several countries share is left alone."""
    if not rows:
        return None
    if not cc:
        return rows[0]
    neutral = None
    for r in rows:
        xc = xml_country(id_of(r))
        if xc == cc:
            return r
        if not xc and neutral is None:
            neutral = r
    if neutral is None and exact and len({xml_country(id_of(r)) for r in rows}) == 1:
        return rows[0]
    return neutral
