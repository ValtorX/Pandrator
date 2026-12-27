"""Find scene breaks in a book's rows: separator lines and heading-style lines.

A scene opens at a separator row (a line of ornament characters such as
``* * *``) or at a heading-style row (a short line such as
"Saturday Afternoon — Anna"). The block before the opening carries the
scene break; a heading-style row also carries the scene heading mark. A
separator row itself carries no mark.

The rule is pure: it reads only each row's kind and text, so preparation and
an already voiced book judge a row the same way.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Literal

import regex

# The two marks a block can carry in its speech plan.
SCENE_BREAK_AFTER = "scene_break_after"
SCENE_HEADING = "scene_heading"
SCENE_MARK_KEYS = (SCENE_BREAK_AFTER, SCENE_HEADING)

SEPARATOR_CHARACTERS = frozenset("*#~⁂•·-–—_=")
# A line of only one of these characters is a dash or an underline, not an ornament.
_NOT_ALONE_SEPARATORS = frozenset("-–—_=")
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

SkipReason = Literal["first_block", "after_chapter_title", "after_scene_heading"]
OpeningKind = Literal["heading", "separator"]


@dataclass(frozen=True, slots=True)
class SceneRow:
    """What the rule reads of a row: its id, place, kind and text."""

    id: str
    ordinal: int
    node_kind: str
    text: str


@dataclass(frozen=True, slots=True)
class SceneBreak:
    """A block that ends a scene, and the row that opens the next one."""

    row: SceneRow
    opening: SceneRow
    opening_kind: OpeningKind


@dataclass(frozen=True, slots=True)
class SkippedOpening:
    """An opening whose break is not marked, and why."""

    opening: SceneRow
    opening_kind: OpeningKind
    reason: SkipReason


@dataclass(frozen=True, slots=True)
class SceneBreakDetection:
    headings: tuple[SceneRow, ...]
    breaks: tuple[SceneBreak, ...]
    separators: tuple[SceneRow, ...]
    skipped: tuple[SkippedOpening, ...]

    def marks(self) -> list[tuple[str, str]]:
        """Every mark the detection sets, as (block id, mark key), in row order."""

        marks = [(item.id, SCENE_HEADING, item.ordinal) for item in self.headings]
        marks += [(item.row.id, SCENE_BREAK_AFTER, item.row.ordinal) for item in self.breaks]
        return [(block_id, key) for block_id, key, _ordinal in sorted(
            marks, key=lambda mark: (mark[2], mark[1])
        )]

    def mark_openings(self) -> dict[tuple[str, str], str]:
        """The opening row each mark is for, by (block id, mark key).

        A heading mark belongs to its own row; a break mark to the opening it precedes.
        """

        openings = {(item.id, SCENE_HEADING): item.id for item in self.headings}
        openings.update(
            {(item.row.id, SCENE_BREAK_AFTER): item.opening.id for item in self.breaks}
        )
        return openings

    def opening_ids(self) -> frozenset[str]:
        """Every opening row the rule found: headings, separators and skipped openings."""

        return frozenset(
            {
                *(item.id for item in self.headings),
                *(item.id for item in self.separators),
                *(item.opening.id for item in self.skipped),
            }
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


def is_separator_line(text: str) -> bool:
    """Whether a line holds only ornament characters and spaces, with an optional full stop.

    A line of one dash, underscore or equals sign (``-``, ``–``, ``—``, ``_``, ``=``) is
    not an ornament; ``---`` and ``#`` are.
    """

    line = _normalized(text)
    if line and line[-1] in _HEADING_FULL_STOPS:
        line = line[:-1].rstrip()
    if not line or not all(
        character in SEPARATOR_CHARACTERS or character == " " for character in line
    ):
        return False
    marks = line.replace(" ", "")
    return not (len(marks) == 1 and marks in _NOT_ALONE_SEPARATORS)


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


def break_blocks(
    rows: Iterable[SceneRow], is_separator: Callable[[SceneRow], bool]
) -> Iterator[tuple[SceneRow, SceneRow | None]]:
    """Each row but a subtitle cue, with the nearest earlier row that is not a separator row.

    That earlier row is the block a scene break before the row would go on; ``None`` for
    the first block. A chapter title is never a separator row, so it counts as the
    nearest block. Both the rule and the proposal pass walk the rows this way.
    """

    previous: SceneRow | None = None
    for row in rows:
        if row.node_kind == "subtitle_cue":
            continue
        yield row, previous
        if row.node_kind == "chapter_marker" or not is_separator(row):
            previous = row


def detect_scene_breaks(
    rows: Iterable[SceneRow],
    *,
    openings: Mapping[str, OpeningKind] | None = None,
    marked_headings: Iterable[str] = (),
) -> SceneBreakDetection:
    """The scene headings, breaks, separator rows and skipped openings among ``rows``.

    ``rows`` are a revision's rows in order, removed ones left out. Subtitle cues
    are not read. A separator row's break goes on the nearest earlier block that
    is not a separator row; a heading-style ``paragraph`` row gets the heading mark
    and the block before it the break. No break goes on a chapter title (the
    opening follows it) or before the first block, and a block gets one break at
    most. A heading-style row right after another one continues that opening: it is
    listed as skipped (``after_scene_heading``), gets neither the heading mark nor a
    break, and a third row continues the run too. A heading-style row right after a
    separator row starts a run of its own: it gets the heading mark but no break.

    By default each row is judged from its text. ``openings`` gives each opening
    row's kind by row id instead, for a caller that judged the rows elsewhere; a
    row it leaves out is not an opening. ``marked_headings`` names rows that already
    carry a scene heading mark (one preparation placed, say) though the rule does
    not find them: a heading-style row right after one continues its opening, as it
    would after a heading the rule found. Such a row is not itself listed.
    """

    headings: list[SceneRow] = []
    breaks: dict[str, SceneBreak] = {}
    separators: list[SceneRow] = []
    skipped: list[SkippedOpening] = []
    heading_ids: set[str] = set(marked_headings)
    after_separator = False
    rows = list(rows)
    kinds = {row.id: _opening_kind(row, openings) for row in rows}

    def is_separator(row: SceneRow) -> bool:
        return row.node_kind != "chapter_marker" and kinds[row.id] == "separator"

    for row, previous in break_blocks(rows, is_separator):
        if is_separator(row):
            separators.append(row)
            if not after_separator:
                _place_break(previous, row, "separator", breaks, skipped)
            after_separator = True
            continue
        if row.node_kind == "paragraph" and kinds[row.id] == "heading":
            if not after_separator and previous is not None and previous.id in heading_ids:
                skipped.append(SkippedOpening(row, "heading", "after_scene_heading"))
            else:
                headings.append(row)
                if not after_separator:
                    _place_break(previous, row, "heading", breaks, skipped)
            heading_ids.add(row.id)
        after_separator = False
    return SceneBreakDetection(
        headings=tuple(headings),
        breaks=tuple(sorted(breaks.values(), key=lambda item: item.row.ordinal)),
        separators=tuple(separators),
        skipped=tuple(skipped),
    )


def _opening_kind(row: SceneRow, openings: Mapping[str, OpeningKind] | None) -> OpeningKind | None:
    if openings is not None:
        return openings.get(row.id)
    if is_separator_line(row.text):
        return "separator"
    if is_scene_heading_line(row.text):
        return "heading"
    return None


def _place_break(
    previous: SceneRow | None,
    opening: SceneRow,
    kind: OpeningKind,
    breaks: dict[str, SceneBreak],
    skipped: list[SkippedOpening],
) -> None:
    if previous is None:
        skipped.append(SkippedOpening(opening, kind, "first_block"))
    elif previous.node_kind == "chapter_marker":
        skipped.append(SkippedOpening(opening, kind, "after_chapter_title"))
    elif previous.id not in breaks:
        breaks[previous.id] = SceneBreak(previous, opening, kind)
