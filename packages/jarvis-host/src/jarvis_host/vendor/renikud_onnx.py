# SPDX-FileCopyrightText: Maxim Melichov, Yakov Kolani, Morris Alper
# SPDX-License-Identifier: MIT
# Vendored from https://huggingface.co/notmax123/RenikudPlus (commit 679c56c)
# Local changes: accept optional `sess_options` for non-spinning CPUExecutionProvider; the warning
# about letters left in the output does not repeat them.
"""renikud_onnx — single-file wrapper for the RenikudPlus ONNX models.

Usage: put this file next to your script, then `from renikud_onnx import G2P`.
Requires: onnxruntime, numpy. Bundles the Hebrew number front end.

One optional decode layer beyond the neural graph: a force-only runtime
lexicon (`lexicon=` — a surface -> IPA map that always wins where it
matches). Off unless you pass one.
"""
from __future__ import annotations

import json
import re
import unicodedata

import numpy as np
import onnxruntime as ort

# --------------------------------------------------------------------------
# Number words
# --------------------------------------------------------------------------

MASC_UNITS = ["אפס", "אחד", "שניים", "שלושה", "ארבעה", "חמישה", "שישה", "שבעה", "שמונה", "תשעה", "עשרה"]
FEM_UNITS = ["אפס", "אחת", "שתיים", "שלוש", "ארבע", "חמש", "שש", "שבע", "שמונה", "תשע", "עשר"]

# Construct ("smikhut") forms, used for 2 before a counted noun and for the
# 3..10 multipliers of אלפים.
MASC_CONSTRUCT = {2: "שני", 3: "שלושת", 4: "ארבעת", 5: "חמשת", 6: "ששת", 7: "שבעת",
                  8: "שמונת", 9: "תשעת", 10: "עשרת"}
FEM_CONSTRUCT = {2: "שתי"}

MASC_TEENS = ["אחד עשר", "שנים עשר", "שלושה עשר", "ארבעה עשר", "חמישה עשר",
              "שישה עשר", "שבעה עשר", "שמונה עשר", "תשעה עשר"]
FEM_TEENS = ["אחת עשרה", "שתים עשרה", "שלוש עשרה", "ארבע עשרה", "חמש עשרה",
             "שש עשרה", "שבע עשרה", "שמונה עשרה", "תשע עשרה"]

TENS = {2: "עשרים", 3: "שלושים", 4: "ארבעים", 5: "חמישים",
        6: "שישים", 7: "שבעים", 8: "שמונים", 9: "תשעים"}

HUNDREDS = {1: "מאה", 2: "מאתיים", 3: "שלוש מאות", 4: "ארבע מאות", 5: "חמש מאות",
            6: "שש מאות", 7: "שבע מאות", 8: "שמונה מאות", 9: "תשע מאות"}

ORD_MASC = {1: "ראשון", 2: "שני", 3: "שלישי", 4: "רביעי", 5: "חמישי",
            6: "שישי", 7: "שביעי", 8: "שמיני", 9: "תשיעי", 10: "עשירי"}
ORD_FEM = {1: "ראשונה", 2: "שנייה", 3: "שלישית", 4: "רביעית", 5: "חמישית",
           6: "שישית", 7: "שביעית", 8: "שמינית", 9: "תשיעית", 10: "עשירית"}

MONTHS = {1: "ינואר", 2: "פברואר", 3: "מרץ", 4: "אפריל", 5: "מאי", 6: "יוני",
          7: "יולי", 8: "אוגוסט", 9: "ספטמבר", 10: "אוקטובר", 11: "נובמבר", 12: "דצמבר"}
MONTH_NAMES = set(MONTHS.values())

FRACTIONS = {
    (1, 2): "חצי", (1, 3): "שליש", (1, 4): "רבע", (2, 3): "שני שלישים",
    (3, 4): "שלושת רבעי", (1, 5): "חמישית", (2, 5): "שתי חמישיות",
    (3, 5): "שלוש חמישיות", (4, 5): "ארבע חמישיות", (1, 6): "שישית",
    (1, 8): "שמינית", (3, 8): "שלוש שמיניות", (1, 10): "עשירית",
}

MASC, FEM = "m", "f"


def _vav(word: str) -> str:
    """Attach the conjunction ו to a word (orthography only; the model does the
    phonology, so no ‏u/ve sandhi is applied here)."""
    return "ו" + word


def _units(n: int, gender: str) -> str:
    return (MASC_UNITS if gender == MASC else FEM_UNITS)[n]


def _teens(n: int, gender: str) -> str:
    return (MASC_TEENS if gender == MASC else FEM_TEENS)[n - 11]


def _thousands_words(k: int) -> list[str]:
    """The אלף / אלפים group for a multiplier `k` (1 .. 999)."""
    if k == 1:
        return ["אלף"]
    if k == 2:
        return ["אלפיים"]
    if k in MASC_CONSTRUCT:
        return [MASC_CONSTRUCT[k], "אלפים"]
    return cardinal(k, MASC).split() + ["אלף"]


