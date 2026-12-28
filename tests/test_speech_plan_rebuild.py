"""A plan stored again keeps the blocks that did not change.

Every test starts from a plan stored through the handlers' own store, because
the fixture's plan is made by ``create_plan`` and its blocks differ in their
defaults. The fixture and its performance-plan helpers are imported.
"""

from __future__ import annotations

import threading
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydub.generators import Sine
from sqlalchemy import func, select, update

from pandrator.web import models as m
from pandrator.web import performance_plans as plans
from pandrator.web import plan_blocks
from pandrator.web.block_content import PAUSE_BEFORE_OVERRIDE_KEY
from pandrator.web.generation_review import revision_history
from pandrator.web.plan_revision_operations import written_by_an_edit
from pandrator.web.project_speech_references import (
    get_project_speech_reference,
    put_project_speech_reference,
)
from tests.test_performance_plans import (
    _adopted,
    _adopted_xml,
    adopt,
    create,
    get,
)
from tests.test_performance_plans import (
    case as case,
)

SENTENCES = [
    "The request was rejected.",
    "Yet this defeat would be temporary.",
    "Membership doubled soon afterwards.",
]


def _rebuild(case, records, *, force_new=False, settings=None):
    handlers = case["services"]["workflow_handlers"]
    return handlers._store_generation_plan(
        case["session_id"],
        [
            {"speaker": "A", **(record if isinstance(record, dict) else {"text": record})}
            for record in records
        ],
        settings=settings or {},
        force_new=force_new,
    )


def _revision(case, revision_id):
    with case["services"]["database"].session() as session:
        return session.get(m.GenerationPlanRevision, revision_id)


def _lineage(case, revision_id):
    return _revision(case, revision_id).operation_json["lineage"]


def _block_count(case):
    with case["services"]["database"].session() as session:
        return session.scalar(select(func.count()).select_from(m.generation_blocks_table))


def _set_block(case, block_id, **values):
    with case["services"]["database"].session() as session:
        block = plan_blocks.block_by_id(session, block_id)
        for key, value in values.items():
            setattr(block, key, value)


def _plan_on(case, revision_id):
    with case["services"]["database"].session() as session:
        plan = session.scalar(
            select(m.PerformancePlan).where(
                m.PerformancePlan.plan_revision_id == revision_id,
                m.PerformancePlan.status == "adopted",
            )
        )
    return get(case, {"id": plan.id}) if plan is not None else None


def _parent_links(case, block_id):
    with case["services"]["database"].session() as session:
        return set(
            session.scalars(
                select(m.generation_block_parents_table.c.parent_id).where(
                    m.generation_block_parents_table.c.block_id == block_id
                )
            )
        )


def _save_selection(case, block_id, alias="Saved native voice"):
    binding = {
        "adapter": "audio_cpp",
        "model": "qwen3_tts_1_7b_base_q8_0",
        "voice": alias,
        "display_name": alias,
    }
    with case["services"]["database"].session() as session:
        return put_project_speech_reference(
            session,
            case["session_id"],
            f"segment:{block_id}",
            selector={"voice": alias},
            binding=binding,
            pin=None,
            expected_revision=0,
            authorization_guard=lambda _session: None,
        )


def _selection(case, block_id):
    with case["services"]["database"].session() as session:
        return get_project_speech_reference(
            session,
            case["session_id"],
            f"segment:{block_id}",
            authorization_guard=lambda _session: None,
        )


def test_unchanged_records_keep_the_same_blocks(case):
    revision, ids = _rebuild(case, SENTENCES)
    # The digest still keeps an unchanged store on its revision.
    same, same_ids = _rebuild(case, SENTENCES)
    assert (same, same_ids) == (revision, ids)
    before = _block_count(case)
    new_revision, new_ids = _rebuild(case, SENTENCES, force_new=True)
    assert new_revision != revision
    assert new_ids == ids
    assert _block_count(case) == before
    assert _revision(case, new_revision).operation_json == {
        "action": "prepare",
        "lineage": {block_id: [block_id] for block_id in ids},
        "prepared_from": {},
    }


def test_one_word_changed_writes_one_new_block(case):
    revision, ids = _rebuild(case, SENTENCES)
    before = _block_count(case)
    changed = [SENTENCES[0].replace("rejected", "refused"), *SENTENCES[1:]]
    new_revision, new_ids = _rebuild(case, changed, force_new=True)
    assert new_ids[1:] == ids[1:]
    assert new_ids[0] not in ids
    assert _block_count(case) == before + 1
    assert _parent_links(case, new_ids[0]) == {ids[0]}
    assert _lineage(case, new_revision) == {
        ids[0]: [new_ids[0]],
        ids[1]: [ids[1]],
        ids[2]: [ids[2]],
    }


def test_two_blocks_joined_are_one_new_block(case):
    revision, ids = _rebuild(case, SENTENCES)
    joined = SENTENCES[0] + " " + SENTENCES[1]
    new_revision, new_ids = _rebuild(case, [joined, SENTENCES[2]], force_new=True)
    assert new_ids[1] == ids[2]
    assert _parent_links(case, new_ids[0]) == {ids[0], ids[1]}
    assert _lineage(case, new_revision) == {
        ids[0]: [new_ids[0]],
        ids[1]: [new_ids[0]],
        ids[2]: [ids[2]],
    }


def test_one_block_cut_in_two_keeps_the_rest(case):
    revision, ids = _rebuild(case, SENTENCES)
    new_revision, new_ids = _rebuild(
        case,
        [SENTENCES[0], SENTENCES[1], "Membership doubled", "soon afterwards."],
        force_new=True,
    )
    assert new_ids[:2] == ids[:2]
    assert _lineage(case, new_revision) == {
        ids[0]: [ids[0]],
        ids[1]: [ids[1]],
        ids[2]: [new_ids[2], new_ids[3]],
    }


def test_an_added_block_has_no_source_and_a_removed_one_none_left(case):
    revision, ids = _rebuild(case, SENTENCES)
    before = _block_count(case)
    added = [*SENTENCES, "A new closing sentence was added by the editor."]
    new_revision, new_ids = _rebuild(case, added, force_new=True)
    assert new_ids[:3] == ids
    assert _block_count(case) == before + 1
    assert _lineage(case, new_revision) == {
        ids[0]: [ids[0]],
        ids[1]: [ids[1]],
        ids[2]: [ids[2]],
    }
    dropped_revision, dropped_ids = _rebuild(
        case, [SENTENCES[0], SENTENCES[2]], force_new=True
    )
    assert dropped_ids == [ids[0], ids[2]]
    lineage = _lineage(case, dropped_revision)
    assert lineage[ids[0]] == [ids[0]]
    assert lineage[ids[1]] == []
    assert lineage[ids[2]] == [ids[2]]
    assert lineage[new_ids[3]] == []


def test_repeated_lines_stay_at_their_own_positions(case):
    long_one = "A long sentence that anchors the first place firmly."
    long_two = "Another long sentence that anchors the second place firmly."
    records = ["Yes.", long_one, "Yes.", long_two, "Yes."]
    revision, ids = _rebuild(case, records)
    # The first long sentence changes; every repeated line keeps its place.
    changed = ["Yes.", long_one.replace("anchors", "holds"), "Yes.", long_two, "Yes."]
    new_revision, new_ids = _rebuild(case, changed, force_new=True)
    assert new_ids[0] == ids[0]
    assert new_ids[2] == ids[2]
    assert new_ids[4] == ids[4]
    assert new_ids[1] not in ids
    assert _lineage(case, new_revision) == {
        ids[0]: [ids[0]],
        ids[1]: [new_ids[1]],
        ids[2]: [ids[2]],
        ids[3]: [ids[3]],
        ids[4]: [ids[4]],
    }
    # The last long sentence changes instead: every repeated line keeps its
    # place again, even the short one that follows the edit.
    changed_last = [
        "Yes.",
        long_one,
        "Yes.",
        long_two.replace("second", "later"),
        "Yes.",
    ]
    last_revision, last_ids = _rebuild(case, changed_last, force_new=True)
    assert last_ids[0] == new_ids[0]
    assert last_ids[2] == new_ids[2]
    assert last_ids[4] == new_ids[4]
    assert last_ids[1] not in new_ids
    assert last_ids[3] not in new_ids
    assert _lineage(case, last_revision) == {
        new_ids[0]: [new_ids[0]],
        new_ids[1]: [last_ids[1]],
        new_ids[2]: [new_ids[2]],
        new_ids[3]: [last_ids[3]],
        new_ids[4]: [new_ids[4]],
    }


def test_markup_for_another_id_is_the_same_block(case):
    def markup(root, inner):
        return f'<segment id="{root}">{inner}{SENTENCES[0]}</segment>'

    revision, ids = _rebuild(
        case,
        [{"text": SENTENCES[0], "speech_xml": markup("1", "<em>calm</em>")}, *SENTENCES[1:]],
    )
    _, same_ids = _rebuild(
        case,
        [
            {"text": SENTENCES[0], "speech_xml": markup("999", "<em>calm</em>")},
            *SENTENCES[1:],
        ],
        force_new=True,
    )
    assert same_ids[0] == ids[0]
    _, other_ids = _rebuild(
        case,
        [
            {
                "text": SENTENCES[0],
                "speech_xml": markup("999", "<emphasis>strong</emphasis>"),
            },
            *SENTENCES[1:],
        ],
        force_new=True,
    )
    assert other_ids[0] not in ids


