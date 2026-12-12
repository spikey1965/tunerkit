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
