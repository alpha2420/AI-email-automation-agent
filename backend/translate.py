"""Translates replies that aren't in English, so every reply can be read (and classified) in English.

Library: deep-translator. Google Translate first; MyMemory when Google refuses (it rate-limits
some networks with HTTP 429). Both are free and need no key. Language detection: langdetect,
with a quick English check first so ordinary English replies never leave the server.

Each text is translated once: results are cached in translations.db (DATA_DIR), so re-reading
or re-checking a reply costs nothing. Only the person's own words are sent (the caller strips
the quoted thread, signature and footer), which also keeps MyMemory's small daily allowance.
"""
import datetime
import hashlib
import os
import re
import sqlite3
import threading
import time
from typing import Optional

DB_DIR = os.getenv("DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "db")
DB_PATH = os.path.join(DB_DIR, "translations.db")
_lock = threading.Lock()

LANG_NAMES = {"de": "German", "fr": "French", "es": "Spanish", "it": "Italian", "nl": "Dutch", "pt": "Portuguese",
              "sv": "Swedish", "da": "Danish", "no": "Norwegian", "fi": "Finnish", "pl": "Polish", "cs": "Czech",
              "sk": "Slovak", "hu": "Hungarian", "ro": "Romanian", "tr": "Turkish", "el": "Greek", "ru": "Russian",
              "uk": "Ukrainian", "ja": "Japanese", "ko": "Korean", "zh-cn": "Chinese", "zh-tw": "Chinese",
              "ar": "Arabic", "he": "Hebrew", "hi": "Hindi", "id": "Indonesian", "vi": "Vietnamese", "th": "Thai",
              "ca": "Catalan", "hr": "Croatian", "sl": "Slovenian", "bg": "Bulgarian", "et": "Estonian",
              "lv": "Latvian", "lt": "Lithuanian"}
# MyMemory wants a locale code for some languages
_MYMEMORY_CODES = {"de": "de-DE", "fr": "fr-FR", "es": "es-ES", "it": "it-IT", "nl": "nl-NL", "pt": "pt-PT",
                   "sv": "sv-SE", "da": "da-DK", "no": "nb-NO", "fi": "fi-FI", "pl": "pl-PL", "zh-cn": "zh-CN",
                   "zh-tw": "zh-TW", "ja": "ja-JP", "ko": "ko-KR", "ru": "ru-RU", "tr": "tr-TR", "cs": "cs-CZ"}
# words that are English-only (not "no", "a", "me" ... which Spanish / Italian / Portuguese share)
_EN_WORDS = set("the an and or but is are was were be been you we they he she it this that to of on for with "
                "at by from as not yes please thanks thank your our my us will would can could have has had do "
                "does did am out office until back email message regards best hello dear i'm we're don't".split())
_google_blocked_until = [0.0]   # Google refused (HTTP 429): use MyMemory for a while


def _conn():
    os.makedirs(DB_DIR, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.execute("CREATE TABLE IF NOT EXISTS translations (key TEXT PRIMARY KEY, lang TEXT, text_en TEXT, via TEXT, created_at TEXT)")
    return c


def looks_english(text: str) -> bool:
    words = re.findall(r"[a-zA-Z']+", text.lower())
    if not words:
        return True   # numbers / addresses only: nothing to translate
    letters = re.sub(r"[\W\d_]", "", text)
    if letters and sum(ch.isascii() for ch in letters) / len(letters) < 0.85:
        return False  # accents, Cyrillic, CJK ...
    return sum(w in _EN_WORDS for w in words) / len(words) >= 0.18


def detect_language(text: str) -> str:
    """ISO code ('de', 'fr' ...) or 'en'. Very short texts ("USA", "ok") and texts that clearly
    read as English count as English: language detection guesses wildly on a word or two."""
    words = re.findall(r"[^\W\d_]+", text)
    if len(words) < 3 or len("".join(words)) < 12:
        return "en"
    english = looks_english(text)
    try:
        from langdetect import DetectorFactory, detect_langs
        DetectorFactory.seed = 0   # same answer every time
        found = detect_langs(text)
    except Exception:
        return "en" if english else "unknown"
    # only languages business replies come in: langdetect calls short German "Afrikaans"
    known = [g for g in found if g.lang in LANG_NAMES or g.lang == "en"]
    if not known:
        if re.search(r"[äöüß]|\b(?:kein|keine|nicht|und|ich|sie|bitte|danke|wir|ihr)\b", text, re.I):
            return "de"
        if re.search(r"\b(?:geen|niet|bedankt|wij|graag|het|een)\b", text, re.I):
            return "nl"
        return "unknown"
    best = known[0]
    if best.lang == "en" or (english and best.prob < 0.9):
        return "en"
    return best.lang


def _chunks(text: str, size: int):
    """Pieces of at most `size` characters, split on line / sentence boundaries."""
    out, cur = [], ""
    for part in re.split(r"(?<=[.!?\n])\s+", text):
        while len(part) > size:
            out.append(part[:size])
            part = part[size:]
        if len(cur) + len(part) + 1 > size and cur:
            out.append(cur)
            cur = part
        else:
            cur = f"{cur} {part}".strip() if cur else part
    if cur:
        out.append(cur)
    return out


def _google(text: str) -> str:
    from deep_translator import GoogleTranslator
    t = GoogleTranslator(source="auto", target="en")
    return "\n".join(t.translate(p) or "" for p in _chunks(text, 4500))


def _mymemory(text: str, lang: str) -> str:
    from deep_translator import MyMemoryTranslator
    t = MyMemoryTranslator(source=_MYMEMORY_CODES.get(lang, lang), target="en-GB")
    return " ".join(t.translate(p) or "" for p in _chunks(text, 450))


def to_english(text: str, max_chars: int = 2000) -> Optional[dict]:
    """None when the text is English (or empty). Otherwise {"lang", "lang_name", "text_en", "via"};
    "text_en" is "" when no translator could be reached (the caller keeps the original)."""
    text = (text or "").strip()[:max_chars]
    if len(re.sub(r"\W", "", text)) < 2:
        return None
    lang = detect_language(text)
    if lang == "en":
        return None
    key = hashlib.sha1(text.encode()).hexdigest()
    try:
        with _lock, _conn() as c:
            row = c.execute("SELECT lang, text_en, via FROM translations WHERE key=?", (key,)).fetchone()
        if row:
            return {"lang": row[0], "lang_name": LANG_NAMES.get(row[0], row[0]), "text_en": row[1], "via": row[2]}
    except Exception:
        pass
    text_en, via, err = "", "", ""
    for name, fn in (("google", lambda: _google(text)), ("mymemory", lambda: _mymemory(text, lang))):
        if (name == "mymemory" and lang == "unknown") or (name == "google" and time.time() < _google_blocked_until[0]):
            continue
        try:
            text_en = (fn() or "").strip()
            if text_en and text_en.lower() != text.lower():
                via = name
                break
        except Exception as e:
            err = f"{name}: {type(e).__name__}"
            if name == "google" and "TooManyRequests" in type(e).__name__:
                _google_blocked_until[0] = time.time() + 30 * 60
            text_en = ""
    if not text_en:
        print(f"translate: couldn't translate a {lang} reply ({err or 'no result'})", flush=True)
        return {"lang": lang, "lang_name": LANG_NAMES.get(lang, lang), "text_en": "", "via": ""}
    try:
        with _lock, _conn() as c:
            c.execute("INSERT OR REPLACE INTO translations VALUES(?,?,?,?,?)",
                      (key, lang, text_en, via, datetime.datetime.utcnow().isoformat()))
    except Exception:
        pass
    return {"lang": lang, "lang_name": LANG_NAMES.get(lang, lang), "text_en": text_en, "via": via}