def test_a_kept_block_keeps_its_state(case):
    revision, ids = _rebuild(case, SENTENCES)
    with case["services"]["database"].session() as session:
        block = plan_blocks.block_by_id(session, ids[0])
        block.status = "completed"
        block.marked = True
        block.voice = "saved-voice"
        block.optimization_reviewed = True
        take = m.AudioTake(
            generation_segment_id=ids[0], kind="tts", status="completed", is_active=True
        )
        session.add(take)
        session.flush()
        take_id = take.id
    new_revision, new_ids = _rebuild(case, SENTENCES, force_new=True)
    assert new_ids == ids
    with case["services"]["database"].session() as session:
        block = plan_blocks.block_by_id(session, ids[0])
        assert (
            block.status,
            block.marked,
            block.voice,
            block.optimization_reviewed,
        ) == ("completed", True, "saved-voice", True)
        assert session.get(m.AudioTake, take_id).generation_segment_id == ids[0]
    # A record that names another voice makes a new block.
    _, voice_ids = _rebuild(
        case,
        [{"text": SENTENCES[0], "voice": "other-voice"}, *SENTENCES[1:]],
        force_new=True,
    )
    assert voice_ids[0] not in ids


def _remove_block(case, revision, block_id):
    with case["services"]["database"].session() as session:
        session.execute(
            update(m.generation_revision_blocks_table)
            .where(
                m.generation_revision_blocks_table.c.revision_id == revision,
                m.generation_revision_blocks_table.c.block_id == block_id,
            )
            .values(removed=True)
        )


def _voice_block(case, block_id, duration_ms=100):
    path = case["services"]["paths"].uploads / f"take-{uuid.uuid4().hex}.wav"
    Sine(440).to_audio_segment(duration=duration_ms).export(path, format="wav").close()
    artifact = case["services"]["artifacts"].register(
        path, kind="audio", role="generation_take", session_id=case["session_id"]
    )
    with case["services"]["database"].session() as session:
        block = plan_blocks.block_by_id(session, block_id)
        block.status = "completed"
        take = m.AudioTake(
            generation_segment_id=block_id,
            artifact_id=artifact.id,
            kind="tts",
            status="completed",
            duration_ms=duration_ms,
            is_active=True,
        )
        session.add(take)
        session.flush()
        return take.id


def test_a_removed_block_stays_removed_with_its_take(case):
    revision, ids = _rebuild(case, SENTENCES)
    with case["services"]["database"].session() as session:
        plan_blocks.block_by_id(session, ids[1]).status = "completed"
        session.add(
            m.AudioTake(
                generation_segment_id=ids[1], kind="tts", status="completed", is_active=True
            )
        )
    _remove_block(case, revision, ids[1])
    new_revision, new_ids = _rebuild(case, SENTENCES, force_new=True)
    assert new_ids == ids
    with case["services"]["database"].session() as session:
        listed = plan_blocks.block_in_revision(session, new_revision, ids[1])
        assert listed is not None and listed.removed is True
        assert listed.status == "completed"
        assert session.scalar(
            select(m.AudioTake.id).where(m.AudioTake.generation_segment_id == ids[1])
        )


def test_a_removed_block_split_differently_is_narrated_again(case):
    revision, ids = _rebuild(case, SENTENCES)
    _remove_block(case, revision, ids[2])
    new_revision, new_ids = _rebuild(
        case,
        [SENTENCES[0], SENTENCES[1], "Membership doubled", "soon afterwards."],
        force_new=True,
    )
    assert len(new_ids) == 4
    with case["services"]["database"].session() as session:
        listed = [
            plan_blocks.block_in_revision(session, new_revision, block_id)
            for block_id in new_ids
        ]
    assert all(block is not None and block.removed is False for block in listed)
    assert _lineage(case, new_revision)[ids[2]] == new_ids[2:]
    assert _revision(case, new_revision).operation_json["not_carried"] == {
        "removed_blocks": 1
    }
    shown = {
        item["id"]: item.get("not_carried")
        for item in revision_history(case["services"]["database"], case["session_id"])["items"]
    }
    assert shown[new_revision] == {"removed_blocks": 1}
    assert shown[revision] is None


def test_removals_of_equal_lines_follow_the_line_at_their_own_place(case):
    long_one = "A long sentence that anchors the first place firmly."
    long_two = "Another long sentence that anchors the second place firmly."
    records = ["Yes.", long_one, "Yes.", long_two, "Yes."]
    revision, ids = _rebuild(case, records)
    _remove_block(case, revision, ids[2])
    new_revision, new_ids = _rebuild(case, records, force_new=True)
    assert new_ids == ids
    with case["services"]["database"].session() as session:
        removed = [
            plan_blocks.block_in_revision(session, new_revision, block_id).removed
            for block_id in new_ids
        ]
    assert removed == [False, False, True, False, False]


def test_a_hand_marked_chapter_survives_preparing_again(case):
    revision, ids = _rebuild(case, SENTENCES)
    edited = _edit(case, ids[0], node_kind="chapter_marker")
    ids = [edited, *ids[1:]]
    for settings in ({}, {"max_sentence_length": 50}):
        new_revision, new_ids = _rebuild(
            case, SENTENCES, force_new=True, settings=settings
        )
        assert new_ids == ids
        with case["services"]["database"].session() as session:
            block = plan_blocks.block_in_revision(session, new_revision, ids[0])
            assert block is not None and block.node_kind == "chapter_marker"


def test_a_chapter_marked_before_its_text_was_corrected_survives_too(case):
    _revision_id, ids = _rebuild(case, SENTENCES)
    # Each edit writes another block, which starts with what the one before it was.
    marked = _edit(case, ids[0], node_kind="chapter_marker")
    _rebuild(case, SENTENCES, force_new=True)
    corrected = _edit(case, marked, text="Chapter one, corrected.")
    assert corrected != marked
    new_revision, new_ids = _rebuild(
        case, SENTENCES, force_new=True, settings={"max_sentence_length": 50}
    )
    with case["services"]["database"].session() as session:
        block = plan_blocks.block_in_revision(session, new_revision, new_ids[0])
        assert block.text == "Chapter one, corrected."
        assert block.node_kind == "chapter_marker"


def test_a_mark_the_source_took_over_and_dropped_again_is_gone(case):
    _revision_id, ids = _rebuild(case, SENTENCES)
    _edit(case, ids[0], node_kind="chapter_marker")
    marked = [{"text": SENTENCES[0], "node_kind": "chapter_marker"}, *SENTENCES[1:]]
    _rebuild(case, marked, force_new=True)
    _rebuild(case, [*marked[:-1], "Another last sentence."], force_new=True)
    new_revision, new_ids = _rebuild(case, SENTENCES, force_new=True)
    with case["services"]["database"].session() as session:
        block = plan_blocks.block_in_revision(session, new_revision, new_ids[0])
        assert block.node_kind == "paragraph"


def test_a_correction_whose_sentence_is_split_differently_is_counted(case):
    _revision_id, ids = _rebuild(case, SENTENCES)
    _edit(case, ids[2], text="Membership tripled soon afterwards.")
    new_revision, _new_ids = _rebuild(
        case,
        [SENTENCES[0], SENTENCES[1], "Membership doubled", "soon afterwards."],
        force_new=True,
    )
    assert _revision(case, new_revision).operation_json["not_carried"] == {"texts": 1}


def test_preparing_again_keeps_removed_chapter_and_corrected_text_in_the_m4b(case):
    sentences = [
        "CHAPTER ONE.",
        "The request was rejected.",
        "Copyright notice the reader removed.",
        "Membership doubled soon afterwards.",
    ]
    revision, ids = _rebuild(case, sentences)
    ids[0] = _edit(case, ids[0], node_kind="chapter_marker")
    ids[1] = _edit(case, ids[1], text="The request was refused.")
    _remove_block(case, revision, ids[2])
    for block_id in ids:
        _voice_block(case, block_id, 5000 if block_id == ids[2] else 100)

    for settings in ({}, {"max_sentence_length": 50}):
        new_revision, new_ids = _rebuild(
            case, sentences, force_new=True, settings=settings
        )
        assert new_ids == ids
    with case["services"]["database"].session() as session:
        active = [
            plan_blocks.block_in_revision(session, new_revision, block_id)
            for block_id in new_ids
        ]
    assert [block.node_kind for block in active] == [
        "chapter_marker",
        "paragraph",
        "paragraph",
        "paragraph",
    ]
    assert active[0].text == "CHAPTER ONE."
    assert active[1].text == "The request was refused."
    assert [block.removed for block in active] == [False, False, True, False]

    current = case["services"]["workspace_settings"].get(case["session_id"], "output")
    case["services"]["workspace_settings"].update(
        case["session_id"],
        "output",
        current["revision"],
        {"format": "m4b", "bitrate": "128k", "title": "Prepared again"},
    )
    queued = case["services"]["generation"].create_assembly(case["session_id"])
    result = case["services"]["workflow_handlers"].assemble_generation_output(
        {"output_assembly_id": queued["id"]}, lambda *_args: None, threading.Event()
    )
    artifact, output_path = case["services"]["artifacts"].resolve(result["artifact_id"])
    assert artifact.metadata_json["chapters"] == [
        {"start_ms": 0, "title": "CHAPTER ONE."}
    ]
    assert output_path.is_file()
    # The removed block's five-second take was not narrated.
    assert result["duration_ms"] < 4000

    with case["services"]["database"].session() as session:
        removed = plan_blocks.block_in_revision(session, new_revision, ids[2])
        revision_number = removed.revision
    with case["services"]["database"].session() as session:
        take = session.scalar(
            select(m.AudioTake).where(m.AudioTake.generation_segment_id == ids[2])
        )
        assert take is not None and take.status == "completed"
        expected_take_id = take.id
    restored = case["services"]["generation"].update_segment(
        ids[2], revision_number, {"removed": False}
    )
    assert restored["id"] == ids[2]
    with case["services"]["database"].session() as session:
        assert session.get(m.AudioTake, expected_take_id).generation_segment_id == ids[2]


