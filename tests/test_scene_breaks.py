"""The scene break rule: separator rows, heading-style rows and where each break goes."""

from __future__ import annotations

import pytest

from pandrator.logic.scene_breaks import (
    SCENE_BREAK_AFTER,
    SCENE_HEADING,
    SceneRow,
    detect_scene_breaks,
    is_scene_heading_line,
    is_separator_line,
)

# The live book's two heading shapes (verification-5-9.md): a time-and-place line
# followed by a point-of-view name row, and a time-and-name line.
LIVE_HEADINGS = [
    "Monday morning — The Great Hall.",
    "Late afternoon — Beside the boundary fence.",
    "A week later, Saturday morning — The Great Hall.",
    "The morning after Halloween — The Gryffindor common room.",
    "That afternoon — King's Cross.",
    "Saturday Afternoon — Harry.",
    "Eleven O'Clock — Harry.",
    "The Gryffindor Dormitory — Harry.",
]
# Its four kinds of dash line inside dialogue, which are not headings.
DIALOGUE_DASH_LINES = [
    "\"Professor, it wasn't—\" Ron began.",
    "\"You've got—\" Harry began.",
    "\"Do you need—\" Harry started.",
    "Perry shifted beside her. \"Well, you're obviously—\".",
]


@pytest.mark.parametrize(
    "line",
    ["* * *", "***", "#", "~~~", "⁂", "• • •", "· · ·", "-----.", "— — —", "– –", "___", "===",
     "  *  *  *  ", "* * *."],
)
def test_ornament_lines_are_separators(line):
    assert is_separator_line(line)
    assert not is_scene_heading_line(line)


@pytest.mark.parametrize("line", ["", ".", "*Note*", "1.", "Hello", "* * * end", "...", "*.*"])
def test_other_lines_are_not_separators(line):
    assert not is_separator_line(line)


@pytest.mark.parametrize(
    "line", [*LIVE_HEADINGS, "Three days later", "Part Two", "Saturday – Anna", "Dawn — Keep."]
)
def test_heading_style_lines(line):
    assert is_scene_heading_line(line)


@pytest.mark.parametrize(
    "line",
    [
        *DIALOGUE_DASH_LINES,
        # The point-of-view name row and ordinary short sentences end in a full stop.
        "Draconia.",
        "Harry.",
        "The sound came again.",
        # Dialogue, with a spaced dash or none.
        "\"Wait — please\"",
        "'Three days later'",
        "“Saturday — Anna”",
        # Sentence punctuation inside, or another terminal mark.
        "Mr. Smith — London.",
        "Saturday — London?",
        "Saturday: London",
        "Then he left — and so on;",
        "Three days later,",
        "It went on and on —",
        # Too long: thirteen words.
        "One two three four five six seven eight nine ten eleven twelve — thirteen.",
        "",
        "* * *",
        # A line opening with a dialogue or list dash.
        "— Tak — powiedział.",
        "– Oui – dit-il",
        "- Yes - he said",
    ],
)
def test_lines_that_are_not_headings(line):
    assert not is_scene_heading_line(line)


def test_twelve_words_is_the_longest_heading():
    assert is_scene_heading_line("One two three four five six seven eight nine ten eleven — twelve.")


def _rows(*specs: tuple[str, str]) -> list[SceneRow]:
    return [SceneRow(f"b{index}", index, kind, text) for index, (kind, text) in enumerate(specs)]