def _sub_thousand_groups(n: int, gender: str) -> list[list[str]]:
    """Split 1..999 into word groups (hundreds / tens+units)."""
    groups: list[list[str]] = []
    if n >= 100:
        groups.append(HUNDREDS[n // 100].split())
        n %= 100
    if n >= 20:
        tail = [TENS[n // 10]]
        if n % 10:
            tail.append(_vav(_units(n % 10, gender)))
        groups.append(tail)
    elif n >= 11:
        groups.append(_teens(n, gender).split())
    elif n >= 1:
        groups.append([_units(n, gender)])
    return groups


def cardinal(n: int, gender: str = FEM, construct: bool = False) -> str:
    """Hebrew cardinal for 0 .. 999,999.

    `construct` yields שני / שתי (2) and שלושת … עשרת (3..10), the forms used
    before a counted noun in the gold asset.
    """
    if n < 0:
        return "מינוס " + cardinal(-n, gender, construct)
    if n == 0:
        return "אפס"
    if construct:
        table = MASC_CONSTRUCT if gender == MASC else FEM_CONSTRUCT
        if n in table:
            return table[n]
    groups: list[list[str]] = []
    if n >= 1000:
        groups.append(_thousands_words(n // 1000))
        n %= 1000
    groups.extend(_sub_thousand_groups(n, gender))
    # The conjunction lands on the final component only, and only when that
    # component does not already carry one (…שלושים ושניים keeps a single ו).
    if len(groups) > 1 and not any(w.startswith("ו") for w in groups[-1]):
        groups[-1] = [_vav(groups[-1][0])] + groups[-1][1:]
    return " ".join(w for g in groups for w in g)


def ordinal(n: int, gender: str = MASC, definite: bool = False) -> str:
    """Hebrew ordinal.  Above 10 Hebrew uses the definite cardinal
    (``ה-11`` → האחת עשרה), which is what the gold asset does."""
    table = ORD_MASC if gender == MASC else ORD_FEM
    if n in table:
        word = table[n]
        return ("ה" + word) if definite else word
    card = cardinal(n, FEM if gender == FEM else MASC)
    return ("ה" + card) if definite else card


def spell_digits(digits: str) -> str:
    """Digit-by-digit reading (identifiers, phone numbers, codes)."""
    return " ".join(FEM_UNITS[int(d)] for d in digits)


# --------------------------------------------------------------------------
# Gender of the counted noun
# --------------------------------------------------------------------------

# ־ים plurals that are feminine, and ־ות plurals that are masculine: the two
# classes the ending heuristic gets wrong.
FEM_IM_PLURALS = {
    "שנים", "נשים", "מילים", "ביצים", "דבורים", "חיטים", "תאנים", "פעמים",
    "אבנים", "עצים", "יונים", "צפרניים", "שעורים",
}
MASC_OT_PLURALS = {
    "שולחנות", "כיסאות", "מקומות", "לילות", "קולות", "חלומות", "רחובות",
    "אבות", "שמות", "לוחות", "קירות", "מטבעות", "שבועות", "רעיונות",
    "חלונות", "זנבות", "מזלגות", "סכינים", "אריות", "נכסים",
}

# Explicit singular / irregular entries.  Everything else falls through to the
# ending heuristic below.
NOUN_GENDER = {
    # feminine
    "שעה": FEM, "שעות": FEM, "דקה": FEM, "דקות": FEM, "שניה": FEM, "שניות": FEM,
    "שנה": FEM, "שנות": FEM, "מנה": FEM, "מנות": FEM, "כוס": FEM, "כוסות": FEM,
    "קומה": FEM, "קומות": FEM, "פעם": FEM, "פעמים": FEM, "בת": FEM, "בנות": FEM,
    "מעלה": FEM, "מעלות": FEM, "טיסה": FEM, "טיסות": FEM, "אישה": FEM, "נשים": FEM,
    "דירה": FEM, "דירות": FEM, "עונה": FEM, "עונות": FEM, "שורה": FEM, "שורות": FEM,
    "חנות": FEM, "חנויות": FEM, "מסעדה": FEM, "מסעדות": FEM, "פגישה": FEM, "פגישות": FEM,
    "יחידה": FEM, "יחידות": FEM, "משימה": FEM, "משימות": FEM, "מחברת": FEM, "מחברות": FEM,
    "מעטפה": FEM, "מעטפות": FEM, "חולצה": FEM, "חולצות": FEM, "מיטה": FEM, "מיטות": FEM,
    "דלת": FEM, "דלתות": FEM, "רגל": FEM, "רגליים": FEM, "יד": FEM, "ידיים": FEM,
    "עין": FEM, "עיניים": FEM, "אוזן": FEM, "אוזניים": FEM, "עיר": FEM, "ערים": FEM,
    "ארץ": FEM, "דרך": FEM, "נפש": FEM, "כיתה": FEM, "כיתות": FEM,
    # masculine
    "שקל": MASC, "שקלים": MASC, 'ש"ח': MASC, "אגורה": FEM, "אגורות": FEM,
    "דולר": MASC, "דולרים": MASC, "יורו": MASC, "אירו": MASC,
    "יום": MASC, "ימים": MASC, "ימי": MASC, "חודש": MASC, "חודשים": MASC, "חודשי": MASC,
    "שבוע": MASC, "שבועות": MASC, "איש": MASC, "אנשים": MASC, "ילד": MASC, "ילדים": MASC,
    "בן": MASC, "בנים": MASC, "חבר": MASC, "חברים": MASC, "עובד": MASC, "עובדים": MASC,
    "ספר": MASC, "ספרים": MASC, "כלב": MASC, "כלבים": MASC, "חתול": MASC, "חתולים": MASC,
    "תפוח": MASC, "תפוחים": MASC, "כרטיס": MASC, "כרטיסים": MASC,
    "מטר": MASC, "מטרים": MASC, "קילומטר": MASC, "קילו": MASC, "ליטר": MASC,
    "מיליון": MASC, "מיליארד": MASC, "אלף": MASC, "אחוז": MASC, "אחוזים": MASC,
    "מוצר": MASC, "מוצרים": MASC, "משתתף": MASC, "משתתפים": MASC,
    "בניין": MASC, "בניינים": MASC, "משרד": MASC, "משרדים": MASC,
    "סטודנט": MASC, "סטודנטים": MASC, "דייר": MASC, "דיירים": MASC,
    "עט": MASC, "עטים": MASC, "מכתב": MASC, "מכתבים": MASC, "כדור": MASC, "כדורים": MASC,
    "נרשם": MASC, "נרשמים": MASC, "פועל": MASC, "פועלים": MASC,
    'ק"ג': MASC, 'ק"מ': MASC, 'מ"ר': MASC, 'קמ"ש': MASC, 'מ"מ': MASC, 'ס"מ': MASC,
}

# Prefix letters that can be glued onto a Hebrew word.
_PREFIX_RE = re.compile(r"^(?:[בכלמשו]?ה|[בכלמשוה])")


def _strip_prefix(word: str) -> str:
    if len(word) > 3:
        stripped = _PREFIX_RE.sub("", word, count=1)
        if len(stripped) >= 2:
            return stripped
    return word


def noun_gender(word: str) -> str | None:
    """Gender of a counted noun, or None when `word` does not look like one.

    Order: explicit lexicon → irregular-plural sets → ending heuristic.
    Returning None (rather than defaulting) is what lets the caller tell
    "8 שעות" (counted) apart from "ב-8 שילמתי" (an hour).
    """
    word = word.strip(".,!?;:\"'()[]—–-")
    if not word:
        return None
    for candidate in (word, _strip_prefix(word)):
        if candidate in NOUN_GENDER:
            return NOUN_GENDER[candidate]
        if candidate in FEM_IM_PLURALS:
            return FEM
        if candidate in MASC_OT_PLURALS:
            return MASC
    stem = _strip_prefix(word)
    if len(stem) < 3:
        return None
    if stem.endswith("יות") or stem.endswith("ות"):
        return FEM
    if stem.endswith("ים") or stem.endswith("יים"):
        return MASC
    return None


# --------------------------------------------------------------------------
# Context vocabularies
# --------------------------------------------------------------------------

# A numeral within 3 tokens after one of these is an identifier, not a count.
CODE_NOUNS = {
    "קוד", "מספר", "מיקוד", "סיסמה", "סיסמא", "סיומת", "ברקוד", "טלפון",
    "שלוחה", "סניף", "מזהה", "כרטיס", "אשראי", "פוליסה", "הזמנה",
    "משלוח", "זהות", "ת.ז", 'ת"ז', "רישיון", "אימות", "פנימי", "סודי",
    "סידורי", "חשאי", "אישי", "בנק", "גישה", "ז", "מנעול",
}
# A bare numeral right after one of these is an ordinal.
ORDINAL_NOUNS = {
    "קומה", "פעם", "מקום", "פרק", "חלק", "עונה", "טסט", "שורה", "שלב",
    "כיתה", "רבעון", "סיבוב", "מחזור",
}
HOUR_CUES = {"שעה", "השעה", "בשעה", "לשעה", "שעון", "השעון"}
DAY_OF_MONTH_CUES = {"לחודש", "בחודש", "החודש"}
YEAR_CUES = {"שנת", "בשנת", "משנת", "לשנת", "שנה", "השנה"}

_PUNCT_TAIL = ".,!?;:\"')]…"
_HEB = "֐-ת"


# --------------------------------------------------------------------------
# Sub-expanders
# --------------------------------------------------------------------------

def _hour_word(h: int) -> str:
    """12-hour clock hour, feminine (the gold asset always converts 24h→12h)."""
    h = h % 24
    if h == 0:
        h = 12
    if h > 12:
        h -= 12
    return cardinal(h, FEM)


def expand_time(hh: int, mm: int) -> str:
    """`hh:mm` → spoken Hebrew.  ורבע / וחצי / רבע ל־ / עשרים ל־."""
    hour = _hour_word(hh)
    if mm == 0:
        return hour
    if mm == 15:
        return hour + " ורבע"
    if mm == 30:
        return hour + " וחצי"
    if mm == 45:
        return "רבע ל" + _hour_word(hh + 1)
    if mm < 30:
        return hour + " " + _vav(cardinal(mm, MASC))
    if mm > 30:
        return cardinal(60 - mm, MASC) + " ל" + _hour_word(hh + 1)
    return hour


def expand_date(day: int, month: int, year: int | None) -> str:
    """`D.M[.YYYY]` → masculine day + ב+month + feminine year."""
    out = cardinal(day, MASC) + " ב" + MONTHS[month]
    if year is not None:
        out += " " + cardinal(year, FEM)
    return out


def expand_year(n: int) -> str:
    return cardinal(n, FEM)


def _decimal_words(int_part: str, frac_part: str, gender: str) -> str:
    ip, fp = int(int_part), frac_part
    if fp == "5":
        # X.5 → "X וחצי", the dominant reading in the gold asset.
        if ip == 0:
            return "חצי"
        return cardinal(ip, gender) + " וחצי"
    if len(fp) == 2:
        # Price reading: 19.90 → "תשע עשרה תשעים".
        return cardinal(ip, FEM if ip != 1 else MASC) + " " + cardinal(int(fp), FEM)
    head = cardinal(ip, MASC) if ip == 1 else cardinal(ip, FEM)
    return head + " נקודה " + " ".join(FEM_UNITS[int(d)] for d in fp)


def _grouped_digits(groups: list[str]) -> str:
    """Phone / serial numbers: hyphen groups read digit by digit, except the
    1-800 style service numbers whose 3-digit groups are read as numbers."""
    if groups and groups[0] in {"1", "*"} and len(groups) > 1 and len(groups[1]) == 3:
        out = [spell_digits(groups[0]) if len(groups[0]) > 1 else FEM_UNITS[int(groups[0])]]
        out[0] = MASC_UNITS[int(groups[0])] if len(groups[0]) == 1 else out[0]
        for g in groups[1:]:
            out.append(cardinal(int(g), FEM))
        return " ".join(out)
    return " ".join(spell_digits(g) for g in groups)


# --------------------------------------------------------------------------
# Token-level driver
# --------------------------------------------------------------------------

_TOKEN_RE = re.compile(
    rf"^(?P<pre>[{_HEB}\"']{{0,4}})(?P<sep>-?)(?P<body>\d[\d.,:/%\-]*?)(?P<post>[{re.escape(_PUNCT_TAIL)}]*)$"
)


def _next_noun_gender(next_words: list[str]) -> tuple[str | None, str | None]:
    """(gender, noun) of the first following token that looks like a noun.
    Only the immediately-following token is consulted — a numeral in Hebrew
    binds to the noun it precedes."""
    if not next_words:
        return None, None
    w = next_words[0]
    g = noun_gender(w)
    return g, (w if g else None)


def _is_code_context(prev_words: list[str]) -> bool:
    # A cue belongs to the first numeral that follows it: stop the search at
    # the previous numeral so "קוד 500 לעומת 500 איש" reads the second 500 as
    # a number, not as a code.
    for i in range(len(prev_words) - 1, -1, -1):
        if any(c.isdigit() for c in prev_words[i]):
            prev_words = prev_words[i + 1:]
            break
    for w in prev_words[-3:]:
        base = w.strip(_PUNCT_TAIL + "-")
        if base in CODE_NOUNS or _strip_prefix(base) in CODE_NOUNS:
            return True
    return False


def _in_set(word: str, vocab: set[str]) -> bool:
    return word in vocab or _strip_prefix(word) in vocab


def _prev_base(prev_words: list[str], k: int = 1) -> str:
    if len(prev_words) < k:
        return ""
    return prev_words[-k].strip(_PUNCT_TAIL + "-")


def _month_follows(next_words: list[str]) -> bool:
    if not next_words:
        return False
    w = next_words[0].strip(_PUNCT_TAIL)
    if w in DAY_OF_MONTH_CUES:
        return True
    stripped = re.sub(rf"^[בלמה]", "", w, count=1)
    return w in MONTH_NAMES or stripped in MONTH_NAMES


def expand_integer(body: str, pre: str, prev_words: list[str], next_words: list[str]) -> str:
    """The main decision tree for a bare integer token."""
    digits = body
    n = int(digits)

    # 1. identifiers -> digit by digit
    if (len(digits) >= 5
            or (len(digits) >= 3 and _is_code_context(prev_words))
            or (len(digits) > 1 and digits[0] == "0")):
        return spell_digits(digits)

    # 2. years
    if _prev_base(prev_words) in YEAR_CUES or (len(digits) == 4 and 1500 <= n <= 2200
                                               and _prev_base(prev_words) in YEAR_CUES):
        return expand_year(n)

    # 3. day of month
    if _month_follows(next_words) and 1 <= n <= 31:
        return cardinal(n, MASC)

    # 4. ordinal: the "ה-N" construction, or a bare numeral after an ordinal noun
    prev = _prev_base(prev_words)
    prev_stripped = prev if prev in ORDINAL_NOUNS else _strip_prefix(prev)
    if pre.endswith("ה") and n <= 999:
        # "ה-N": the definite article is already in `pre` and gets re-attached
        # by the caller, so the ordinal itself is produced bare.
        g = NOUN_GENDER.get(prev_stripped) or noun_gender(prev) or MASC
        return ordinal(n, g)
    if prev_stripped in ORDINAL_NOUNS and n <= 10:
        return ordinal(n, NOUN_GENDER.get(prev_stripped, MASC))

    # 5. counted noun follows -> agree with it
    g, _noun = _next_noun_gender(next_words)
    if g is not None:
        if n == 2:
            return cardinal(2, g, construct=True)
        return cardinal(n, g)

    # 6. hour context
    if (pre in {"ב", "מ", "ל"} or prev in {"עד", "ועד"}
            or prev in HOUR_CUES or _prev_base(prev_words, 2) in HOUR_CUES):
        if 0 <= n <= 24 and not _is_code_context(prev_words):
            return _hour_word(n)

    # 7. bare numeral: absolute (feminine) series, 1 -> אחד
    return cardinal(n, MASC if n == 1 else FEM)


def expand_body(body: str, pre: str, prev_words: list[str], next_words: list[str]) -> str:
    """Expand the numeric core of a token (no prefix, no trailing punctuation)."""
    # -- percent -------------------------------------------------------
    if body.endswith("%"):
        core = body[:-1]
        # thousands separators may appear inside a percent core ("51,034%")
        if re.fullmatch(r"\d{1,3}(?:,\d{3})+", core):
            core = core.replace(",", "")
        # The source sometimes writes both the sign and the word ("10% אחוז").
        tail = "" if (next_words and next_words[0].strip(_PUNCT_TAIL) in {"אחוז", "אחוזים"}) else " אחוז"
        if "." in core:
            ip, fp = core.split(".", 1)
            return _decimal_words(ip, fp, MASC) + tail
        return cardinal(int(core), MASC) + tail

    # -- clock ---------------------------------------------------------
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", body)
    if m:
        return expand_time(int(m.group(1)), int(m.group(2)))

    # -- fraction / date with slash ------------------------------------
    m = re.fullmatch(r"(\d{1,2})/(\d{1,4})", body)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        if (a, b) in FRACTIONS:
            return FRACTIONS[(a, b)]
        if 1 <= b <= 12 and 1 <= a <= 31:
            return expand_date(a, b, None)
        return cardinal(a, FEM) + " " + cardinal(b, FEM)

    # -- phone / serial with hyphens -----------------------------------
    if "-" in body:
        groups = body.split("-")
        if all(g.isdigit() for g in groups) and len(groups) >= 2:
            if len(groups) >= 3 or any(len(g) >= 5 for g in groups):
                return _grouped_digits(groups)
            if all(len(g) <= 2 for g in groups):  # score line, e.g. 3-0
                return " ".join(cardinal(int(g), FEM) for g in groups)
            return _grouped_digits(groups)

    # -- thousands separators ------------------------------------------
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+", body):
        n = int(body.replace(",", ""))
        g, _ = _next_noun_gender(next_words)
        if n >= 1_000_000:
            head = n // 1_000_000
            rest = n % 1_000_000
            word = "מיליון" if head == 1 else cardinal(head, MASC, construct=True) + " מיליון"
            return word if rest == 0 else word + " " + cardinal(rest, g or MASC)
        return cardinal(n, g or MASC)

    # -- dates ----------------------------------------------------------
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", body)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= d <= 31 and 1 <= mo <= 12:
            return expand_date(d, mo, y)
    m = re.fullmatch(r"(\d{1,2})\.(\d{4})", body)
    if m and 1 <= int(m.group(1)) <= 12:
        return "ב" + MONTHS[int(m.group(1))] + " " + cardinal(int(m.group(2)), FEM)

    # -- one decimal point ---------------------------------------------
    m = re.fullmatch(r"(\d+)\.(\d+)", body)
    if m:
        ip_s, fp_s = m.group(1), m.group(2)
        ip, fp = int(ip_s), int(fp_s)
        clock_cue = (_prev_base(prev_words) in HOUR_CUES)
        # "ב-1.9" style: a prefixed D.M with a plausible month and no unit noun
        # after it is a date, not a decimal.
        unit_follows = bool(next_words) and noun_gender(next_words[0]) is not None
        if (not clock_cue and pre in {"ב", "ל", "ה"} and len(fp_s) <= 2
                and 1 <= fp <= 12 and 1 <= ip <= 31 and not unit_follows):
            return expand_date(ip, fp, None)
        if clock_cue and len(fp_s) == 2:
            return expand_time(ip, fp)
        g, _ = _next_noun_gender(next_words)
        return _decimal_words(ip_s, fp_s, g or FEM)

    # -- plain integer ---------------------------------------------------
    if body.isdigit():
        return expand_integer(body, pre, prev_words, next_words)

    # -- anything else: read the digits, keep separators as words --------
    return re.sub(r"\d+", lambda mm: cardinal(int(mm.group()), FEM), body)


def expand_token(token: str, prev_words: list[str] | None = None,
                 next_words: list[str] | None = None) -> str:
    """Expand a single whitespace-delimited token; returns it unchanged when it
    carries no digit."""
    prev_words = list(prev_words or [])
    next_words = list(next_words or [])
    if not any(ch.isdigit() for ch in token):
        return token
    m = _TOKEN_RE.match(token)
    if not m:
        # Fall back: expand digit runs in place.
        return re.sub(r"\d+", lambda mm: cardinal(int(mm.group()), FEM), token)
    pre, body, post = m.group("pre"), m.group("body"), m.group("post")
    try:
        words = expand_body(body, pre, prev_words, next_words)
    except (ValueError, KeyError, IndexError):
        # Unsupported numeric format: honest passthrough beats a crash. This is
        # the module's stated policy for surviving digits (see .normalize), and
        # it must hold for the shipped inference front end, which is on by
        # default (number_norm="auto") and sees arbitrary input.
        return token
    if pre:
        words = pre + words
    return words + post


_HAS_DIGIT = re.compile(r"\d")


class HebrewNumberNormalizer:
    """Sentence-level driver.  Stateless; kept as a class so callers can hold
    one instance and so future options (dialect, ordinal policy) have a home."""

    def __call__(self, text: str) -> str:
        return self.normalize(text)

    def normalize(self, text: str) -> str:
        if not _HAS_DIGIT.search(text):
            return text
        tokens = text.split()
        out: list[str] = []
        for i, tok in enumerate(tokens):
            if _HAS_DIGIT.search(tok):
                expanded = expand_token(tok, prev_words=tokens[:i], next_words=tokens[i + 1:])
                out.append(expanded)
            else:
                out.append(tok)
        result = " ".join(out)
        # A digit that survived (unsupported format) is left as-is: better an
        # honest passthrough than a wrong guess.
        return result


_DEFAULT = HebrewNumberNormalizer()


def normalize_numbers(text: str) -> str:
    """Expand every numeric expression in `text`.  No-op on digit-free text."""
    return _DEFAULT.normalize(text)


def contains_digit(text: str) -> bool:
    return bool(_HAS_DIGIT.search(text))




import sys
import warnings

#: max_position_embeddings (2048) minus CLS + SEP. Measured: 2046 OK, 2047 raises.
SAFE_CHUNK_CHARS = 2046

#: Hebrew letters alef..tav. Hebrew punctuation (geresh, gershayim, maqaf) is
#: outside this range and is legitimately passed through by the decoder.
HEBREW_LETTER_RE = re.compile(r"[א-ת]")

_SENTENCE_ENDS = ".!?;\n\r…׃"
_CLAUSE_ENDS = ",:–—"


class RawHebrewLeakError(ValueError):
    """Raw Hebrew letters survived into what should be an IPA string."""


def _split_after(text: str, terminators: str) -> list[str]:
    pieces: list[str] = []
    start = i = 0
    n = len(text)
    while i < n:
        if text[i] in terminators:
            j = i + 1
            while j < n and text[j] in terminators:
                j += 1
            while j < n and text[j].isspace():
                j += 1
            pieces.append(text[start:j])
            start = i = j
        else:
            i += 1
    if start < n:
        pieces.append(text[start:])
    return pieces


def _split_words(text: str) -> list[str]:
    pieces: list[str] = []
    start = i = 0
    n = len(text)
    while i < n:
        if text[i].isspace():
            j = i
            while j < n and text[j].isspace():
                j += 1
            pieces.append(text[start:j])
            start = i = j
        else:
            i += 1
    if start < n:
        pieces.append(text[start:])
    return pieces


def _pack(pieces: list[str], limit: int) -> list[str]:
    out: list[str] = []
    cur = ""
    for piece in pieces:
        if cur and len(cur) + len(piece) > limit:
            out.append(cur)
            cur = piece
        else:
            cur += piece
    if cur:
        out.append(cur)
    return out


def split_for_decode(text: str, limit: int = SAFE_CHUNK_CHARS,
                     warn_on_hard_cut: bool = True) -> list[str]:
    """Split into decode windows of at most `limit` characters, losslessly.

    ``"".join(split_for_decode(t)) == t``; ``len(text) <= limit`` returns
    ``[text]`` unchanged.
    """
    if limit <= 0:
        raise ValueError(f"limit must be positive, got {limit}")
    if len(text) <= limit:
        return [text]

    out: list[str] = []
    for sent_chunk in _pack(_split_after(text, _SENTENCE_ENDS), limit):
        if len(sent_chunk) <= limit:
            out.append(sent_chunk)
            continue
        for clause_chunk in _pack(_split_after(sent_chunk, _CLAUSE_ENDS), limit):
            if len(clause_chunk) <= limit:
                out.append(clause_chunk)
                continue
            for word_chunk in _pack(_split_words(clause_chunk), limit):
                if len(word_chunk) <= limit:
                    out.append(word_chunk)
                    continue
                if warn_on_hard_cut:
                    warnings.warn(
                        f"[long-input] a {len(word_chunk)}-character run with no "
                        f"whitespace exceeds the {limit}-character decode window; "
                        f"cutting it mid-token.",
                        RuntimeWarning, stacklevel=2,
                    )
                out.extend(word_chunk[i:i + limit]
                           for i in range(0, len(word_chunk), limit))

    assert "".join(out) == text, "split_for_decode is not lossless"
    return out


def check_no_raw_hebrew(output: str, text: str, mode: str = "warn",
                        where: str = "phonemize") -> str:
    """Fail loudly when raw Hebrew letters survive into an IPA string."""
    if mode == "ignore":
        return output
    leaked = HEBREW_LETTER_RE.findall(output)
    if not leaked:
        return output
    msg = (
        f"[{where}] RAW HEBREW IN OUTPUT: {len(leaked)} Hebrew letter(s) "
        f"survived into what should be an IPA string — the tail of the "
        f"input was never transcribed. input={len(text)} chars, "
        f"output={len(output)} chars."
    )
    if mode == "raise":
        raise RawHebrewLeakError(msg)
    print(f"WARNING: {msg}", file=sys.stderr)
    return output








ALEF_ORD = ord("א")
TAF_ORD = ord("ת")
STRESS_MARK = "ˈ"
ORTHOGRAPHIC_MARKERS = ("'", '"')
NEG = -1e30


def _log_softmax(x: np.ndarray, axis: int = -1) -> np.ndarray:
    x = x - x.max(axis=axis, keepdims=True)
    return x - np.log(np.exp(x).sum(axis=axis, keepdims=True))


def _softmax(x: np.ndarray, axis: int = -1) -> np.ndarray:
    e = np.exp(x - x.max(axis=axis, keepdims=True))
    return e / e.sum(axis=axis, keepdims=True)


def _onehot(idx: np.ndarray, n: int) -> np.ndarray:
    out = np.zeros((idx.shape[0], n), dtype=np.float32)
    out[np.arange(idx.shape[0]), idx] = 1.0
    return out


def _is_hebrew(char: str) -> bool:
    return ALEF_ORD <= ord(char) <= TAF_ORD


def normalize_graphemes(text: str) -> str:
    text = re.sub(r"[׳'`´]", "'", text)
    text = re.sub(r'[״""]', '"', text)
    return text


# ==========================================================================
# THE ALIGNER, AND THE FORCE-ONLY LEXICON
# --------------------------------------------------------------------------
# The force lexicon is off unless `lexicon=` is passed; the aligner validates
# its entries at load time.
# ==========================================================================

#: punctuation stripped off an IPA token before comparing it to a replacement.
PUNCT_STRIP = ".,?!:;\"'()-—…«»"

_IPA_ASCII_FIXUPS = {"g": "ɡ", "x": "χ", "r": "ʁ"}


def normalize_ipa(text: str) -> str:
    """ASCII stand-ins to canonical IPA."""
    for old, new in _IPA_ASCII_FIXUPS.items():
        text = text.replace(old, new)
    return text


# --- the aligner -----------------------------------------------------------
ALIGN_LETTER_CONSONANTS: dict[str, tuple[str, ...]] = {
    "א": ("ʔ", ""), "ב": ("b", "v"), "ג": ("ɡ", "dʒ"), "ד": ("d",),
    "ה": ("h", ""), "ו": ("v", "w", ""), "ז": ("z", "ʒ"), "ח": ("χ",),
    "ט": ("t",), "י": ("j", ""), "כ": ("k", "χ"), "ך": ("k", "χ"),
    "ל": ("l", ""), "מ": ("m",), "ם": ("m",), "נ": ("n",), "ן": ("n",),
    "ס": ("s",), "ע": ("ʔ", ""), "פ": ("p", "f"), "ף": ("p", "f"),
    "צ": ("ts", "tʃ"), "ץ": ("ts", "tʃ"), "ק": ("k",), "ר": ("ʁ",),
    "ש": ("ʃ", "s", ""), "ת": ("t",),
}
ALIGN_VOWELS = ("a", "e", "i", "o", "u")
ALIGN_SPECIAL_CHARS = ("'", '"')
FURTIVE_PATAH_LETTER = "ח"
FINAL_HE_LETTER = "ה"
_GERESH = "'"


def _ctx_free(w: str, i: int) -> bool:
    return True


def _ctx_geresh_after(w: str, i: int) -> bool:
    return i + 1 < len(w) and w[i + 1] == _GERESH


def _ctx_dalet_gimel_geresh(w: str, i: int) -> bool:
    return i + 2 < len(w) and w[i + 1] == "ג" and w[i + 2] == _GERESH


def _ctx_final_vav_after_alef(w: str, i: int) -> bool:
    if i == 0 or w[i - 1] != "א":
        return False
    return all(c in ALIGN_SPECIAL_CHARS for c in w[i + 1:])


#: optional extra aligner cells (letter, extra consonant, predicate, name).
#: OFF by default; `align_cells=()` is the standard aligner.
EXTRA_CELLS: tuple[tuple[str, str, object, str], ...] = (
    ("ס", "z", _ctx_free, "samz"),
    ("ת", "s", _ctx_geresh_after, "tafs"),
    ("ד", "", _ctx_dalet_gimel_geresh, "daled0"),
    ("ו", "j", _ctx_final_vav_after_alef, "vavj"),
)
EXTRA_BY_NAME = {c[3]: c for c in EXTRA_CELLS}


def resolve_align_cells(spec) -> tuple:
    """`()`/None -> standard; "extended" -> all four cells; or an iterable of names."""
    if not spec:
        return ()
    if isinstance(spec, str):
        spec = EXTRA_BY_NAME.keys() if spec.lower() in ("extended", "w4") else [
            s for s in re.split(r"[,\s]+", spec) if s
        ]
    out = []
    for name in spec:
        if isinstance(name, tuple):
            out.append(name)
        elif name in EXTRA_BY_NAME:
            out.append(EXTRA_BY_NAME[name])
        else:
            raise ValueError(f"unknown aligner cell {name!r}; known: {sorted(EXTRA_BY_NAME)}")
    return tuple(out)


def align_word(heb_word: str, ipa_word: str, cells: tuple = ()) -> list[tuple[str, str]] | None:
    """DP alignment of a Hebrew surface to an IPA string, or None if illegal.

    `cells=()` is the standard aligner; a non-empty `cells` widens it.
    """
    if not ipa_word or ipa_word.count(STRESS_MARK) > 1:
        return None

    extra: dict[str, list] = {}
    for letter, cons, pred, *_ in cells:
        extra.setdefault(letter, []).append((cons, pred))

    from functools import lru_cache

    @lru_cache(maxsize=None)
    def search(h_idx: int, i_idx: int):
        if h_idx == len(heb_word) and i_idx == len(ipa_word):
            return ()
        if h_idx == len(heb_word):
            return None
        char = heb_word[h_idx]
        if char in ALIGN_SPECIAL_CHARS:
            res = search(h_idx + 1, i_idx)
            if res is not None:
                return ((char, ""),) + res
            return None
        if char not in ALIGN_LETTER_CONSONANTS:
            return None
        allowed_cons = list(ALIGN_LETTER_CONSONANTS[char])
        for cons, pred in extra.get(char, ()):
            if cons not in allowed_cons and pred(heb_word, h_idx):
                allowed_cons.append(cons)
        rest_ipa = ipa_word[i_idx:]
        is_final_he = (
            char == FINAL_HE_LETTER
            and h_idx > 0
            and all(c in ALIGN_SPECIAL_CHARS for c in heb_word[h_idx + 1:])
        )
        for cons in allowed_cons:
            if cons and not rest_ipa.startswith(cons):
                continue
            c_len = len(cons)
            for has_stress in (True, False):
                if has_stress and is_final_he:
                    continue
                s_len = 0
                if has_stress:
                    if (c_len < len(rest_ipa)) and rest_ipa[c_len] == STRESS_MARK:
                        s_len = 1
                    else:
                        continue
                for v in (*ALIGN_VOWELS, ""):
                    if has_stress and not v:
                        continue
                    if v and is_final_he and not cons:
                        continue
                    v_start = c_len + s_len
                    if v and rest_ipa[v_start:].startswith(v):
                        v_len = len(v)
                    elif not v:
                        v_len = 0
                    else:
                        continue
                    total_step = v_start + v_len
                    res = search(h_idx + 1, i_idx + total_step)
                    if res is not None:
                        return ((char, rest_ipa[:total_step]),) + res
        if char == FURTIVE_PATAH_LETTER:
            for cons in allowed_cons:
                if not cons:
                    continue
                for has_stress in (True, False):
                    prefix = STRESS_MARK + "a" if has_stress else "a"
                    if rest_ipa.startswith(prefix + cons):
                        step = len(prefix) + len(cons)
                        res = search(h_idx + 1, i_idx + step)
                        if res is not None:
                            return ((char, rest_ipa[:step]),) + res
        return None

    result = search(0, 0)
    return list(result) if result is not None else None


# ==========================================================================
# THE FORCE-ONLY RUNTIME LEXICON
# ==========================================================================

class LexiconEntryError(ValueError):
    """One or more force-lexicon entries failed alignment validation."""


#: characters stripped from the ENDS of a Hebrew token when looking the token up.
#: Deliberately excludes `'` `"` `-`: those are part of the surface, and are
#: exactly the keys the candidate store cannot hold.
LEX_EDGE_STRIP = ".,?!:;()[]{}…«»־–—"


class ForceLexicon:
    """A user-supplied `surface -> IPA` map that ALWAYS wins where it matches.

    It is keyed on the RAW surface **including separators** (gershayim, geresh,
    hyphen), normalized with this module's `normalize_graphemes`.

    Every entry is validated with `align_word` at load time. Entries that fail
    are collected and reported; by default the constructor raises with the full
    list. `on_invalid="report"` keeps them out of the map and exposes them on
    `.rejected` instead — nothing is ever silently dropped.
    """

    def __init__(self, source, align_cells: tuple = (), on_invalid: str = "raise") -> None:
        if on_invalid not in ("raise", "report"):
            raise ValueError("on_invalid must be 'raise' or 'report'")
        pairs = self._read(source)
        self.entries: dict[str, str] = {}
        self.rejected: list[tuple[str, str, str]] = []   # (surface, ipa, reason)
        for raw_surface, raw_ipa in pairs:
            surface = normalize_graphemes(unicodedata.normalize("NFD", raw_surface)).strip()
            ipa = normalize_ipa(raw_ipa.strip())
            if not surface or not ipa:
                self.rejected.append((raw_surface, raw_ipa, "empty surface or IPA"))
                continue
            reason = self._validate(surface, ipa, align_cells)
            if reason is not None:
                self.rejected.append((raw_surface, raw_ipa, reason))
                continue
            self.entries[surface] = ipa
        if self.rejected and on_invalid == "raise":
            lines = "\n".join(f"  {s!r} -> {i!r}: {why}" for s, i, why in self.rejected)
            raise LexiconEntryError(
                f"{len(self.rejected)} force-lexicon entr"
                f"{'y' if len(self.rejected) == 1 else 'ies'} failed validation "
                f"(pass on_invalid='report' to collect instead of raising):\n{lines}"
            )

    # -- loading ------------------------------------------------------------
    @staticmethod
    def _read(source) -> list[tuple[str, str]]:
        if isinstance(source, dict):
            return list(source.items())
        pairs = []
        with open(source, encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, 1):
                line = line.rstrip("\n").rstrip("\r")
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) < 2:
                    raise LexiconEntryError(
                        f"{source}:{lineno}: expected 'surface<TAB>IPA', got {line!r}")
                pairs.append((parts[0], parts[1]))
        return pairs

    # -- validation ---------------------------------------------------------
    @staticmethod
    def _validate(surface: str, ipa: str, align_cells: tuple) -> str | None:
        """None when the entry aligns; otherwise the reason it does not."""
        if align_word(surface, ipa, align_cells) is not None:
            return None
        if "-" in surface:
            # A hyphen is a real key character but the aligner has no
            # rule for it: validate the compound segment by segment, which
            # requires the IPA to carry the same number of separators.
            hs = surface.split("-")
            ps = re.split(r"[-\s]", ipa)
            if len(hs) != len(ps):
                return (f"hyphenated surface has {len(hs)} segments but the IPA has "
                        f"{len(ps)} — split the IPA on '-' or a space to validate it")
            for h, p in zip(hs, ps):
                if align_word(h, p, align_cells) is None:
                    return f"segment {h!r} does not align to {p!r}"
            return None
        if any(ch not in ALIGN_LETTER_CONSONANTS and ch not in ALIGN_SPECIAL_CHARS
               for ch in surface):
            bad = "".join(sorted({ch for ch in surface
                                  if ch not in ALIGN_LETTER_CONSONANTS
                                  and ch not in ALIGN_SPECIAL_CHARS}))
            return f"surface contains character(s) the aligner has no rule for: {bad!r}"
        return "IPA does not align to the surface under align_word"

    # -- lookup -------------------------------------------------------------
    def lookup(self, token: str) -> str | None:
        """Match the raw whitespace-delimited token, then the token with edge
        punctuation stripped. Separators inside the surface are preserved."""
        if token in self.entries:
            return self.entries[token]
        stripped = token.strip(LEX_EDGE_STRIP)
        if stripped and stripped in self.entries:
            return self.entries[stripped]
        return None

    def __len__(self) -> int:
        return len(self.entries)

    def __contains__(self, token: str) -> bool:
        return self.lookup(token) is not None


def apply_force_lexicon(text: str, ipa: str, lex: "ForceLexicon") -> tuple[str, list[dict]]:
    """Overwrite every output word whose Hebrew token is in `lex`.

    Word alignment is positional (`re.finditer(r"\\S+", ...)` on the Hebrew vs
    `.split()` on the IPA), the same correspondence `apply_gate` uses; if the two
    counts disagree the override is skipped for that string rather than guessed.
    Leading/trailing IPA punctuation on the replaced token is preserved.
    """
    heb_tokens = [m.group() for m in re.finditer(r"\S+", text)]
    words = ipa.split()
    forced: list[dict] = []
    if len(heb_tokens) != len(words):
        return ipa, forced
    for wi, tok_heb in enumerate(heb_tokens):
        repl = lex.lookup(tok_heb)
        if repl is None:
            continue
        tok = words[wi]
        lead = len(tok) - len(tok.lstrip(PUNCT_STRIP))
        trail = len(tok) - len(tok.rstrip(PUNCT_STRIP))
        core = tok[lead: len(tok) - trail] if trail else tok[lead:]
        if core == repl:
            continue
        words[wi] = tok[:lead] + repl + (tok[len(tok) - trail:] if trail else "")
        forced.append({"wi": wi, "surface": tok_heb, "from": core, "to": repl})
    return " ".join(words), forced



class G2P:
    def __init__(self, model_path: str, exact_map: bool = True,
                 chunk_chars: int | None = SAFE_CHUNK_CHARS,
                 align_cells=(),
                 lexicon=None,
                 on_invalid_lexicon: str = "raise",
                 sess_options: ort.SessionOptions | None = None) -> None:
        # `chunk_chars` is the long-input decode window. The default 2,046 is the
        # encoder's hard wall (2,048 positions - CLS/SEP); None disables windowing
        # and lets onnxruntime raise past the wall.
        #   align_cells        : () standard (default), or "extended" -- widens the
        #                        aligner used to validate `lexicon` entries.
        #   lexicon            : dict or TSV path, force-only override
        self._chunk_chars = chunk_chars
        self._session = ort.InferenceSession(
            model_path, sess_options=sess_options, providers=['CPUExecutionProvider']
        )
        meta = self._session.get_modelmeta().custom_metadata_map
        self._vocab: dict[str, int] = json.loads(meta["vocab"])
        self._consonant_vocab: dict[int, str] = {int(k): v for k, v in json.loads(meta["consonant_vocab"]).items()}
        self._vowel_vocab: dict[int, str] = {int(k): v for k, v in json.loads(meta["vowel_vocab"]).items()}
        self._cls_id = int(meta["cls_token_id"])
        self._sep_id = int(meta["sep_token_id"])
        self._letter_constraints: dict[str, list[int]] = {
            k: v for k, v in json.loads(meta["letter_consonant_constraints"]).items()
        }
        self._geresh_map: dict[str, str] = json.loads(meta.get("geresh_map", "{}"))
        # Models exported with --gender-inputs expose FiLM speaker conditioning.
        # Older 2-input models don't; phonemize() then ignores the arguments.
        input_names = {i.name for i in self._session.get_inputs()}
        self.supports_gender = {"speaker", "target_speaker"} <= input_names

        # Exact structured-cascade MAP decode. Needs the conditioning column
        # blocks of the cascade heads, which models exported before this feature
        # don't carry; those fall back to greedy argmax + margin stress.
        cond_keys = ("vowel_cond_consonant", "stress_cond_consonant", "stress_cond_vowel")
        self.supports_exact_map = all(k in meta for k in cond_keys)
        self.exact_map_default = exact_map and self.supports_exact_map
        if self.supports_exact_map:
            # [C, V], [C, S], [V, S]
            self._wv_c = np.asarray(json.loads(meta["vowel_cond_consonant"]), dtype=np.float32)
            self._ws_c = np.asarray(json.loads(meta["stress_cond_consonant"]), dtype=np.float32)
            self._ws_v = np.asarray(json.loads(meta["stress_cond_vowel"]), dtype=np.float32)
            self._cond_softmax = meta.get("cascade_cond", "softmax") == "softmax"
            n_cons = self._wv_c.shape[0]
            # [letter, consonant] True = this consonant class is illegal here.
            self._forbidden = np.ones((TAF_ORD - ALEF_ORD + 1, n_cons), dtype=bool)
            for letter, allowed in self._letter_constraints.items():
                self._forbidden[ord(letter) - ALEF_ORD, list(allowed)] = False

        self._align_cells = resolve_align_cells(align_cells)
        self.last_forced: list = []
        self._lexicon = None
        if lexicon is not None:
            self._lexicon = ForceLexicon(lexicon, align_cells=self._align_cells,
                                         on_invalid=on_invalid_lexicon)



    def _tokenize(self, text: str) -> tuple[list[int], list[int], list[tuple[int, int]]]:
        """Tokenize character by character, return ids, mask, and offset mapping."""
        normalized = unicodedata.normalize("NFD", text)
        unk_id = self._vocab.get("[UNK]", 0)
        ids = [self._cls_id]
        offsets = [(0, 0)]  # CLS
        for i, c in enumerate(normalized):
            ids.append(self._vocab.get(c, unk_id))
            offsets.append((i, i + 1))
        ids.append(self._sep_id)
        offsets.append((0, 0))  # SEP
        mask = [1] * len(ids)
        return ids, mask, offsets

    def _best_stress_per_word(
        self,
        offsets: list[tuple[int, int]],
        text: str,
        stress_logits: np.ndarray,
        vowel_preds: np.ndarray,
    ) -> set[int]:
        word_spans = [(m.start(), m.end()) for m in re.finditer(r"\S+", text)]
        words: dict[int, list[int]] = {i: [] for i in range(len(word_spans))}
        for tok_idx, (start, end) in enumerate(offsets):
            if end - start != 1:
                continue
            for word_idx, (ws, we) in enumerate(word_spans):
                if ws <= start < we:
                    words[word_idx].append(tok_idx)
                    break
        stressed: set[int] = set()
        for toks in words.values():
            if not toks:
                continue
            # Stress must sit with a vowel (CˈV); never emit trailing ˈ.
            vowel_toks = [
                t for t in toks
                if self._vowel_vocab.get(int(vowel_preds[t]), "∅") != "∅"
            ]
            if not vowel_toks:
                continue
            # Margin (yes − no), not the raw yes-logit: raw logits differ in scale
            # across tokens.
            stressed.add(max(vowel_toks, key=lambda t: stress_logits[t, 1] - stress_logits[t, 0]))
        return stressed

    def _exact_map(
        self,
        offsets: list[tuple[int, int]],
        text: str,
        consonant_logits: np.ndarray,
        vowel_logits: np.ndarray,
        stress_logits: np.ndarray,
    ):
        """Closed-form MAP over the joint cascade energy.

            E(c, v, s) = log P(c) + log P(v | c) + log P(s | c, v)

        The graph emits vowel/stress logits conditioned on the model's own
        upstream softmax; subtracting that conditioning back out recovers the
        unconditioned head logits, after which conditioning on ANY (c, v) is an
        exact column addition. No early argmax anywhere, so the one-stress-per-
        word constraint is free to flip both the vowel and the consonant.
        """
        cond_c = _softmax(consonant_logits) if self._cond_softmax else _onehot(
            consonant_logits.argmax(-1), consonant_logits.shape[-1]
        )
        base_v = vowel_logits - cond_c @ self._wv_c              # [S, V]
        cond_v = _softmax(vowel_logits) if self._cond_softmax else _onehot(
            vowel_logits.argmax(-1), vowel_logits.shape[-1]
        )
        base_s = stress_logits - cond_c @ self._ws_c - cond_v @ self._ws_v  # [S, 2]

        logc = _log_softmax(consonant_logits)                    # [S, C]
        logv = _log_softmax(base_v[:, None, :] + self._wv_c[None, :, :])  # [S, C, V]
        logs = _log_softmax(
            base_s[:, None, None, :]
            + self._ws_c[None, :, None, :]
            + self._ws_v[None, None, :, :]
        )                                                        # [S, C, V, 2]
        E = logc[:, :, None, None] + logv[:, :, :, None] + logs  # [S, C, V, 2]

        # Per-letter consonant legality, and "stress needs a vowel".
        for t, (start, end) in enumerate(offsets):
            if end - start == 1 and _is_hebrew(text[start:end]):
                E[t, self._forbidden[ord(text[start]) - ALEF_ORD]] = NEG
        E[:, :, 0, 1] = NEG

        S, C, V = E.shape[:3]
        flat_u = E[:, :, :, 0].reshape(S, C * V)
        flat_s = E[:, :, :, 1].reshape(S, C * V)
        arg_u, arg_s = flat_u.argmax(-1), flat_s.argmax(-1)
        best_u = flat_u[np.arange(S), arg_u]
        best_s = flat_s[np.arange(S), arg_s]
        gain = best_s - best_u

        char_tok = {
            start: t
            for t, (start, end) in enumerate(offsets)
            if end - start == 1 and _is_hebrew(text[start:end])
        }
        stressed: set[int] = set()
        for m in re.finditer(r"\S+", text):
            toks = [char_tok[i] for i in range(m.start(), m.end()) if i in char_tok]
            cands = [t for t in toks if best_s[t] > NEG / 2]
            if cands:
                stressed.add(max(cands, key=lambda t: gain[t]))

        flat = np.where(np.isin(np.arange(S), list(stressed)), arg_s, arg_u)
        return flat // V, flat % V, stressed

    def phonemize(
        self,
        text: str,
        speaker: int = 0,
        target_speaker: int = 0,
        exact_map: bool | None = None,
        on_hebrew_leak: str = "warn",
        number_norm: str = "auto",
    ) -> str:
        """Convert unvocalized Hebrew text to IPA.

        Inputs longer than `chunk_chars` (default 2,046 — the encoder's
        2,048-position table minus CLS/SEP, measured) are split on sentence, then
        comma, then word boundaries and decoded window by window. Inputs at or
        below it are byte-for-byte unchanged from the pre-wrapper. A
        `[א-ת]`-in-output backstop then reports (default) or raises on any raw
        Hebrew that survives into the IPA string.
        """
        if number_norm == "auto" and contains_digit(text):
            # Hebrew number front end: digits never appear
            # in training text, so a digit reaching the model is guaranteed-wrong
            # output (and mis-aligns the word after it). Runs BEFORE windowing —
            # the expander lengthens text (up to ~3.9x on digit-dense input).
            text = normalize_numbers(text)
        text = normalize_graphemes(text)
        normalized = unicodedata.normalize("NFD", text)
        windows = (split_for_decode(normalized, limit=self._chunk_chars)
                   if self._chunk_chars else [normalized])
        # The windows are contiguous substrings, so concatenating their outputs
        # preserves the original separators by construction.
        result = "".join(
            self._phonemize_window(w, speaker, target_speaker, exact_map)
            for w in windows
        )
        return check_no_raw_hebrew(result, text, mode=on_hebrew_leak,
                                   where="renikud_onnx.G2P.phonemize")

    def _phonemize_window(
        self,
        normalized: str,
        speaker: int = 0,
        target_speaker: int = 0,
        exact_map: bool | None = None,
    ) -> str:
        """One session run + decode over an already normalized/NFD window."""
        ids, mask, offsets = self._tokenize(normalized)

        feeds = {
            "input_ids": np.array([ids], dtype=np.int64),
            "attention_mask": np.array([mask], dtype=np.int64),
        }
        if self.supports_gender:
            feeds["speaker"] = np.array([speaker], dtype=np.int64)
            feeds["target_speaker"] = np.array([target_speaker], dtype=np.int64)

        consonant_logits, vowel_logits, stress_logits = self._session.run(
            ["consonant_logits", "vowel_logits", "stress_logits"],
            feeds,
        )
        # logits shape: [1, seq_len, num_classes]
        use_exact = self.exact_map_default if exact_map is None else exact_map
        if use_exact and not self.supports_exact_map:
            raise ValueError(
                "this model was exported without the cascade conditioning metadata; "
                "re-export it, or pass exact_map=False for the greedy decode"
            )
        if use_exact:
            consonant_preds, vowel_preds, stressed_positions = self._exact_map(
                offsets,
                normalized,
                consonant_logits[0].astype(np.float32),
                vowel_logits[0].astype(np.float32),
                stress_logits[0].astype(np.float32),
            )
        else:
            consonant_preds = consonant_logits[0].argmax(axis=-1)
            vowel_preds = vowel_logits[0].argmax(axis=-1)
            stressed_positions = self._best_stress_per_word(
                offsets, normalized, stress_logits[0], vowel_preds
            )

        result = []
        prev_end = 0

        for tok_idx, (start, end) in enumerate(offsets):
            if end - start != 1:
                # CLS, SEP — skip
                if end > start:
                    prev_end = end
                continue

            # Pass through any characters skipped by the tokenizer
            if start > prev_end:
                result.append(normalized[prev_end:start])

            char = normalized[start:end]
            prev_end = end

            if not _is_hebrew(char):
                if char in ORTHOGRAPHIC_MARKERS:
                    pass
                else:
                    result.append(char)
                continue

            cid = int(consonant_preds[tok_idx])
            allowed = self._letter_constraints.get(char)
            if allowed is not None and cid not in allowed:
                cid = max(allowed, key=lambda x: consonant_logits[0][tok_idx, x])
            consonant = self._consonant_vocab.get(cid, "∅")

            # Geresh rule: if next char is apostrophe, force geresh consonant variant
            if char in self._geresh_map and end < len(normalized) and normalized[end] == "'":
                consonant = self._geresh_map[char]

            vowel = self._vowel_vocab.get(int(vowel_preds[tok_idx]), "∅")
            stress = tok_idx in stressed_positions

            # Assemble IPA chunk: [consonant][ˈ][vowel]
            # Exception: word-final ח with vowel a — furtive patah flips to [ˈ]aχ
            word_final = end >= len(normalized) or not normalized[end].isalpha()
            chunk = ""
            if char == "ח" and word_final and vowel == "a":
                if stress:
                    chunk += STRESS_MARK
                chunk += "aχ"
            else:
                if consonant != "∅":
                    chunk += consonant
                if stress and vowel != "∅":
                    chunk += STRESS_MARK
                if vowel != "∅":
                    chunk += vowel
            result.append(chunk)

        if prev_end < len(normalized):
            result.append(normalized[prev_end:])

        out_str = "".join(result)

        # ---- force-lexicon post-pass (no-op unless a lexicon was passed) ----
        # Operates on whitespace-delimited words, normalizing runs of inter-word
        # whitespace to single spaces. Leading/trailing whitespace of the window
        # is preserved so that concatenating windows stays lossless; the
        # reference texts carry none, so a single-window decode is bit-identical
        # to the reference.
        if self._lexicon is not None:
            lead_ws = out_str[:len(out_str) - len(out_str.lstrip())]
            trail_ws = out_str[len(out_str.rstrip()):]
            body = out_str.strip()
            body, self.last_forced = apply_force_lexicon(
                normalized.strip(), body, self._lexicon)
            out_str = lead_ws + body + trail_ws

        return out_str