def test_a_block_without_a_stored_hash_is_still_recognised(case):
    revision, ids = _rebuild(case, SENTENCES)
    with case["services"]["database"].session() as session:
        session.execute(
            update(m.generation_blocks_table)
            .where(m.generation_blocks_table.c.id == ids[0])
            .values(content_hash=None)
        )
    _, new_ids = _rebuild(case, SENTENCES, force_new=True)
    assert new_ids[0] == ids[0]


def test_a_kept_block_keeps_its_speaker_plan(case):
    revision, ids = _rebuild(case, SENTENCES)
    case["revision_id"], case["segment_ids"] = revision, ids
    adopted = _adopted_xml(case)
    new_revision, new_ids = _rebuild(case, SENTENCES, force_new=True)
    assert new_ids == ids
    payload = _plan_on(case, new_revision)
    assert payload is not None
    assert payload["stale"] is False
    assert payload["review_segment_count"] == 0
    assert payload["carried_from_id"] == adopted["id"]
    with case["services"]["database"].session() as session:
        old_plan = session.get(m.PerformancePlan, adopted["id"])
        new_plan = session.get(m.PerformancePlan, payload["id"])
        old_entries = dict(
            session.execute(
                select(
                    m.performance_plan_entries_table.c.block_id,
                    m.performance_plan_entries_table.c.entry_id,
                ).where(m.performance_plan_entries_table.c.plan_id == old_plan.id)
            ).all()
        )
        new_entries = dict(
            session.execute(
                select(
                    m.performance_plan_entries_table.c.block_id,
                    m.performance_plan_entries_table.c.entry_id,
                ).where(m.performance_plan_entries_table.c.plan_id == new_plan.id)
            ).all()
        )
    assert new_entries == old_entries


def test_a_changed_block_alone_needs_review(case):
    revision, ids = _rebuild(case, SENTENCES)
    case["revision_id"], case["segment_ids"] = revision, ids
    _adopted_xml(case)
    new_revision, new_ids = _rebuild(
        case, [SENTENCES[0].replace("rejected", "refused"), *SENTENCES[1:]], force_new=True
    )
    payload = _plan_on(case, new_revision)
    assert payload["review_segment_count"] == 1
    assert [item["id"] for item in payload["review_segments"]] == [new_ids[0]]


def _record(index, inner, **fields):
    """A sentence's record, with markup around its unchanged words when given."""
    text = SENTENCES[index]
    markup = {} if inner is None else {"speech_xml": f'<segment id="1">{inner}{text}</segment>'}
    return {"text": text, **markup, **fields}


def _first_with(inner, **fields):
    return [_record(0, inner, **fields), *SENTENCES[1:]]


def _adopt_xml_plan(case, entries=None, *, locked=False):
    """An adopted XML plan.

    ``entries`` gives a block's entry by the block's index; every other entry
    is its block's own markup, as a new plan starts.
    """
    plan = create(case, annotation_format="xml")
    if not entries:
        return adopt(case, plan)
    ids = case["segment_ids"]
    edited = case["post"](
        "/" + plan["id"],
        {
            "expected_version": plan["version"],
            "items": [
                {
                    "segment_id": ids[index],
                    "speech_xml": f'<segment id="{ids[index]}">{inner}{SENTENCES[index]}</segment>',
                    "locked": locked,
                }
                for index, inner in entries.items()
            ],
        },
        method="patch",
    )
    assert edited.status_code == 200, edited.get_json()
    return adopt(case, get(case, plan))


def test_markup_the_source_changed_is_followed_where_the_plan_followed_it(case):
    revision, ids = _rebuild(case, _first_with("<em>cross</em>"))
    case["revision_id"], case["segment_ids"] = revision, ids
    adopted = _adopt_xml_plan(case)
    assert "<em>cross</em>" in {item["id"]: item for item in adopted["items"]}[ids[0]]["speech_xml"]
    new_revision, new_ids = _rebuild(case, _first_with("<em>calm</em>"), force_new=True)
    assert new_ids[0] != ids[0] and new_ids[1:] == ids[1:]
    payload = _plan_on(case, new_revision)
    assert (payload["stale"], payload["review_segment_count"]) == (False, 0)
    entry = {item["id"]: item for item in payload["items"]}[new_ids[0]]
    assert entry["annotation"] is not None
    assert entry["speech_xml"] == (
        f'<segment id="{new_ids[0]}"><em>calm</em>{SENTENCES[0]}</segment>'
    )


@pytest.mark.parametrize(
    ("entry", "locked"),
    [
        # Someone gave the block another delivery in the plan.
        ("<em>warm</em>", False),
        # The plan says what the source said, and was told to keep it.
        ("<em>cross</em>", True),
    ],
)
def test_markup_the_source_changed_needs_review_where_the_plan_said_otherwise(
    case, entry, locked
):
    revision, ids = _rebuild(case, _first_with("<em>cross</em>"))
    case["revision_id"], case["segment_ids"] = revision, ids
    _adopt_xml_plan(case, {0: entry}, locked=locked)
    new_revision, new_ids = _rebuild(case, _first_with("<em>calm</em>"), force_new=True)
    assert new_ids[0] != ids[0] and new_ids[1:] == ids[1:]
    payload = _plan_on(case, new_revision)
    assert [item["id"] for item in payload["review_segments"]] == [new_ids[0]]
    # Neither the old entry nor the source's new markup became the entry.
    assert new_ids[0] not in {item["id"] for item in payload["items"]}


@pytest.mark.parametrize(
    ("before", "after"), [(None, "<em>calm</em>"), ("<em>cross</em>", None)]
)
def test_markup_the_source_added_or_dropped_needs_review(case, before, after):
    revision, ids = _rebuild(case, _first_with(before))
    case["revision_id"], case["segment_ids"] = revision, ids
    _adopt_xml_plan(case)
    new_revision, new_ids = _rebuild(case, _first_with(after), force_new=True)
    assert new_ids[0] != ids[0] and new_ids[1:] == ids[1:]
    payload = _plan_on(case, new_revision)
    assert [item["id"] for item in payload["review_segments"]] == [new_ids[0]]


def test_no_plan_is_carried_when_no_entry_is(case):
    revision, ids = _rebuild(case, [_record(index, "<em>cross</em>") for index in range(3)])
    case["revision_id"], case["segment_ids"] = revision, ids
    adopted = _adopt_xml_plan(case, dict.fromkeys(range(3), "<em>cross</em>"), locked=True)
    new_revision, new_ids = _rebuild(
        case, [_record(index, "<em>calm</em>") for index in range(3)], force_new=True
    )
    assert not set(new_ids) & set(ids)
    assert _plan_on(case, new_revision) is None
    # The start then asks about the plan the earlier revision adopted.
    with case["services"]["database"].session() as session:
        missing = plans.missing_speaker_plan(session, new_revision, {"casting_enabled": True})
    assert missing is not None and missing["plan_id"] == adopted["id"]


def test_a_copy_onto_a_revision_prepared_again_judges_as_the_store_did(case):
    # docs/speech-performance.md says so: preparing again carries every entry
    # that still holds, so a revision it left without a plan has none that a
    # copy could carry either, though its blocks have a lineage. The copy
    # starts unanalysed, whether the text was kept or is wholly new.
    revision, ids = _rebuild(case, [_record(index, "<em>cross</em>") for index in range(3)])
    case["revision_id"], case["segment_ids"] = revision, ids
    adopted = _adopt_xml_plan(case, dict.fromkeys(range(3), "<em>cross</em>"), locked=True)
    new_revision, new_ids = _rebuild(
        case, [_record(index, "<em>calm</em>") for index in range(3)], force_new=True
    )
    assert _plan_on(case, new_revision) is None
    assert all(_lineage(case, new_revision).values())
    case["revision_id"], case["segment_ids"] = new_revision, new_ids
    copied = create(case, annotation_format="xml", copy_from_id=adopted["id"])
    assert (copied["copied_count"], copied["skipped_count"]) == (0, 3)

    other_revision, other_ids = _rebuild(
        case,
        [
            "A wholly new line, said aloud.",
            "Nothing in this source matches the earlier speech plan.",
        ],
        force_new=True,
    )
    assert not any(_lineage(case, other_revision).values())
    case["revision_id"], case["segment_ids"] = other_revision, other_ids
    fresh = create(case, annotation_format="xml", copy_from_id=adopted["id"])
    assert fresh["copied_count"] == 0