def test_detection_places_each_break_and_skips_openings_after_a_title():
    rows = _rows(
        ("chapter_marker", "Chapter One"),
        ("paragraph", "Saturday Afternoon — Harry."),  # 1: heading after a chapter title
        ("paragraph", "Rain had been tapping against the library windows."),
        ("paragraph", DIALOGUE_DASH_LINES[1]),
        ("paragraph", "He left the library."),  # 4: break before the heading
        ("paragraph", "Monday morning — The Great Hall."),  # 5: heading
        ("paragraph", "Draconia."),
        ("paragraph", "She ate in silence."),  # 7: break before the separator
        ("paragraph", "* * *"),  # 8: separator, no mark
        ("paragraph", "The castle slept."),
        ("chapter_marker", "Chapter Two"),
        ("paragraph", "***"),  # 11: separator after a chapter title
    )
    detection = detect_scene_breaks(rows)
    assert [row.id for row in detection.headings] == ["b1", "b5"]
    assert [(item.row.id, item.opening.id, item.opening_kind) for item in detection.breaks] == [
        ("b4", "b5", "heading"),
        ("b7", "b8", "separator"),
    ]
    assert [row.id for row in detection.separators] == ["b8", "b11"]
    assert [(item.opening.id, item.reason) for item in detection.skipped] == [
        ("b1", "after_chapter_title"),
        ("b11", "after_chapter_title"),
    ]
    assert detection.marks() == [
        ("b1", SCENE_HEADING),
        ("b4", SCENE_BREAK_AFTER),
        ("b5", SCENE_HEADING),
        ("b7", SCENE_BREAK_AFTER),
    ]


def test_a_separator_then_a_heading_gives_the_block_one_break():
    rows = _rows(
        ("paragraph", "The end of the scene."),
        ("paragraph", "* * *"),
        ("paragraph", "~"),
        ("paragraph", "Sunday Evening — Harry."),
        ("paragraph", "Harry arrived late."),
    )
    detection = detect_scene_breaks(rows)
    assert [(item.row.id, item.opening.id) for item in detection.breaks] == [("b0", "b1")]
    assert [row.id for row in detection.headings] == ["b3"]
    assert [row.id for row in detection.separators] == ["b1", "b2"]
    assert detection.skipped == ()


def test_the_first_block_and_a_heading_after_a_heading_are_skipped():
    rows = _rows(
        ("paragraph", "Part One"),
        ("paragraph", "London — 1890"),
        ("paragraph", "The fog came early that year."),
    )
    detection = detect_scene_breaks(rows)
    assert [row.id for row in detection.headings] == ["b0", "b1"]
    assert detection.breaks == ()
    assert [(item.opening.id, item.reason) for item in detection.skipped] == [
        ("b0", "first_block"),
        ("b1", "after_scene_heading"),
    ]
    only_separator = detect_scene_breaks(_rows(("paragraph", "* * *"), ("paragraph", "Text.")))
    assert [(item.opening.id, item.reason) for item in only_separator.skipped] == [
        ("b0", "first_block")
    ]


def test_only_paragraph_rows_are_headings_and_cues_are_not_read():
    rows = _rows(
        ("paragraph", "The end."),
        ("heading", "Three days later"),
        ("chapter_marker", "Three days later"),
        ("subtitle_cue", "* * *"),
        ("subtitle_cue", "Three days later"),
    )
    detection = detect_scene_breaks(rows)
    assert detection.headings == ()
    assert detection.breaks == ()
    assert detection.separators == ()
    # A chapter marker of ornaments is a chapter title, not a separator row.
    assert detect_scene_breaks(_rows(("chapter_marker", "* * *"))).separators == ()


@pytest.mark.parametrize(
    ("leading", "reason"),
    [((("chapter_marker", "Chapter One"),), "after_chapter_title"), ((), "first_block")],
)
def test_a_heading_right_after_a_separator_is_one_opening(leading, reason):
    first = len(leading)
    rows = _rows(
        *leading,
        ("paragraph", "* * *"),
        ("subtitle_cue", "Cue text"),  # not read, so the heading still follows the separator
        ("paragraph", "Saturday Afternoon — Harry."),
        ("paragraph", "Harry arrived late."),
    )
    detection = detect_scene_breaks(rows)
    assert [row.id for row in detection.headings] == [f"b{first + 2}"]
    assert detection.breaks == ()
    assert [(item.opening.id, item.opening_kind, item.reason) for item in detection.skipped] == [
        (f"b{first}", "separator", reason)
    ]
    assert detection.marks() == [(f"b{first + 2}", SCENE_HEADING)]


def test_a_separator_then_a_heading_mid_chapter_gives_one_break_and_one_heading():
    rows = _rows(
        ("chapter_marker", "Chapter One"),
        ("paragraph", "The end of the scene."),
        ("paragraph", "* * *"),
        ("paragraph", "Sunday Evening — Harry."),
        ("paragraph", "Harry arrived late."),
    )
    detection = detect_scene_breaks(rows)
    assert [(item.row.id, item.opening.id, item.opening_kind) for item in detection.breaks] == [
        ("b1", "b2", "separator")
    ]
    assert [row.id for row in detection.headings] == ["b3"]
    assert detection.skipped == ()
    assert detection.marks() == [("b1", SCENE_BREAK_AFTER), ("b3", SCENE_HEADING)]


