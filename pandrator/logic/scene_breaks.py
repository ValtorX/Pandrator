"""Recognize a heading-style line, such as "Saturday Afternoon — Anna", and count its words."""

from __future__ import annotations

import regex

# The longest heading-style line, in words.
HEADING_MAX_WORDS = 12

# CJK dialogue opens with a corner bracket, horizontal or vertical.
_CJK_OPENING_QUOTES = "「『﹁﹃"
_CJK_QUOTES = _CJK_OPENING_QUOTES + "」』﹂﹄"
_OPENING_QUOTES = frozenset("\"'“”‘’«»„‚‹›" + _CJK_OPENING_QUOTES)
_DOUBLE_QUOTES = frozenset("\"“”«»„" + _CJK_QUOTES)
# A line opening with a dash is dialogue or a list item, not a heading.
_DIALOGUE_DASHES = ("—", "–", "-", "\u2015", "\u2012")
# Sentence marks of other scripts count as their Latin counterparts do: the CJK
# and full-width stops, the Greek question mark, the Devanagari dandas, the
# Burmese, Tibetan and Khmer stops, and the Arabic, Urdu, Armenian and Ethiopic ones.
_OTHER_SCRIPT_STOPS = "。！？｡．‥⋯﹒﹖﹗；：\u037e।॥။།។؟۔։።"
_INNER_STOPS = frozenset(".!?;:…" + _OTHER_SCRIPT_STOPS)
_TERMINAL_PUNCTUATION = frozenset(".!?;:…,-–—，、،‽‼⁇፧" + _OTHER_SCRIPT_STOPS)
# The full stop a heading may end with: Latin, CJK, full-width or Devanagari.
_HEADING_FULL_STOPS = frozenset(".。．।")
# A word may end in a combining vowel sign, as in Devanagari. The group is the first
# letter after the dash.
_SPACED_DASH = regex.compile(r"[\w\p{M}]\s+[—–]\s+(\w)")
# Thai and Lao end a sentence with no mark, so a line in them without one is not
# told from prose by its punctuation; only a spaced dash makes it a heading.
_UNMARKED_SENTENCE_SCRIPT = regex.compile(r"[\p{Thai}\p{Lao}]")
# Scripts whose everyday letters Unicode files as lowercase although the script is written
# without case: Georgian Mkhedruli (its Mtavruli capitals are display forms).
_CASELESS_IN_USE = regex.compile(r"\p{Georgian}")
# Scripts written without spaces between words. Han, Hiragana and Katakana count by
# character; the others by grapheme cluster, because their characters include vowel and
# tone marks that are not words of their own. Only a cluster that starts with a letter or
# mark counts: their digits and punctuation count like any other run, so a number is one
# word and a closing mark is none.
_UNSPACED_WORD_UNIT = regex.compile(
    r"[\p{Han}\p{Hiragana}\p{Katakana}]"
    r"|(?=[\p{Thai}\p{Lao}\p{Khmer}\p{Myanmar}\p{Tibetan}\p{Yi}\p{Tai_Tham}"
    r"\p{New_Tai_Lue}\p{Javanese}\p{Balinese}])(?=[\p{L}\p{M}])\X"
)


def _normalized(text: str) -> str:
    return " ".join(str(text or "").split())


def word_count(text: str) -> int:
    """Words in a line or paragraph, counting unspaced scripts by character or grapheme cluster."""

    others = (
        run
        for run in _UNSPACED_WORD_UNIT.sub(" ", text).split()
        if any(character.isalnum() for character in run)
    )
    return len(_UNSPACED_WORD_UNIT.findall(text)) + sum(1 for _ in others)


def _dash_joins_names(line: str) -> bool:
    """Whether the line has a spaced dash and no word after a spaced dash starts in lowercase.

    In a heading the part after the dash names a person, place or title ("Saturday
    Afternoon — Anna"); in a sentence a spaced dash continues the clause ("He waited — and
    waited"). Scripts without lowercase letters keep the dash as the mark of a heading.
    """

    matches = list(_SPACED_DASH.finditer(line, overlapped=True))
    return bool(matches) and not any(
        match.group(1).islower() and not _CASELESS_IN_USE.match(match.group(1))
        for match in matches
    )


def is_scene_heading_line(text: str) -> bool:
    """Whether a line reads as a scene heading such as "Saturday Afternoon — Anna".

    Not dialogue (no opening quote or dash, no double quote), at most twelve words, no
    sentence punctuation inside once one trailing full stop (``.``, ``。``, ``．`` or
    ``।``) is removed, and either a spaced dash between two words, none of the words
    right after a spaced dash starting in lowercase, or no terminal punctuation at all.
    """

    line = _normalized(text)
    if (
        not line
        or line[0] in _OPENING_QUOTES
        or line.startswith(_DIALOGUE_DASHES)
        or any(c in _DOUBLE_QUOTES for c in line)
    ):
        return False
    core = line[:-1].rstrip() if line[-1] in _HEADING_FULL_STOPS else line
    if not 1 <= word_count(core) <= HEADING_MAX_WORDS:
        return False
    if any(character in _INNER_STOPS for character in core):
        return False
    if _dash_joins_names(core):
        return True
    return line[-1] not in _TERMINAL_PUNCTUATION and not _UNMARKED_SENTENCE_SCRIPT.search(line)