@pytest.mark.parametrize("own", ["<em>cross</em>", None])
def test_a_block_whose_markup_stayed_keeps_its_entry_under_its_new_id(case, own):
    revision, ids = _rebuild(case, _first_with(own))
    case["revision_id"], case["segment_ids"] = revision, ids
    _adopt_xml_plan(case, {0: "<em>warm</em>"}, locked=True)
    # Only the paragraph break changed, so the block is new and says the same.
    new_revision, new_ids = _rebuild(
        case, _first_with(own, paragraph_break_after=True), force_new=True
    )
    assert new_ids[0] != ids[0] and new_ids[1:] == ids[1:]
    payload = _plan_on(case, new_revision)
    assert (payload["stale"], payload["review_segment_count"]) == (False, 0)
    entry = {item["id"]: item for item in payload["items"]}[new_ids[0]]
    assert entry["annotation"]["locked"] is True
    assert entry["speech_xml"] == (
        f'<segment id="{new_ids[0]}"><em>warm</em>{SENTENCES[0]}</segment>'
    )


def test_an_added_block_needs_review_and_leaves_the_plan_stale(case):
    revision, ids = _rebuild(case, SENTENCES)
    case["revision_id"], case["segment_ids"] = revision, ids
    _adopted_xml(case)
    new_revision, new_ids = _rebuild(
        case,
        [*SENTENCES, "A new closing sentence was added by the editor."],
        force_new=True,
    )
    payload = _plan_on(case, new_revision)
    assert payload["stale"] is True
    assert payload["review_segment_count"] == 1
    assert [item["id"] for item in payload["review_segments"]] == [new_ids[3]]


def test_a_removed_block_needs_no_review(case):
    revision, ids = _rebuild(case, SENTENCES)
    case["revision_id"], case["segment_ids"] = revision, ids
    _adopted_xml(case)
    new_revision, new_ids = _rebuild(case, [SENTENCES[0], SENTENCES[2]], force_new=True)
    payload = _plan_on(case, new_revision)
    assert payload["stale"] is False
    assert payload["review_segment_count"] == 0


def test_a_block_cut_in_two_needs_review_on_both_halves(case):
    revision, ids = _rebuild(case, SENTENCES)
    case["revision_id"], case["segment_ids"] = revision, ids
    _adopted_xml(case)
    new_revision, new_ids = _rebuild(
        case,
        [SENTENCES[0], SENTENCES[1], "Membership doubled", "soon afterwards."],
        force_new=True,
    )
    payload = _plan_on(case, new_revision)
    assert {item["id"] for item in payload["review_segments"]} == set(new_ids[2:])


def test_a_legacy_plan_keeps_its_annotations_on_kept_blocks(case):
    revision, ids = _rebuild(case, SENTENCES)
    case["revision_id"], case["segment_ids"] = revision, ids
    adopted = _adopted(case)
    new_revision, new_ids = _rebuild(case, SENTENCES, force_new=True)
    assert new_ids == ids
    payload = _plan_on(case, new_revision)
    items = {item["id"]: item for item in payload["items"]}
    source = {item["id"]: item for item in adopted["items"]}
    for block_id in ids:
        assert items[block_id]["annotation"] == source[block_id]["annotation"]


def test_a_saved_selection_stays_on_a_kept_block(case):
    revision, ids = _rebuild(case, SENTENCES)
    saved = _save_selection(case, ids[0])
    new_revision, new_ids = _rebuild(case, SENTENCES, force_new=True)
    assert new_ids == ids
    current = _selection(case, ids[0])
    assert current is not None and current.revision == saved.revision


def test_a_saved_selection_follows_a_changed_block(case):
    revision, ids = _rebuild(case, SENTENCES)
    saved = _save_selection(case, ids[0], alias="First voice")
    new_revision, new_ids = _rebuild(
        case, [SENTENCES[0].replace("rejected", "refused"), *SENTENCES[1:]], force_new=True
    )
    copied = _selection(case, new_ids[0])
    assert copied is not None and copied.binding == saved.binding


def test_a_block_joined_from_two_selections_takes_none(case):
    revision, ids = _rebuild(case, SENTENCES)
    _save_selection(case, ids[0], alias="First voice")
    _save_selection(case, ids[1], alias="Second voice")
    new_revision, new_ids = _rebuild(
        case, [SENTENCES[0] + " " + SENTENCES[1], SENTENCES[2]], force_new=True
    )
    assert _selection(case, new_ids[0]) is None


def test_the_speaker_plan_acknowledgement_follows(case):
    revision, ids = _rebuild(case, SENTENCES)
    case["revision_id"], case["segment_ids"] = revision, ids
    adopted = _adopted_xml(case)
    with case["services"]["database"].session() as session:
        for plan in session.scalars(
            select(m.PerformancePlan).where(m.PerformancePlan.plan_revision_id == revision)
        ):
            session.delete(plan)
    with case["services"]["database"].session() as session:
        plans.waive_speaker_plan(session, revision, adopted["id"])
    new_revision, _ = _rebuild(
        case, [SENTENCES[0], SENTENCES[1], "Membership doubled."], force_new=True
    )
    with case["services"]["database"].session() as session:
        assert plans.speaker_plan_waiver(session, new_revision) == adopted["id"]


def test_the_speaker_plan_acknowledgement_is_asked_again_for_new_text(case):
    revision, ids = _rebuild(case, SENTENCES)
    case["revision_id"], case["segment_ids"] = revision, ids
    adopted = _adopted_xml(case)
    with case["services"]["database"].session() as session:
        for plan in session.scalars(
            select(m.PerformancePlan).where(m.PerformancePlan.plan_revision_id == revision)
        ):
            session.delete(plan)
    with case["services"]["database"].session() as session:
        plans.waive_speaker_plan(session, revision, adopted["id"])
    new_revision, _ = _rebuild(
        case,
        [
            "A wholly new line, said “Bah!” aloud.",
            "Nothing in this source matches the earlier speech plan.",
        ],
        force_new=True,
    )
    assert not any(_lineage(case, new_revision).values())
    with case["services"]["database"].session() as session:
        assert plans.speaker_plan_waiver(session, new_revision) is None


def test_written_by_an_edit(case):
    assert not written_by_an_edit({})
    assert not written_by_an_edit(None)
    assert not written_by_an_edit({"action": "prepare"})
    assert written_by_an_edit({"action": "split"})
    assert written_by_an_edit({"reason": "edit_copy"})


def _fresh_session(case, name):
    response = case["client"].post(
        "/api/v1/sessions",
        json={"name": name, "workflow_kind": "audiobook"},
        headers=case["headers"],
    )
    assert response.status_code == 201, response.get_json()
    return response.get_json()["id"]


def test_a_plan_stored_twice_is_judged_as_a_plan_stored_once(case):
    from pandrator.web.audiobook_generation_preparation import _preservation_reason
    from pandrator.web.workflow_generation_binding import _subtitle_plan_state

    records = [{"text": text} for text in SENTENCES]
    judged = {}
    for label, stores in (("once", 1), ("twice", 2)):
        session_id = _fresh_session(case, f"Judged {label} {case['session_id']}")
        revision_id = None
        for _ in range(stores):
            revision_id, _ids = case["services"]["workflow_handlers"]._store_generation_plan(
                session_id, records, settings={}, force_new=revision_id is not None
            )
        source = SimpleNamespace(
            role="prepared_text",
            state="current",
            session_id=session_id,
            metadata_json={"segmentation": {"policy_applied": True}},
        )
        with case["services"]["database"].session() as session:
            revision = session.get(m.GenerationPlanRevision, revision_id)
            preservation = _preservation_reason(session, revision, source)
            subtitle = _subtitle_plan_state(session, session_id, "", "")
        path = case["services"]["paths"].uploads / f"{session_id}.json"
        path.write_text("[]", encoding="utf-8")
        case["services"]["artifacts"].register(
            path, kind="json", role="prepared_text", session_id=session_id
        )
        resolved = case["services"]["workflows"].resolve_stage(session_id, "generate_audio")
        generation = case["services"]["generation"]
        calls = []
        with patch.object(
            generation,
            "plan_refresher",
            side_effect=lambda *args, seen=calls: seen.append(args),
        ):
            prepared = generation.prepare_start(session_id)
        generation.cleanup_prepared_start(prepared)
        judged[label] = (
            preservation,
            subtitle[1],
            resolved.payload.get("speech_plan_revision_id"),
            bool(calls),
        )
        revision_seen = subtitle[0]
    assert judged["twice"] == judged["once"] == (None, None, None, True)
    assert revision_seen


def test_history_names_a_preparation_and_keeps_its_origin(case):
    revision, ids = _rebuild(case, SENTENCES)
    new_revision, _ = _rebuild(case, SENTENCES, force_new=True)
    history = revision_history(case["services"]["database"], case["session_id"])
    entry = next(item for item in history["items"] if item["id"] == new_revision)
    assert entry["summary"] == "Prepare speech plan again"
    assert entry["origin"] == "automatic"


# A block edited by hand keeps its edits and its take while the source still has
# the text it was prepared from.

SPOKEN = "The request was turned down."
EDITED_TEXT = "The request was refused outright."


def _block(case, block_id):
    with case["services"]["database"].session() as session:
        block = plan_blocks.block_by_id(session, block_id)
        session.expunge(block)
        return block


def _edit(case, block_id, **changes):
    """Edit one block through the segment edit service; return its ID after."""
    revision = _block(case, block_id).revision
    return case["services"]["generation"].update_segment(block_id, revision, changes)["id"]


def _voiced(case, block_id):
    """Give the block a completed take, as generation leaves it."""
    with case["services"]["database"].session() as session:
        plan_blocks.block_by_id(session, block_id).status = "completed"
        take = m.AudioTake(
            generation_segment_id=block_id, kind="tts", status="completed", is_active=True
        )
        session.add(take)
        session.flush()
        return take.id


