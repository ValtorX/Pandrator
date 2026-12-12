"""Literal matching and Unicode-safe SQL pre-filtering helpers for segment search."""

from __future__ import annotations

import collections
import functools
import re
import unicodedata
from typing import Any

from sqlalchemy import func, or_
from sqlalchemy.sql.elements import ColumnElement

_MAX_RUN_CLAUSES = 4
_MAX_EQUIV_CLAUSES = 4
_MAX_OR_BRANCHES = 8


@functools.lru_cache(maxsize=1)
def _unicode_casefold_reverse_index() -> tuple[
    dict[str, tuple[str, ...]],
    dict[str, tuple[str, ...]],
    int,
]:
    """Build the complete reverse Unicode ``casefold()`` index for this Python runtime.

    Returns ``(single_rev, multi_rev, max_multi_len)`` where:
    - ``single_rev`` maps a 1-char folded string ``cf`` to all distinct code
      points ``c != cf`` with ``c.casefold() == cf``.
    - ``multi_rev`` maps a multi-char folded string ``cf`` (length >= 2) to all
      code points ``c`` with ``c.casefold() == cf``.
    - ``max_multi_len`` is the maximum length of any key in ``multi_rev``.
    """

    single_map: dict[str, list[str]] = collections.defaultdict(list)
    multi_map: dict[str, list[str]] = collections.defaultdict(list)
    max_multi_len = 0
    for code_point in range(0x110000):
        char = chr(code_point)
        folded = char.casefold()
        if len(folded) == 1:
            if folded != char:
                single_map[folded].append(char)
        else:
            multi_map[folded].append(char)
            if len(folded) > max_multi_len:
                max_multi_len = len(folded)
    return (
        {key: tuple(values) for key, values in single_map.items()},
        {key: tuple(values) for key, values in multi_map.items()},
        max_multi_len,
    )