def test_openings_give_each_row_s_kind_by_id_instead_of_its_text():
    rows = _rows(
        ("paragraph", "Three days later"),  # heading-style text, not listed: not an opening
        ("paragraph", "The scene ends."),
        ("paragraph", ""),  # a gap with no text of its own, listed as a separator
        ("paragraph", "Dawn."),  # listed as a heading although its text is not one
        ("paragraph", "She sat."),
        ("paragraph", "* * *"),  # separator text, not listed: an ordinary row
        ("paragraph", "He stood."),
    )
    detection = detect_scene_breaks(rows, openings={"b2": "separator", "b3": "heading"})
    assert [row.id for row in detection.headings] == ["b3"]
    assert [(item.row.id, item.opening.id, item.opening_kind) for item in detection.breaks] == [
        ("b1", "b2", "separator")
    ]
    assert [row.id for row in detection.separators] == ["b2"]
    assert detection.skipped == ()
    assert detection.marks() == [("b1", SCENE_BREAK_AFTER), ("b3", SCENE_HEADING)]


def test_listed_openings_keep_the_chapter_and_first_row_skips():
    rows = _rows(
        ("paragraph", ""),
        ("paragraph", "First."),
        ("chapter_marker", "Chapter Two"),
        ("paragraph", ""),
        ("paragraph", "Part Two"),
        ("paragraph", "Text."),
    )
    detection = detect_scene_breaks(
        rows,
        # A chapter title is never an opening, whatever the map says.
        openings={"b0": "separator", "b2": "separator", "b3": "separator", "b4": "heading"},
    )
    assert detection.breaks == ()
    assert [row.id for row in detection.separators] == ["b0", "b3"]
    assert [(item.opening.id, item.reason) for item in detection.skipped] == [
        ("b0", "first_block"),
        ("b3", "after_chapter_title"),
    ]
    assert detection.marks() == [("b4", SCENE_HEADING)]


@pytest.mark.parametrize(
    "line",
    [
        # Sentence marks of other scripts end a sentence as a full stop does.
        "東京の朝が来た。",
        "東京。",
        "彼は来た！",
        "मैं घर गया।",
        "ဒီနေ့ရာသီဥတုကောင်းတယ်။",
        "هل أنت هنا؟",
        # Thai and Lao end a sentence with no mark at all.
        "สวัสดีครับวันนี้อากาศดีมาก",
        "ก",
        "ສະບາຍດີ",
        # CJK dialogue in corner brackets.
        "「行こう」",
        "『はい』と彼は言った",
        "﹁行こう﹂",
    ],
)
def test_lines_of_other_scripts_that_are_not_headings(line):
    assert not is_scene_heading_line(line)


@pytest.mark.parametrize("line", ["第三章", "東京 — 一九四五年", "บทที่ ๓ — กรุงเทพ"])
def test_lines_of_other_scripts_that_are_headings(line):
    assert is_scene_heading_line(line)


@pytest.mark.parametrize(
    "line",
    [
        # Horizontal bar and figure dash open dialogue as an em dash does.
        "― Tak ― powiedział.",
        "‒ Oui ‒ dit-il",
        # Other terminal marks: the Arabic comma, the interrobang, the double
        # marks and the Ethiopic question mark.
        "مرحبا يا صديقي،",
        "Three days later‽",
        "Three days later‼",
        "Three days later⁇",
        "ሰላም ነህ፧",
    ],
)
def test_more_dialogue_dashes_and_terminal_marks_are_not_headings(line):
    assert not is_scene_heading_line(line)


@pytest.mark.parametrize(
    "line", ["東京 — 一九四五年。", "東京 — 一九四五年．", "दिल्ली — सुबह।", "Dawn — Keep."]
)
def test_a_spaced_dash_heading_may_end_with_one_full_stop_of_its_script(line):
    assert is_scene_heading_line(line)