def _take(case, take_id):
    with case["services"]["database"].session() as session:
        take = session.get(m.AudioTake, take_id)
        return take.generation_segment_id, take.status


def test_a_reviewed_spoken_form_keeps_its_block_and_take(case):
    _, ids = _rebuild(case, SENTENCES)
    edited = _edit(case, ids[0], optimized_text=SPOKEN)
    # What an LLM optimization and an earlier merge leave beside the spoken form.
    evidence = {"model": "a-model", "decisions": [{"source": "rejected"}]}
    merged = {"parent_segment_ids": ["old-1", "old-2"], "removed_boundary_before": None}
    plan = {**_block(case, edited).speech_plan_json, **evidence, **merged}
    _set_block(case, edited, speech_plan_json=plan)
    take = _voiced(case, edited)

    revision, new_ids = _rebuild(case, SENTENCES, force_new=True)
    assert new_ids == [edited, *ids[1:]]
    assert _lineage(case, revision) == {block_id: [block_id] for block_id in new_ids}
    kept = _block(case, edited)
    assert (kept.optimized_text, kept.optimization_status) == (SPOKEN, "reviewed")
    assert kept.speech_plan_json == plan
    assert _take(case, take) == (edited, "completed")

    # With another speaker it is a new block, which still has the spoken form
    # but names no block it was not made from.
    other_speaker = [{"text": SENTENCES[0], "speaker": "B"}, *SENTENCES[1:]]
    _, new_ids = _rebuild(case, other_speaker, force_new=True)
    assert new_ids[0] != edited and new_ids[1:] == ids[1:]
    new = _block(case, new_ids[0])
    assert (new.speaker, new.optimized_text) == ("B", SPOKEN)
    assert (new.optimization_status, new.optimization_reviewed) == ("reviewed", True)
    assert new.speech_plan_json.items() >= {**evidence, "compiled_text": SPOKEN}.items()
    assert not new.speech_plan_json.keys() & merged.keys()


def test_a_hand_edited_text_survives_every_later_preparation(case):
    _, ids = _rebuild(case, SENTENCES)
    edited = _edit(case, ids[0], text=EDITED_TEXT)
    take = _voiced(case, edited)
    # The block after it is cut again in the same preparation.
    joined = [SENTENCES[0], f"{SENTENCES[1]} {SENTENCES[2]}"]
    revision, new_ids = _rebuild(case, joined, force_new=True)
    assert new_ids[0] == edited
    assert _lineage(case, revision)[edited] == [edited]
    assert _parent_links(case, new_ids[1]) == {ids[1], ids[2]}
    assert _take(case, take) == (edited, "completed")

    # Two revisions list the block now, so a second edit writes a successor
    # whose own history starts at the first edit.
    again = _edit(case, edited, text="The request was refused at once.")
    assert again != edited
    again = _edit(case, again, optimized_text=SPOKEN)
    _, new_ids = _rebuild(case, joined, force_new=True)
    assert new_ids[0] == again

    # A new block made for another speaker has no history of its own at all.
    other_speaker = [{"text": SENTENCES[0], "speaker": "B"}, joined[1]]
    _, new_ids = _rebuild(case, other_speaker, force_new=True)
    assert new_ids[0] != again
    last, after = _rebuild(case, other_speaker, force_new=True)
    assert after == new_ids
    block = _block(case, after[0])
    assert (block.text, block.optimized_text) == ("The request was refused at once.", SPOKEN)

    # Up to 0.20.3+fork.2 a preparation kept the edits and noted no source text.
    with case["services"]["database"].session() as session:
        prepared = session.get(m.GenerationPlanRevision, last)
        prepared.operation_json = {
            key: value for key, value in prepared.operation_json.items() if key != "prepared_from"
        }
    again = _edit(case, after[0], text="It was refused.")
    again = _edit(case, again, text="It was refused at once.")
    take = _voiced(case, again)
    _, new_ids = _rebuild(case, other_speaker, force_new=True)
    assert new_ids == [again, after[1]]
    assert _take(case, take) == (again, "completed")


def test_a_source_that_has_the_edited_text_keeps_the_block(case):
    _, ids = _rebuild(case, SENTENCES)
    edited = _edit(case, ids[0], text=EDITED_TEXT)
    take = _voiced(case, edited)
    # A sentence added before it, so the block is not the first one any more.
    _, new_ids = _rebuild(case, ["A new opening.", EDITED_TEXT, *SENTENCES[1:]], force_new=True)
    assert new_ids[1:] == [edited, *ids[1:]]
    assert _take(case, take) == (edited, "completed")

    # Also when the text before the edit takes the place of the next sentence:
    # the edit is not written over that line of the source.
    _rebuild(case, ["Something else entirely."], force_new=True)
    _, ids = _rebuild(case, SENTENCES, force_new=True)
    edited = _edit(case, ids[0], text=EDITED_TEXT)
    source = [EDITED_TEXT, SENTENCES[0], SENTENCES[2]]
    _, new_ids = _rebuild(case, source, force_new=True)
    assert (new_ids[0], new_ids[2]) == (edited, ids[2])
    assert [_block(case, block_id).text for block_id in new_ids] == source


def test_an_edit_the_source_has_taken_over_is_no_edit_any_more(case):
    def topology(revision, **operation):
        return case["services"]["generation"].revise_topology(
            case["session_id"], revision, operation
        )

    first, ids = _rebuild(case, SENTENCES)
    edited = _edit(case, ids[1], text=EDITED_TEXT)
    taken_over, new_ids = _rebuild(
        case, [SENTENCES[0], EDITED_TEXT, *SENTENCES[1:]], force_new=True
    )
    assert new_ids == [ids[0], edited, new_ids[2], ids[2]]

    # The line the block was once made from is a block of its own now, and the
    # old edit is not written over it.
    revision, after = _rebuild(case, SENTENCES, force_new=True)
    assert after == [ids[0], new_ids[2], ids[2]]
    topology(revision, action="restore", target_revision_id=taken_over)
    source = [*SENTENCES[:2], "An entirely new ending."]
    revision, after = _rebuild(case, source, force_new=True)
    assert [_block(case, block_id).text for block_id in after] == source
    assert _revision(case, revision).operation_json["prepared_from"] == {}

    # An edit made after that is one of the text the source has now, also when
    # another block was cut in two since.
    restored = topology(revision, action="restore", target_revision_id=taken_over)
    cut = topology(
        restored["plan_revision_id"],
        action="split",
        segment_id=restored["segment_ids"][0],
        cursor=len("The request"),
    )
    again = _edit(case, cut["segment_ids"][2], text="It was refused outright.")
    take = _voiced(case, again)
    source = [SENTENCES[0], EDITED_TEXT, *SENTENCES[1:]]
    for _ in range(2):
        revision, after = _rebuild(case, source, force_new=True)
        assert after[1:] == [again, new_ids[2], ids[2]]
        assert _revision(case, revision).operation_json["prepared_from"] == {again: EDITED_TEXT}
    assert _take(case, take) == (again, "completed")

    # The same when the block is written anew with the source's text, here for
    # another speaker.
    topology(revision, action="restore", target_revision_id=first)
    speaker_b = {"text": EDITED_TEXT, "speaker": "B"}
    _rebuild(case, [SENTENCES[0], speaker_b, *SENTENCES[1:]], force_new=True)
    revision, after = _rebuild(case, SENTENCES, force_new=True)
    assert [_block(case, block_id).text for block_id in after] == SENTENCES

    # The revision from before the source took the edit over still has it as an
    # edit of the line it was made on.
    topology(revision, action="restore", target_revision_id=first)
    _, after = _rebuild(case, SENTENCES, force_new=True)
    assert after == [ids[0], edited, ids[2]]


def test_blocks_edited_to_read_as_the_next_one_keep_their_places(case):
    _, ids = _rebuild(case, SENTENCES)
    edited = [_edit(case, ids[at], text=SENTENCES[at + 1]) for at in (0, 1)]
    takes = {block_id: _voiced(case, block_id) for block_id in (*edited, ids[2])}
    _, new_ids = _rebuild(case, SENTENCES, force_new=True)
    assert new_ids == [*edited, ids[2]]
    assert all(_take(case, take)[0] == block_id for block_id, take in takes.items())

    # The edited block's sentence is gone from the source. The next block keeps
    # its own place and spoken form, though both read the same now.
    _rebuild(case, ["Something else entirely."], force_new=True)
    _, ids = _rebuild(case, SENTENCES, force_new=True)
    _voiced(case, _edit(case, ids[0], text=SENTENCES[1]))
    reviewed = _edit(case, ids[1], optimized_text=SPOKEN)
    take = _voiced(case, reviewed)
    _, new_ids = _rebuild(case, SENTENCES[1:], force_new=True)
    assert new_ids == [reviewed, ids[2]]
    assert _block(case, new_ids[0]).optimized_text == SPOKEN
    assert _take(case, take) == (reviewed, "completed")

    # So does a block further on whose edit the source has taken over.
    _rebuild(case, ["Something else entirely."], force_new=True)
    _, ids = _rebuild(case, SENTENCES, force_new=True)
    _edit(case, ids[0], text=SENTENCES[1])
    adopted = _edit(case, ids[2], text=EDITED_TEXT)
    _, new_ids = _rebuild(case, [SENTENCES[1], EDITED_TEXT], force_new=True)
    assert new_ids == [ids[1], adopted]

    # Two blocks have the same edit and the source takes over one of them. The
    # other one keeps its place, its edit and its take.
    _rebuild(case, ["Something else entirely."], force_new=True)
    _, ids = _rebuild(case, SENTENCES, force_new=True)
    edited = _edit(case, ids[0], text=EDITED_TEXT)
    take = _voiced(case, edited)
    adopted = _edit(case, ids[2], text=EDITED_TEXT)
    _, new_ids = _rebuild(case, [*SENTENCES[:2], EDITED_TEXT], force_new=True)
    assert new_ids == [edited, ids[1], adopted]
    assert _block(case, edited).text == EDITED_TEXT
    assert _take(case, take) == (edited, "completed")


