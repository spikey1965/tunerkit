"""Audio languages: learnt from ffmpeg's own description of a stream (no extra provider connection), then used to
pick the track for outputs that keep one track (Plex-friendly audio, the browser player)."""
import re

# (code stored, name shown, every code a stream may use for it)
LANGUAGES = [
    ("eng", "English", ("eng", "en")), ("deu", "Deutsch", ("deu", "ger", "de")), ("fra", "Français", ("fra", "fre", "fr")),
    ("spa", "Español", ("spa", "esl", "es")), ("ita", "Italiano", ("ita", "it")), ("nld", "Nederlands", ("nld", "dut", "nl")),
    ("por", "Português", ("por", "pt")), ("pol", "Polski", ("pol", "pl")), ("tur", "Türkçe", ("tur", "tr")),
    ("ara", "العربية", ("ara", "ar")), ("hin", "हिन्दी", ("hin", "hi")), ("swe", "Svenska", ("swe", "sv")),
    ("dan", "Dansk", ("dan", "da")), ("nor", "Norsk", ("nor", "nob", "nno", "no")), ("fin", "Suomi", ("fin", "fi")),
    ("ell", "Ελληνικά", ("ell", "gre", "el")), ("rus", "Русский", ("rus", "ru")), ("ron", "Română", ("ron", "rum", "ro")),
    ("ces", "Čeština", ("ces", "cze", "cs")), ("hun", "Magyar", ("hun", "hu")), ("hrv", "Hrvatski", ("hrv", "hr")),
    ("srp", "Српски", ("srp", "sr")), ("bul", "Български", ("bul", "bg")), ("ukr", "Українська", ("ukr", "uk")),
    ("heb", "עברית", ("heb", "he")), ("jpn", "日本語", ("jpn", "ja")), ("kor", "한국어", ("kor", "ko")),
    ("zho", "中文", ("zho", "chi", "zh")), ("urd", "اردو", ("urd", "ur")), ("pan", "ਪੰਜਾਬੀ", ("pan", "pa")),
]
_ALIASES = {a: code for code, _, al in LANGUAGES for a in al}
NAMES = {code: name for code, name, _ in LANGUAGES}

_STREAM = re.compile(r"Stream #0:\d+(?:\[0x[0-9a-fA-F]+\])?(?:\((\w+)\))?: Audio: (.*)")


def code(lang):
    """A stream's language tag as one of LANGUAGES' codes, or '' when unknown."""
    return _ALIASES.get((lang or "").strip().lower(), "")


def parse_dump(text):
    """Audio tracks from ffmpeg's input description, in ffmpeg's order: ["eng", "eng-ad", "deu", ""].
    "-ad" marks audio description; "" is a track with no (or an unknown) language."""
    tracks = []
    for line in text.splitlines():
        m = _STREAM.search(line)
        if m:
            ad = "visual impaired" in m.group(2) or "descriptions" in m.group(2)
            tracks.append(code(m.group(1)) + ("-ad" if ad and code(m.group(1)) else ""))
    return tracks


def pick(tracks, lang):
    """Index of the track to play for a preferred language: its main track, else its audio-description track,
    else the first track."""
    if lang and tracks:
        for want in (lang, lang + "-ad"):
            if want in tracks:
                return tracks.index(want)
    return 0


def label(track, i):
    if not track:
        return f"Track {i + 1}"
    base = NAMES.get(track.removesuffix("-ad"), track)
    return base + (" (audio description)" if track.endswith("-ad") else "")


def store(tracks):
    return ",".join(tracks)


def load(text):
    return text.split(",") if text else []