def sql_prefilter_clauses(
    target_expr: ColumnElement[Any],
    query: str,
    *,
    match_case: bool = False,
) -> list[ColumnElement[bool]]:
    """Return provably sound SQLite pre-filter clauses with zero false negatives.

    Every returned clause is a necessary condition for ``literal_matches`` to
    find a match in ``target_expr`` (regardless of ``whole_word``). Callers
    must still run ``literal_matches`` in Python on candidate rows to enforce
    character-boundary alignment, whole-word boundaries, and UTF-16 spans.
    """

    if not query:
        return []
    if match_case:
        # SQLite INSTR performs exact binary UTF-8 substring matching without
        # LIKE wildcard interpretation.
        return [func.instr(target_expr, query) > 0]

    folded = query.casefold()
    if not folded:
        return []

    single_rev, multi_rev, max_multi_len = _unicode_casefold_reverse_index()
    length = len(folded)
    marked = [False] * length
    multi_matches: list[tuple[int, int, tuple[str, ...]]] = []

    if max_multi_len >= 2:
        for start in range(length):
            upper = min(length, start + max_multi_len)
            for end in range(start + 2, upper + 1):
                sources = multi_rev.get(folded[start:end])
                if sources:
                    multi_matches.append((start, end, sources))
                    for pos in range(start, end):
                        marked[pos] = True

    for pos, ch in enumerate(folded):
        if ord(ch) >= 128 or any(ord(src) >= 128 for src in single_rev.get(ch, ())):
            marked[pos] = True

    clauses: list[ColumnElement[bool]] = []
    lower_expr = func.lower(target_expr)

    # 1. Maximal contiguous unmarked runs are pure ASCII with no non-ASCII
    #    single- or multi-char reverse casefold sources. Because literal_matches
    #    requires original-character boundary alignment, every such run must
    #    appear verbatim (up to ASCII case) in any matching row.
    unmarked_runs: list[str] = []
    run_start: int | None = None
    for pos, is_marked in enumerate(marked):
        if not is_marked and run_start is None:
            run_start = pos
        elif is_marked and run_start is not None:
            unmarked_runs.append(folded[run_start:pos])
            run_start = None
    if run_start is not None:
        unmarked_runs.append(folded[run_start:length])

    seen_runs: set[str] = set()
    for run in sorted(unmarked_runs, key=len, reverse=True):
        if run in seen_runs:
            continue
        seen_runs.add(run)
        clauses.append(func.instr(lower_expr, run) > 0)
        if len(seen_runs) >= _MAX_RUN_CLAUSES:
            break

    # 2. Equivalence clauses for marked ASCII spans and non-ASCII characters:
    #    - For any contiguous pure-ASCII span containing marked positions, a
    #      match either contains the ASCII span (case-insensitively) or contains
    #      at least one non-ASCII source char overlapping that span.
    #    - For any non-ASCII position `pos`, the source character covering `pos`
    #      must appear in the row.
    equiv_budget = _MAX_EQUIV_CLAUSES

    ascii_spans: list[tuple[int, int]] = []
    span_start: int | None = None
    for pos, ch in enumerate(folded):
        if ord(ch) < 128:
            if span_start is None:
                span_start = pos
        elif span_start is not None:
            ascii_spans.append((span_start, pos))
            span_start = None
    if span_start is not None:
        ascii_spans.append((span_start, length))

    def _span_non_ascii_sources(span_s: int, span_e: int) -> set[str]:
        sources_found: set[str] = set()
        for idx in range(span_s, span_e):
            for src in single_rev.get(folded[idx], ()):
                if ord(src) >= 128:
                    sources_found.add(src)
        for m_start, m_end, m_sources in multi_matches:
            if m_start < span_e and m_end > span_s:
                for src in m_sources:
                    if ord(src) >= 128:
                        sources_found.add(src)
        return sources_found

    candidate_ascii_spans: list[tuple[int, int]] = []
    for start, end in ascii_spans:
        if not any(marked[pos] for pos in range(start, end)):
            continue
        if len(_span_non_ascii_sources(start, end)) + 1 <= _MAX_OR_BRANCHES:
            candidate_ascii_spans.append((start, end))
            continue
        # Multi-word or ligature-dense spans can exceed the OR branch cap;
        # split on whitespace (and bisect oversized single tokens) so each
        # piece still yields a sound, bounded SQL pre-filter clause.
        token_spans = [
            (start + match.start(), start + match.end())
            for match in re.finditer(r"\S+", folded[start:end])
        ]
        if len(token_spans) <= 1 and end - start >= 2:
            mid = (start + end) // 2
            token_spans = [(start, mid), (mid, end)]
        for t_start, t_end in token_spans:
            if not any(marked[pos] for pos in range(t_start, t_end)):
                continue
            if len(_span_non_ascii_sources(t_start, t_end)) + 1 <= _MAX_OR_BRANCHES:
                candidate_ascii_spans.append((t_start, t_end))
            elif t_end - t_start >= 2:
                mid = (t_start + t_end) // 2
                for h_start, h_end in ((t_start, mid), (mid, t_end)):
                    if (
                        any(marked[pos] for pos in range(h_start, h_end))
                        and len(_span_non_ascii_sources(h_start, h_end)) + 1
                        <= _MAX_OR_BRANCHES
                    ):
                        candidate_ascii_spans.append((h_start, h_end))

    seen_ascii_spans: set[str] = set()
    for start, end in sorted(
        candidate_ascii_spans, key=lambda pair: pair[1] - pair[0], reverse=True
    ):
        if equiv_budget <= 0:
            break
        sub = folded[start:end]
        if sub in seen_ascii_spans:
            continue
        non_ascii_sources = _span_non_ascii_sources(start, end)
        if not non_ascii_sources or len(non_ascii_sources) + 1 > _MAX_OR_BRANCHES:
            continue
        seen_ascii_spans.add(sub)
        clauses.append(
            or_(
                func.instr(lower_expr, sub) > 0,
                *(func.instr(target_expr, src) > 0 for src in sorted(non_ascii_sources)),
            )
        )
        equiv_budget -= 1

    seen_char_sets: set[tuple[str, ...]] = set()
    for pos, ch in enumerate(folded):
        if equiv_budget <= 0:
            break
        if ord(ch) < 128:
            continue
        sources = {ch, *single_rev.get(ch, ())}
        for m_start, m_end, multi_sources in multi_matches:
            if m_start <= pos < m_end:
                sources.update(multi_sources)
        ordered = tuple(sorted(sources))
        if not ordered or len(ordered) > _MAX_OR_BRANCHES or ordered in seen_char_sets:
            continue
        seen_char_sets.add(ordered)
        if len(ordered) == 1:
            clauses.append(func.instr(target_expr, ordered[0]) > 0)
        else:
            clauses.append(or_(*(func.instr(target_expr, src) > 0 for src in ordered)))
        equiv_budget -= 1

    return clauses