def test_what_the_source_says_now_wins_over_an_edit(case):
    changed = SENTENCES[0].replace("rejected", "declined")
    spoken = {"text": SENTENCES[0], "tts_optimized_sentence": "Its own words."}
    markup = _record(0, "<em>cross</em>")
    for record, text, optimized in (
        (changed, changed, None),
        (spoken, SENTENCES[0], "Its own words."),
        (markup, SENTENCES[0], None),
    ):
        for edit in ({"text": EDITED_TEXT}, {"optimized_text": SPOKEN}):
            _, ids = _rebuild(case, SENTENCES, force_new=True)
            edited = _edit(case, ids[0], **edit)
            _voiced(case, edited)
            revision, new_ids = _rebuild(case, [record, *SENTENCES[1:]], force_new=True)
            assert new_ids[0] != edited and new_ids[1:] == ids[1:]
            assert _lineage(case, revision)[edited] == [new_ids[0]]
            block = _block(case, new_ids[0])
            assert (block.text, block.optimized_text) == (text, optimized)
            assert "compiled_text" not in block.speech_plan_json
            assert ("speech_xml" in block.speech_plan_json) == (record is markup)
            assert _takes_of(case, new_ids[0]) == []
            # The next round starts from blocks without edits.
            _rebuild(case, ["Something else entirely."], force_new=True)


def test_a_stale_spoken_form_is_not_carried(case):
    _, ids = _rebuild(case, SENTENCES)
    prepared = _block(case, ids[0])
    stale = _edit(case, ids[0], optimized_text=SPOKEN)
    _set_block(case, stale, optimization_source_hash="0" * 64)
    _, new_ids = _rebuild(case, SENTENCES, force_new=True)
    assert new_ids[0] != stale and new_ids[1:] == ids[1:]
    first = _block(case, new_ids[0])
    assert (first.optimized_text, first.optimization_status) == (None, "not_requested")
    assert first.speech_plan_json == prepared.speech_plan_json

    # Neither is a spoken form nobody reviewed, or one that comes with markup.
    markup = {**first.speech_plan_json, "speech_xml": "<speak>Before.</speak>"}
    for changes in ({"optimization_status": "optimized"}, {"speech_plan_json": markup}):
        _, ids = _rebuild(case, ["Something else entirely."], force_new=True)
        _, ids = _rebuild(case, SENTENCES, force_new=True)
        block_id = _edit(case, ids[0], optimized_text=SPOKEN)
        _set_block(case, block_id, **changes)
        _, new_ids = _rebuild(case, SENTENCES, force_new=True)
        assert new_ids[0] != block_id and new_ids[1:] == ids[1:]
        assert _block(case, new_ids[0]).optimized_text is None


def _takes_of(case, block_id):
    with case["services"]["database"].session() as session:
        return list(
            session.scalars(
                select(m.AudioTake.id).where(m.AudioTake.generation_segment_id == block_id)
            )
        )


def _spoken_form(case, ids):
    return _edit(case, ids[0], optimized_text=SPOKEN)


def _manual_pause(case, ids, pause=2000):
    return _edit(case, ids[0], silence_after_ms=pause)


@pytest.mark.parametrize("pause", [2000, 0])
def test_a_manual_pause_keeps_its_block_and_take(case, pause):
    _, ids = _rebuild(case, SENTENCES)
    prepared = _block(case, ids[0]).silence_after_ms
    edited = _manual_pause(case, ids, pause)
    assert edited == ids[0]
    take = _voiced(case, edited)
    count = _block_count(case)
    _, new_ids = _rebuild(case, SENTENCES, force_new=True)
    assert new_ids == [edited, *ids[1:]]
    assert _block_count(case) == count
    after = _block(case, edited)
    assert after.silence_after_ms == pause
    assert after.speech_plan_json["silence_override_ms"] == pause
    assert after.speech_plan_json[PAUSE_BEFORE_OVERRIDE_KEY] == prepared
    assert _take(case, take) == (edited, "completed")


@pytest.mark.parametrize("markup", [None, "<em>cross</em>"])
def test_an_edited_block_whose_other_content_changed_keeps_its_edits(case, markup):
    _, ids = _rebuild(case, SENTENCES)
    prepared = _block(case, ids[0]).silence_after_ms
    edited = _spoken_form(case, ids)
    _voiced(case, edited)
    edited = _manual_pause(case, [edited])
    _, new_ids = _rebuild(case, _first_with(markup, speaker="B"), force_new=True)
    assert new_ids[0] not in (ids[0], edited)
    assert new_ids[1:] == ids[1:]
    block = _block(case, new_ids[0])
    assert block.speaker == "B"
    assert block.silence_after_ms == 2000
    assert block.speech_plan_json["silence_override_ms"] == 2000
    # Clearing the manual pause gives back the pause the block was prepared with.
    assert block.speech_plan_json[PAUSE_BEFORE_OVERRIDE_KEY] == prepared
    if markup is None:
        assert (block.optimized_text, block.optimization_status) == (SPOKEN, "reviewed")
        assert block.speech_plan_json["compiled_text"] == SPOKEN
    else:
        # The markup was made for the text; the spoken form is not carried onto it.
        assert block.optimized_text is None
        assert "compiled_text" not in block.speech_plan_json
    assert _takes_of(case, new_ids[0]) == []


def test_a_record_with_its_own_pause_or_spoken_form_wins(case):
    _, ids = _rebuild(case, SENTENCES)
    prepared = _block(case, ids[0])
    edited = _manual_pause(case, ids)
    _, paused_ids = _rebuild(
        case, [{"text": SENTENCES[0], "silence_after_ms": 500}, *SENTENCES[1:]], force_new=True
    )
    assert paused_ids[0] != edited
    paused = _block(case, paused_ids[0])
    assert paused.silence_after_ms == 500
    assert paused.speech_plan_json["silence_override_ms"] == 500
    assert PAUSE_BEFORE_OVERRIDE_KEY not in paused.speech_plan_json
    # A pause the record supplied is no owner's edit: records without one give
    # the block its prepared pause back.
    _, unpaused_ids = _rebuild(case, SENTENCES, force_new=True)
    unpaused = _block(case, unpaused_ids[0])
    assert unpaused.silence_after_ms == prepared.silence_after_ms
    assert "silence_override_ms" not in unpaused.speech_plan_json
    assert PAUSE_BEFORE_OVERRIDE_KEY not in unpaused.speech_plan_json
    assert unpaused.speech_plan_json == prepared.speech_plan_json

    _, ids = _rebuild(case, SENTENCES, force_new=True)
    edited = _spoken_form(case, ids)
    _, spoken_ids = _rebuild(
        case,
        [{"text": SENTENCES[0], "tts_optimized_sentence": "Its own words."}, *SENTENCES[1:]],
        force_new=True,
    )
    assert spoken_ids[0] != edited
    spoken = _block(case, spoken_ids[0])
    assert (spoken.optimized_text, spoken.optimization_status) == ("Its own words.", "optimized")
    assert "compiled_text" not in spoken.speech_plan_json


def test_a_reviewed_llm_spoken_form_keeps_its_extra_plan_metadata_and_take(case):
    from pandrator.web.block_content import block_content_hash

    _, ids = _rebuild(case, SENTENCES)
    edited = _spoken_form(case, ids)
    topology_keys = {
        "parent_segment_id": "seg-old-1",
        "parent_segment_ids": ["seg-old-1"],
        "parent_revision_id": "rev-old-1",
        "parent_revision_ids": ["rev-old-1"],
        "parent_speech_plan_ids": ["plan-old-1"],
        "removed_boundary_before": True,
    }
    extra_plan = {
        **(_block(case, edited).speech_plan_json or {}),
        **topology_keys,
        "version": 1,
        "status": "reviewed",
        "compiled_text": SPOKEN,
        "reviewed": True,
        "model": "gpt-5-mini",
        "mode_requested": "guarded",
        "prompt_revision": "v3",
        "decisions": [{"kind": "pronunciation", "source": "rejected", "spoken": "refused"}],
        "validation": {"passed": True},
    }
    _set_block(case, edited, speech_plan_json=extra_plan)
    with case["services"]["database"].session() as session:
        [content_row] = plan_blocks.content_rows(session, [edited])
        plan_blocks.block_by_id(session, edited).content_hash = block_content_hash(content_row)
    take = _voiced(case, edited)

    # Identical re-prepare keeps the block ID, its completed take, its LLM metadata,
    # and its existing topology keys so block_content_hash still matches.
    _, kept_ids = _rebuild(case, SENTENCES, force_new=True)
    assert kept_ids == [edited, *ids[1:]]
    assert _take(case, take) == (edited, "completed")
    kept = _block(case, edited)
    for key in ("model", "mode_requested", "prompt_revision", "decisions", "validation"):
        assert kept.speech_plan_json[key] == extra_plan[key]
    for key, value in topology_keys.items():
        assert kept.speech_plan_json[key] == value

    # When another content field (speaker) changes, the new block deep-copies all
    # non-pause, non-markup plan metadata without clobbering its own pause_kind,
    # without copying record-supplied silence_override_ms (without PAUSE_BEFORE_OVERRIDE_KEY),
    # and with all stale topology keys stripped.
    prepared_pause_kind = (_block(case, edited).speech_plan_json or {}).get("pause_kind")
    other_pause_kind = "chapter" if prepared_pause_kind != "chapter" else "paragraph"
    _set_block(
        case,
        edited,
        speech_plan_json={
            **extra_plan,
            "pause_kind": other_pause_kind,
            "silence_override_ms": 450,
        },
    )
    _, replaced_ids = _rebuild(
        case,
        [{"text": SENTENCES[0], "speaker": "B"}, *SENTENCES[1:]],
        force_new=True,
    )
    assert replaced_ids[0] not in (ids[0], edited)
    replaced = _block(case, replaced_ids[0])
    for key in ("model", "mode_requested", "prompt_revision", "decisions", "validation"):
        assert replaced.speech_plan_json[key] == extra_plan[key]
    assert replaced.speech_plan_json["decisions"] is not extra_plan["decisions"]
    assert replaced.speech_plan_json.get("pause_kind") == prepared_pause_kind
    assert "silence_override_ms" not in replaced.speech_plan_json
    assert PAUSE_BEFORE_OVERRIDE_KEY not in replaced.speech_plan_json
    assert "speech_xml" not in replaced.speech_plan_json
    for key in topology_keys:
        assert key not in replaced.speech_plan_json


