# Audiobook workflow

For narrator-plus-character casting, use the `multivoice-audiobooks` guide.
Start with `pandrator_get_voice_setup` and the revision-guarded
`pandrator_configure_voice_setup` mode switch. The earlier audiobook setup
tools remain available for compatibility. Compiler inspection is available
through `pandrator_preview_speech_segment`; no performance draft is needed.

An audiobook session starts from an uploaded, downloaded, deliberately reused,
or inline text source. For short text supplied directly by the user, use
`pandrator_create_text_source` to create and attach a managed UTF-8 source
without first writing a temporary host file. Its normal stages are:

1. **Clean source** — deterministic extraction with optional agent-assisted
   cleanup, producing reviewable clean text.
2. **Segment narration** — editable generation segments controlling text
   boundaries and pauses.
3. **Optimize narration** — optional, separate before-and-after text revision.
4. **Generate audio** — reviewable narration takes. Missing preparation may be
   included by an exact workflow plan.
5. **Assemble** — select takes and construct the intended audio sequence.
6. **Export** — package assembled audio with format, metadata, and cover choices.
   Before executing an export plan, read its `export_audio`: the assembled
   version it will use, or the `candidates` to choose from. A named `version`
   whose `assembly_id` is null (audio with no assembly record) is not bound to
   the export: if another assembly completes before the export runs, the
   export may use that one instead, so do not assemble between planning and
   executing. Each version says
   `run_exportable`: only a run where it is true can be named. Pick a candidate
   whose `run_exportable` is true and plan again with its `generation_run_id`
   (and its `audio_version_side`, when it has one: `before` and `after` are a
   recast run's two assemblies). For a candidate whose run is not exportable,
   read its `run_status`: wait for a `running`, `queued`, `pausing` or `pause_requested` run (or
   resume a `paused` one), then read again; complete a `partial` run with a
   regenerate that names it; for any other status, or when none of these is
   possible, ask the user before removing the assembly with
   `pandrator_delete_output` (permanent). For a candidate with no run, ask
   the user before removing the assemblies they do not want with
   `pandrator_delete_output` (permanent), then plan again and read
   the new plan's `export_audio`. A plan that names a regenerate run reports it
   under `chosen_run`; when `chosen_run.output_generation_run_id` is set, that
   run holds the audio: choose it only when `chosen_run.output_run_exportable`
   is true, and otherwise treat it as a non-exportable run by its
   `output_run_status`. With `current_recordings=true` the status is `named`
   when that audio exists and `will_be_made` when the export assembles it first.

Whole-document speech optimization and generation-time batch optimization are
alternative places to perform the same kind of transformation. Review the plan
and avoid enabling both unintentionally.

Session settings writes are revision guarded. Use
`pandrator_patch_session_settings` for ordinary partial edits: it shallow-merges
the submitted top-level fields into the stored override, leaves omitted fields
in place, and replaces nested values as whole fields. Use
`pandrator_update_session_settings` only when the complete override should be
replaced; omitted overrides are removed. Neither operation copies inherited
defaults, and an explicit `null` remains a stored value.

PDF layout/OCR, EPUB spine and navigation handling, deterministic and optional
model-assisted cleanup, artifacts, and narration segmentation are described in
the public [document-ingestion reference](https://github.com/lukaszliniewicz/Pandrator/blob/main/docs/reference/document-ingestion.md).
Cleanup may be app-executed through Pandrator's configured provider or passive:
the MCP host model can claim six sequential PDF/EPUB editorial phases, return
typed proposal decisions and bounded operations, and let Pandrator validate and
materialize `clean_text`. Passive cleanup has no provider token/iteration
budget; `evidence_limit` is a transport bound, default 500 and maximum 2,000.

For passive cleanup, create `pandrator_create_source_cleaning_dispatch_run`,
poll its durable preparation, then claim and submit phases sequentially. The
source must already be a managed, attached PDF or EPUB. It may be reused from
`pandrator_list_sources` or imported from an operator-approved named root with
`pandrator_browse_local_sources` and `pandrator_import_local_source`. Continue
with the normal workflow plan only after the final cleaned-text artifact is
selected.

Speech optimization can also be passive. After `prepared_text` or `clean_text`
exists, create a speech-optimization dispatch run, claim its sequential units,
and return one optimized text for every `unit_id`. Pandrator uses no LLM
provider or token budget and materializes the result as `tts_optimized` before
generation. Prefer this whole-document route when review is important; use
generation-time optimization only when final segment context is required, and
avoid enabling both accidentally.

Speaker/dialogue annotation specifically requires the **prepared_text JSON**
artifact. Set `annotation_mode=speakers` and `annotation_only=true` to retain
the exact words. Plain `clean_text` remains eligible for ordinary text cleanup,
but cannot supply structured speech-plan units.

Generation can send narration text to a configured TTS provider. Cleanup or
optimization can send text to an LLM provider. A useful plan therefore states
which provider receives which data before execution. Generated takes and final
exports are different artifacts; generation does not imply final assembly.

For deterministic speech-block review, use `pandrator_list_generation_segments`
to inspect provenance, alignment groups, and the active plan revision. Apply
The list is short by default: 25 blocks, each with its chosen take
(`effective_take`). Give `segment_ids` with `view="full"` or `fields=["takes"]`
to see every take of a block, and `view="full"` for voices and provenance. Apply
only typed immutable topology edits with
`pandrator_revise_speech_block_plan` (split, merge, restore, or resegment), then follow
its next action to re-list the new revision. To find what needs a look, list with
`view="review", doubtful_only=true`: blocks cut inside a sentence, with a long
pause inside, very short, or flagged, with their times, pauses and why each
block starts where it does.

Use `pandrator_update_generation_segment` for a single wording change or
`removed=true` to exclude a block from synthesis; `removed=false` restores it.
For up to 100 edits, `pandrator_update_generation_segments` accepts
`updates: [{id, revision, changes}]` and applies them atomically. Read current
row revisions first. These edits preserve source subtitles and audio history,
and invalidate the speech-plan review. Re-read the content signature and review
the exact resulting plan before generation. Blocks you did not edit keep their
IDs, through splits and merges too. An edited block can come back with a new ID,
named by `previous_segment_id`, and a warning says why:
`speech_plan_revision_forked` means the revision was reviewed or used, so the
edit was written to a new revision; `speech_plan_segment_replaced` means an
earlier revision still lists the block, so the edit wrote a successor in the
same revision. The speaker plan is judged on its own: its entry follows the
edited block, and the plan stays current when every edited block still fits.

A block's manual pause is set with `silence_after_ms` (0 to 60000 ms) and cleared
with `clear_silence_after=true`, in a batch too (an explicit `silence_after_ms:
null` in a batch also clears), so the pause rules apply again. A pause-only change
keeps the block ID, the revision and its audio: re-assemble the run to hear it. A
reviewed plan still reads as unreviewed until it is reviewed again.

Scene breaks are marked the same way, in place. `pandrator_preview_scene_breaks`
lists the separator rows (`* * *` and other ornament lines) and heading-style rows
("Saturday Afternoon — Anna.") of the active speech plan, the block before each
opening that gets the break, and the openings skipped after a chapter title; it
writes nothing. Check the list, then call `pandrator_mark_scene_breaks` with its
`detection_hash` and a new idempotency key: every block keeps its ID, takes, take
reuse and speaker plan, and re-assembly gives `scene_silence_ms` after each break
block and `scene_heading_silence_ms` after each heading. Marking clears the
revision's speech plan review, which is given again by reviewing it. A stale hash is refused
with `scene_breaks_changed`; preview again. In place the rule finds only headings with a
spaced dash (and no lower-case word after it); a heading marked without one is listed under
`unmatched_headings` and left as it is, as is a row an earlier version marked as a second
heading of a run (clear its mark on the segment if it should not take a heading pause). An item
with `cleared: true` was cleared on purpose: the preview's mark next action puts its opening's
`segment_id` in `skip_openings`; take it out to mark it again (an id that is not an opening of
the preview is refused). A mark cleared after the preview stales its `detection_hash`. An item with `manual_pause_overrides: true` has a manual
pause that wins over the mark; clear it (`clear_silence_after`) for the mark to count. Clear a wrong mark with
`scene_break_after=false` or `scene_heading=false` on the segment update tools
(true sets one by hand), alone or with the pause; with any other change it is
refused.

Where the source marks no scene change at all, `pandrator_propose_scene_breaks`
(optionally `first_chapter` and `last_chapter`) queues a job that asks the app's
configured LLM provider and default model which rows open a new scene. The rows'
text (up to 1,200 characters a row) is sent to that third-party provider, which
may cost; the job writes no mark and no pause. Chapter k starts at the k-th
chapter title row, rows before the first belong to chapter 1, and a book without
chapter titles is one chapter. A new request replaces the listed proposals (only
the latest request is listed), so mark the ones you want before asking for
another range. Follow its work reference with
`pandrator_get_work`, then `pandrator_preview_scene_breaks`: `proposals` lists each
proposed opening with the block before it, the model's reason and a `skipped`
reason where it cannot be accepted, and `proposal_set` gives the job, its status
and what to do next (ask again after an edit, a failure or a cancel). Call
`pandrator_mark_scene_breaks` with `proposal_job_id` (the preview's
`proposal_set.job_id`) and the `segment_id` of each acceptable proposal to accept
in `accepted_proposals`; only those are marked, as `scene_break_after` on the
block before the opening, and a proposal that is not named changes nothing. An id
that is not a current, acceptable proposal of that finished request refuses the
call with `scene_break_proposals_changed` and writes nothing. Without a provider
and default model the request is refused with `llm_provider_required`.

For dependent split/merge edits, use `pandrator_revise_speech_block_plan_batch`
with references to preceding results. If an application response times out,
inspect speech-plan status, then replay the exact original request with the
same idempotency key to recover its receipt. A timeout does not prove rollback.

Split and merge preserve exact speaker/narrator spans and delivery markup.
Plain speech wording changes keep their generated markup in sync. Wording
changes to blocks with authored speaker or delivery markup are rejected by
plain text updates; clear and reapply those annotations explicitly first.
For a larger repair, use `action=resegment` with 1–100 contiguous `segment_ids`
in reading order. Choose `max_chars` (40–4,000; default 300), or explicit
`boundaries`: increasing Unicode code-point offsets into the selected texts
joined with one space. An empty boundary list merges the range. The range is
limited to 24,000 characters and must have matching display/speech text and
speaker, voice and language overrides. Keep chapter headings outside it.

Resegmentation creates an inactive draft with a before/after preview and source
offset lineage. Inspect that revision, then use `action=restore` with its
`target_revision_id` to adopt it. Adoption checks that the original plan has
not changed and the session is idle. Drafts cannot be generated directly.
This operation changes boundaries, not wording: correct invented punctuation
separately. Unchanged blocks outside the range retain take lineage; affected
blocks need generation and fresh performance review. A new performance plan
can use `copy_from_id` to retain annotations on demonstrably unchanged blocks.
If trimming would discard a vocal event, the edit is rejected for explicit repair.

Performance previews report the generation revision and source artifact. Verify
these before generation: creating a later optimized artifact does not select it
as the generation source automatically.

## Optional contextual performance

After selecting the accepted speech plan, `pandrator_create_performance_plan`
adds a separate draft of delivery directions, not another text rewrite. Keep its
default `annotation_format=xml`: such a draft carries the speakers of the adopted
plan. A `pssml` draft holds directions only and is refused over a plan that says
who speaks. Use `mode=passive`
to claim/submit bounded performance batches in the MCP host, `mode=llm` for a
queued configured-provider job, or `mode=manual` for explicit annotation edits.
The planner sees surrounding semantic text and should intervene sparsely. It
must not merge, split, rewrite or add spoken content. For narration, supply a
stable narrator description and optional scene/chapter guidance rather than
assigning an independent emotion to every sentence.

Inspect `pandrator_get_performance_plan` and
`pandrator_preview_performance_plan` before adopting the saved version with
`pandrator_adopt_performance_plan`. Phrase anchors target the exact accepted
spoken text, including pronunciation changes. Manual locks survive reanalysis;
adopted plans require an editable copy before changing them. Analysis does not
adopt itself or start speech synthesis. The separate pronunciation optimisation
option remains independent.

General direction and Gemini before/after text context also work without this
pass. Generation freezes the adopted annotations and context. Vocalizations are
off by default; no previous generated audio is used as an implicit voice prompt.
After a text edit, an adopted plan is judged block by block: unchanged blocks
keep their directions, and so does an edited block whose change stays inside one
stretch of its markup, away from a spoken line's edges (any boundary inside a
line, such as an event or control, is an edge too), adds no text or words right
beside an event or control (not even by rewording the word there, as "Hello" to
"Hi, hello"), and adds, removes or replaces no quotation mark anywhere in the
block, with or without a spoken line, in either annotation format (a change
whose span merely includes an existing mark counts too, as do two edits on
either side of one saved together; a single quote counts unless it sits inside a
word of a space-separated script, so an edit that moves it into or out of a word
counts too; a dash that opens a line, as dialogue does in Polish, Spanish,
Russian or French, counts as a quotation mark, and a dash inside narration does
not). A plan made before Pandrator recorded each block's speaker, language, node
kind and section needs review for every block after any change to the revision,
a voice or pause change included, in a project copy too: the copy rebuilds each
entry from the current block, so keeping an old one would hide a speaker change.
Otherwise only a block whose markup no longer fits, or
whose speaker, language, node kind or section changed, needs a fresh performance
review; a run that includes it is refused naming it, and a run without it can
start. Recast, workflow checks and voiceover regroup or repair are refused while
any block of the revision needs review. An edited attribution keeps the speaker
the plan chose. `pandrator_get_performance_plan` reports
`changed_segment_count`, `review_segment_count` and `review_segments` (first 20,
with 0-based `ordinal`; the refusal counts blocks from 1) for an adopted plan on
the selected revision. Phrase editing, the starting markup of a split, merge or
re-segmentation, and the plan's own segment preview still need a plan that fits
the whole revision, so copy and adopt it first; the blocks a split or merge
makes then need fresh performance review. Automatic split/regroup passes are
disabled while performance or semantic context is enabled.

## Multiple voices and audio drama

Read `voice-casting` and `generation-controls` before preparing a cast audiobook.
These guides cover voice discovery/design, persistent character identities,
compact speech XML, and dialogue-only annotation that preserves accepted text.
Speech directions are optional and independent of assigning multiple voices.