def _is_word_character(value: str) -> bool:
    """Return whether *value* participates in a whole-word boundary."""

    if value == "_":
        return True
    return bool(value) and unicodedata.category(value)[0] in {"L", "M", "N"}


def _word_boundaries(text: str, start: int, end: int, query: str, whole_word: bool) -> bool:
    if not whole_word:
        return True
    starts_with_word = _is_word_character(query[0])
    ends_with_word = _is_word_character(query[-1])
    return (
        (not starts_with_word or start == 0 or not _is_word_character(text[start - 1]))
        and (not ends_with_word or end == len(text) or not _is_word_character(text[end]))
    )


def _utf16_offsets(text: str) -> list[int]:
    offsets = [0]
    for value in text:
        offsets.append(offsets[-1] + (2 if ord(value) > 0xFFFF else 1))
    return offsets


def literal_matches(
    text: str,
    query: str,
    *,
    match_case: bool = False,
    whole_word: bool = False,
) -> list[dict[str, int]]:
    """Return non-overlapping UTF-16 spans for literal query matches.

    Case folding can expand one source character into multiple code points
    (for example, ``ß`` becomes ``ss``). Matches are accepted only when both
    folded endpoints align with original-character boundaries, so a query
    cannot select half of an expanded source character.
    """

    if not query or not text:
        return []
    if match_case:
        needle = query
        cursor = text.find(needle)
        if cursor < 0:
            return []
        utf16_offsets = _utf16_offsets(text)
        matches: list[dict[str, int]] = []
        needle_len = len(needle)
        while cursor >= 0:
            end = cursor + needle_len
            if _word_boundaries(text, cursor, end, query, whole_word):
                matches.append({"start": utf16_offsets[cursor], "end": utf16_offsets[end]})
                cursor = text.find(needle, end)
            else:
                cursor = text.find(needle, cursor + 1)
        return matches

    needle = query.casefold()
    if not needle:
        return []
    haystack = text.casefold()
    cursor = haystack.find(needle)
    if cursor < 0:
        return []

    needle_len = len(needle)
    if len(haystack) == len(text):
        # Every code point casefolds to length >= 1, so equal lengths prove a
        # 1:1 character boundary alignment without building a boundary map.
        utf16_offsets = _utf16_offsets(text)
        matches = []
        while cursor >= 0:
            end = cursor + needle_len
            if _word_boundaries(text, cursor, end, query, whole_word):
                matches.append({"start": utf16_offsets[cursor], "end": utf16_offsets[end]})
                cursor = haystack.find(needle, end)
            else:
                cursor = haystack.find(needle, cursor + 1)
        return matches

    folded_boundaries = [0]
    for value in text:
        folded_boundaries.append(folded_boundaries[-1] + len(value.casefold()))
    original_boundaries = {
        position: original
        for original, position in enumerate(folded_boundaries)
    }
    utf16_offsets = _utf16_offsets(text)
    matches = []
    while cursor >= 0:
        folded_end = cursor + needle_len
        start = original_boundaries.get(cursor)
        end = original_boundaries.get(folded_end)
        if (
            start is not None
            and end is not None
            and _word_boundaries(text, start, end, query, whole_word)
        ):
            matches.append({"start": utf16_offsets[start], "end": utf16_offsets[end]})
            cursor = haystack.find(needle, folded_end)
        else:
            # A rejected partial expansion must not skip a valid match that
            # starts within the rejected folded span (e.g. "ss" in "sß").
            cursor = haystack.find(needle, cursor + 1)
    return matches


def contains_literal(
    text: str,
    query: str,
    *,
    match_case: bool = False,
    whole_word: bool = False,
) -> bool:
    """Match a literal query with Unicode-aware case and word boundaries.

    Case-insensitive matching uses Unicode ``casefold``. A whole-word query
    requires a boundary only at an end whose query character is a word
    character, so punctuation-only queries remain ordinary literal searches.
    """

    return bool(
        not query
        or literal_matches(
            text,
            query,
            match_case=match_case,
            whole_word=whole_word,
        )
    )