def test_a_pause_set_by_hand_over_a_supplied_one_is_kept_once_the_source_has_none(case):
    _, ids = _rebuild(
        case, [{"text": SENTENCES[0], "silence_after_ms": 500}, *SENTENCES[1:]]
    )
    edited = _manual_pause(case, ids, 1200)
    assert _block(case, edited).speech_plan_json[PAUSE_BEFORE_OVERRIDE_KEY] == 500
    _, new_ids = _rebuild(case, SENTENCES, force_new=True)
    assert _block(case, new_ids[0]).speech_plan_json["silence_override_ms"] == 1200


def test_manual_pause_keeps_unchanged_block_and_updates_baseline_on_reinsert(case):
    _, ids = _rebuild(case, SENTENCES, settings={"sentence_silence_ms": 250})
    assert _block(case, ids[0]).silence_after_ms == 250
    edited = _manual_pause(case, ids, 2000)
    assert _block(case, edited).speech_plan_json[PAUSE_BEFORE_OVERRIDE_KEY] == 250

    # Prepared pause setting changes 250 -> 700 ms: unchanged block stays kept
    # using its old baseline for comparison.
    _, kept_ids = _rebuild(
        case, SENTENCES, settings={"sentence_silence_ms": 700}, force_new=True
    )
    assert kept_ids[0] == edited
    kept = _block(case, edited)
    assert kept.silence_after_ms == 2000
    assert kept.speech_plan_json[PAUSE_BEFORE_OVERRIDE_KEY] == 250

    # When another content field (speaker) changes, the newly inserted block
    # preserves the manual pause while recording the new 700 ms prepared baseline.
    _, inserted_ids = _rebuild(
        case,
        [{"text": SENTENCES[0], "speaker": "B"}, *SENTENCES[1:]],
        settings={"sentence_silence_ms": 700},
        force_new=True,
    )
    assert inserted_ids[0] != edited
    inserted = _block(case, inserted_ids[0])
    assert inserted.speaker == "B"
    assert inserted.silence_after_ms == 2000
    assert inserted.speech_plan_json["silence_override_ms"] == 2000
    assert inserted.speech_plan_json[PAUSE_BEFORE_OVERRIDE_KEY] == 700


# Segment narration writes the scene marks into each record's speech plan; the
# store keeps them on the blocks, where the pause resolver reads them.

SCENE_AUDIO = {
    "paragraph_silence_ms": 700,
    "sentence_silence_ms": 250,
    "chapter_silence_ms": 3000,
    "scene_silence_ms": 2000,
    "scene_heading_silence_ms": 1500,
}


def test_prepared_scene_marks_reach_the_stored_blocks_and_their_pauses(case):
    from pandrator.logic.text_preprocessor import preprocess_text
    from pandrator.web.speech_boundaries import BoundaryBlock, block_pause

    with patch(
        "pandrator.logic.text_preprocessor.sentence_segmenter.split_text",
        side_effect=lambda paragraph: [paragraph],
    ):
        prepared = preprocess_text(
            "The door closed.\n\n***\n\nDawn — The Great Hall\n\nShe sat down.\n\n\n\nHe left.",
            {
                "language": "en",
                "max_sentence_length": 200,
                "enable_nemo_normalization": False,
                "enable_sentence_appending": True,
                "audiobook_preparation": True,
                "audiobook_dialogue_flow": "off",
                "tts_service": "XTTS",
            },
        )
    _, ids = _rebuild(case, prepared, settings={"paragraph_silence_ms": 700})

    blocks = [_block(case, block_id) for block_id in ids]
    assert [block.text for block in blocks] == [
        "The door closed.",
        "Dawn — The Great Hall.",
        "She sat down.",
        "He left.",
    ]
    marks = [
        {key: value for key, value in block.speech_plan_json.items() if key.startswith("scene_")}
        for block in blocks
    ]
    assert marks == [
        {"scene_break_after": True},
        {"scene_heading": True},
        {"scene_break_after": True},
        {},
    ]
    pauses = [
        block_pause(BoundaryBlock.from_row(block), None, before_marker=False, audio=SCENE_AUDIO)
        for block in blocks
    ]
    # Each mark raises the paragraph pause to its own; the last block keeps the
    # paragraph pause.
    assert pauses == [
        SCENE_AUDIO["scene_silence_ms"],
        SCENE_AUDIO["scene_heading_silence_ms"],
        SCENE_AUDIO["scene_silence_ms"],
        SCENE_AUDIO["paragraph_silence_ms"],
    ]


def test_a_record_that_gains_a_scene_mark_is_the_only_new_block(case):
    _, ids = _rebuild(case, SENTENCES)

    _, new_ids = _rebuild(
        case,
        [
            SENTENCES[0],
            {"text": SENTENCES[1], "speech_plan": {"scene_break_after": True}},
            SENTENCES[2],
        ],
        force_new=True,
    )

    assert (new_ids[0], new_ids[2]) == (ids[0], ids[2])
    assert new_ids[1] != ids[1]
    assert _block(case, new_ids[1]).speech_plan_json["scene_break_after"] is True
    assert "scene_break_after" not in _block(case, new_ids[0]).speech_plan_json
    assert "scene_break_after" not in _block(case, new_ids[2]).speech_plan_json


def test_segment_narration_records_carry_the_scene_marks(tmp_path):
    """Segment narration of an audiobook with the default settings marks the source's breaks."""
    from pandrator.logic import text_preprocessor
    from pandrator.web.workflow_source import segment_narration

    def split(text):
        return [part for part in text.replace(". ", ".\n").split("\n") if part]

    with (
        # NeMo and the neural splitter are not in every test environment.
        patch.object(
            text_preprocessor.nemo_normalizer, "normalize_text_for_tts", lambda text, _l, **_kw: text
        ),
        patch.object(text_preprocessor.sentence_segmenter, "is_available", return_value=False),
        patch.object(text_preprocessor.sentence_segmenter, "split_text", side_effect=split),
    ):
        records = segment_narration(
            text="The door closed.\n\n***\n\nDawn — The Great Hall\n\nShe sat down.\n\n\n\nHe left.",
            source_path=tmp_path / "book.txt",
            settings={},
            captured_tts={},
            budget={"target_chars": 350},
            source_language="en",
            workflow_kind="audiobook",
            supplied_markup={},
            characters=None,
            text_pipeline_cache_path=tmp_path / "cache" / "text-pipeline.sqlite3",
        )

    assert [(record["original_sentence"], record.get("speech_plan")) for record in records] == [
        ("The door closed.", {"scene_break_after": True}),
        ("Dawn — The Great Hall.", {"scene_heading": True}),
        ("She sat down.", {"scene_break_after": True}),
        ("He left.", None),
    ]


# Re-preparation carries an old scene mark onto a same-text row that has none of its own.
# A break placed before a heading the rule found in place must not stay when preparation
# puts the opening's break elsewhere (7-A1, F14).

OPENING_TEXTS = [
    "The scene ends.",
    "Three days later.",
    "Draconia.",
    "Anna — The Hall.",
    "She walked in.",
]


def _marked_records(**marks):
    """The five opening texts, each with the speech plan marks given by index."""
    return [
        {"text": text, **({"speech_plan": marks[str(index)]} if str(index) in marks else {})}
        for index, text in enumerate(OPENING_TEXTS)
    ]


def _scene_marks(case, block_ids):
    return [
        {
            key: value
            for key, value in (_block(case, block_id).speech_plan_json or {}).items()
            if key in {"scene_break_after", "scene_heading"}
        }
        for block_id in block_ids
    ]


def test_an_old_break_before_a_heading_the_rule_found_is_not_carried_to_a_second_opening(case):
    # In place only the dashed row is a heading, so the break sits on the name row before it.
    _, ids = _rebuild(
        case,
        _marked_records(**{"2": {"scene_break_after": True}, "3": {"scene_heading": True}}),
    )
    assert _scene_marks(case, ids)[2:4] == [{"scene_break_after": True}, {"scene_heading": True}]
    # Prepared again, "Three days later" opens the scene and the rows after it continue it:
    # the opening's break is on the block before the first row.
    revision, new_ids = _rebuild(
        case,
        _marked_records(**{"0": {"scene_break_after": True}, "1": {"scene_heading": True}}),
        force_new=True,
    )
    marks = _scene_marks(case, new_ids)
    assert marks[0] == {"scene_break_after": True}
    assert marks[1] == {"scene_heading": True}
    assert "scene_break_after" not in marks[2], "a second break for the one opening"
    assert "scene_heading" not in marks[3], "a second heading for the one opening"
    assert sum("scene_break_after" in mark for mark in marks) == 1
    assert sum("scene_heading" in mark for mark in marks) == 1
    # A block whose mark changes is written anew, as any mark change at preparation is;
    # the lineage names it as the old block's successor, which carries the old take over.
    lineage = _lineage(case, revision)
    for index in (2, 3):
        assert new_ids[index] != ids[index]
        assert lineage[ids[index]] == [new_ids[index]]


def test_an_old_break_is_carried_when_the_heading_after_it_is_still_a_heading(case):
    _, ids = _rebuild(
        case,
        _marked_records(**{"2": {"scene_break_after": True}, "3": {"scene_heading": True}}),
    )
    _, new_ids = _rebuild(case, _marked_records(**{"3": {"scene_heading": True}}), force_new=True)
    assert _scene_marks(case, new_ids)[2:4] == [{"scene_break_after": True}, {"scene_heading": True}]


def test_an_old_break_with_no_heading_after_it_is_carried_as_before(case):
    # A break a proposal or a hand mark set has no rule opening after it.
    _, ids = _rebuild(case, _marked_records(**{"2": {"scene_break_after": True}}))
    _, new_ids = _rebuild(case, _marked_records(**{"0": {"scene_break_after": True}}), force_new=True)
    marks = _scene_marks(case, new_ids)
    assert marks[0] == {"scene_break_after": True} and marks[2] == {"scene_break_after": True}


def test_a_cleared_mark_keeps_its_block_and_take_when_prepared_again(case):
    # A cleared mark is stored as false; preparing again gives the same row with no mark,
    # which must still be the old block, take and all.
    _, ids = _rebuild(case, _marked_records(**{"2": {"scene_break_after": True}}))
    block_id = _edit(case, ids[2], scene_break_after=False)
    assert block_id == ids[2]
    assert _scene_marks(case, [block_id]) == [{"scene_break_after": False}]
    take_id = _voiced(case, block_id)
    _, new_ids = _rebuild(case, _marked_records(), force_new=True)
    assert new_ids[2] == block_id
    assert _take(case, take_id) == (block_id, "completed")
    assert _scene_marks(case, [block_id]) == [{"scene_break_after": False}]


def _records(texts, **marks):
    return [
        {"text": text, **({"speech_plan": marks[str(index)]} if str(index) in marks else {})}
        for index, text in enumerate(texts)
    ]


def _remove(case, revision, block_id):
    with case["services"]["database"].session() as session:
        session.execute(
            update(m.generation_revision_blocks_table)
            .where(
                m.generation_revision_blocks_table.c.revision_id == revision,
                m.generation_revision_blocks_table.c.block_id == block_id,
            )
            .values(removed=True)
        )


def test_the_block_after_an_old_break_is_the_next_one_the_revision_lists(case):
    # The rule read no removed row, so its break sits on "Draconia." with the removed
    # aside between it and the heading; preparing again drops that pair as well.
    texts = [*OPENING_TEXTS[:3], "An aside.", *OPENING_TEXTS[3:]]
    revision, ids = _rebuild(
        case,
        _records(texts, **{"2": {"scene_break_after": True}, "4": {"scene_heading": True}}),
    )
    _remove(case, revision, ids[3])
    _, new_ids = _rebuild(
        case,
        _records(texts, **{"0": {"scene_break_after": True}, "1": {"scene_heading": True}}),
        force_new=True,
    )
    marks = _scene_marks(case, new_ids)
    assert "scene_break_after" not in marks[2]
    assert "scene_heading" not in marks[4]


def test_hand_marks_away_from_the_prepared_opening_are_carried(case):
    # A break and a heading set by hand on rows preparation does not judge as an opening.
    _, ids = _rebuild(
        case,
        _marked_records(**{"1": {"scene_break_after": True}, "2": {"scene_heading": True}}),
    )
    _, new_ids = _rebuild(case, _marked_records(), force_new=True)
    assert _scene_marks(case, new_ids)[1:3] == [
        {"scene_break_after": True},
        {"scene_heading": True},
    ]
    assert new_ids[1:3] == ids[1:3]


def test_an_old_rule_s_second_heading_of_a_run_is_not_carried(case):
    # The rule before runs were one opening marked both rows of a run as headings.
    texts = ["The scene ends.", "Saturday Afternoon — Anna.", "Monday Morning — Bob.", "She sat."]
    _, ids = _rebuild(
        case,
        _records(
            texts,
            **{
                "0": {"scene_break_after": True},
                "1": {"scene_heading": True},
                "2": {"scene_heading": True},
            },
        ),
    )
    _, new_ids = _rebuild(
        case,
        _records(texts, **{"0": {"scene_break_after": True}, "1": {"scene_heading": True}}),
        force_new=True,
    )
    marks = _scene_marks(case, new_ids)
    assert marks[:3] == [{"scene_break_after": True}, {"scene_heading": True}, {}]


def test_a_cleared_mark_stays_cleared_when_preparation_marks_the_row_again(case):
    _, ids = _rebuild(case, _marked_records(**{"0": {"scene_break_after": True}}))
    block_id = _edit(case, ids[0], scene_break_after=False)
    take_id = _voiced(case, block_id)
    _, new_ids = _rebuild(
        case, _marked_records(**{"0": {"scene_break_after": True}}), force_new=True
    )
    assert _scene_marks(case, new_ids)[:1] == [{"scene_break_after": False}]
    assert new_ids[0] == block_id
    assert _take(case, take_id) == (block_id, "completed")


def test_reprepare_carries_the_other_scene_mark_when_preparation_sets_one_on_the_same_block(case):
    # A block can carry both scene_heading and scene_break_after: if preparation sets one
    # of them, the other mark carried from the previous revision must survive.
    texts = ["Intro.", "Saturday Afternoon — Anna.", "Next scene."]
    _, ids = _rebuild(
        case,
        _records(texts, **{"1": {"scene_heading": True, "scene_break_after": True}}),
    )
    _, new_ids = _rebuild(
        case,
        _records(texts, **{"1": {"scene_heading": True}}),
        force_new=True,
    )
    assert _scene_marks(case, new_ids)[1] == {"scene_heading": True, "scene_break_after": True}
    assert new_ids[1] == ids[1]

    # And vice versa: preparation setting scene_break_after must not drop a manual scene_heading.
    _, new_ids_2 = _rebuild(
        case,
        _records(texts, **{"1": {"scene_break_after": True}}),
        force_new=True,
    )
    assert _scene_marks(case, new_ids_2)[1] == {"scene_heading": True, "scene_break_after": True}
    assert new_ids_2[1] == ids[1]


def test_reprepare_keeps_scene_marks_after_a_one_paragraph_scene(case):
    # Row 0 was already a prepared heading, Row 1 is a one-paragraph scene carrying
    # scene_break_after, and Row 2 is a hand-marked heading not matched by preparation.
    texts = ["Monday — Anna.", "She walked out.", "Later that night.", "The rain began."]
    _, ids = _rebuild(
        case,
        _records(
            texts,
            **{
                "0": {"scene_heading": True},
                "1": {"scene_break_after": True},
                "2": {"scene_heading": True},
            },
        ),
    )
    _, new_ids = _rebuild(
        case,
        _records(texts, **{"0": {"scene_heading": True}}),
        force_new=True,
    )
    assert _scene_marks(case, new_ids)[:3] == [
        {"scene_heading": True},
        {"scene_break_after": True},
        {"scene_heading": True},
    ]
    assert new_ids[:3] == ids[:3]


def test_reviewed_spoken_form_carry_does_not_leak_dropped_scene_marks(case):
    # Blocks 2 and 3 carry reviewed spoken forms AND old in-place marks that re-preparation
    # drops when the scene opens at block 1 instead: spoken forms survive while dropped marks go.
    import hashlib

    _, ids = _rebuild(
        case,
        _marked_records(**{"2": {"scene_break_after": True}, "3": {"scene_heading": True}}),
    )
    with case["services"]["database"].session() as session:
        for index, spoken in ((2, "Dra-co-nia."), (3, "Saturday afternoon, Anna.")):
            block = plan_blocks.block_by_id(session, ids[index])
            block.optimized_text = spoken
            block.optimization_status = "reviewed"
            block.optimization_reviewed = True
            block.optimization_model = "test-model"
            block.optimization_source_hash = hashlib.sha256(
                block.text.encode("utf-8")
            ).hexdigest()

    _, new_ids = _rebuild(
        case,
        _marked_records(**{"0": {"scene_break_after": True}, "1": {"scene_heading": True}}),
        force_new=True,
    )
    marks = _scene_marks(case, new_ids)
    assert "scene_break_after" not in marks[2]
    assert "scene_heading" not in marks[3]
    assert _block(case, new_ids[2]).optimized_text == "Dra-co-nia."
    assert _block(case, new_ids[3]).optimized_text == "Saturday afternoon, Anna."
