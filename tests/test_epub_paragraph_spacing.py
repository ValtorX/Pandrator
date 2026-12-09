import os
import tempfile
import unittest
from unittest.mock import patch

from ebooklib import epub

from pandrator.logic.source_cleaning.deterministic import extract_clean_epub
from pandrator.logic.source_cleaning.deterministic.parser import (
    EPUBHTMLParser,
    unpack_epub_structure,
)
from pandrator.logic.text_preprocessor import preprocess_text

CHAPTER_BODY = """
  <div id="chapter-wrapper">
    <p id="first-paragraph">First ordinary paragraph cites
      <a href="notes.xhtml#note-1" epub:type="noteref">1</a>.</p>
    <div id="nested-wrapper">
      <p id="second-paragraph">Second ordinary paragraph remains separate.</p>
    </div>
    <p id="scene-ornament">***</p>
    <p id="third-paragraph">Third ordinary paragraph remains separate.</p>
  </div>
"""
SETTINGS = {
    "language": "en",
    "max_sentence_length": 200,
    "enable_sentence_splitting": True,
    "enable_sentence_appending": False,
    "enable_nemo_normalization": False,
    "tts_service": "XTTS",
    "source_file": "fixture.epub",
    "audiobook_preparation": True,
    "audiobook_dialogue_flow": "auto",
}


def _prepare(text):
    with patch(
        "pandrator.logic.text_preprocessor.sentence_segmenter.split_text",
        side_effect=lambda paragraph: [paragraph],
    ):
        return preprocess_text(text, SETTINGS)


class EpubParagraphSpacingTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

    def _write_epub(self, body: str = CHAPTER_BODY) -> str:
        epub_path = os.path.join(self.temp_dir.name, "Paragraph Spacing.epub")
        book = epub.EpubBook()
        book.set_identifier("paragraph-spacing-fixture")
        book.set_title("Paragraph Spacing Fixture")
        book.set_language("en")

        chapter = epub.EpubHtml(title="Chapter One", file_name="chapter.xhtml", lang="en")
        chapter.content = f"<html><body>{body}</body></html>"

        notes = epub.EpubHtml(title="Notes", file_name="notes.xhtml", lang="en")
        notes.content = """
        <html><body>
          <aside id="note-1" epub:type="footnote">
            1. Invented footnote target resolves once.
          </aside>
        </body></html>
        """

        book.add_item(chapter)
        book.add_item(notes)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.toc = [
            epub.Link("chapter.xhtml", "Chapter One", "chapter-one"),
            epub.Link("notes.xhtml", "Notes", "notes"),
        ]
        book.spine = ["nav", chapter, notes]

        epub.write_epub(epub_path, book)
        return epub_path

    def test_structural_empty_blocks_do_not_create_scene_gaps(self):
        epub_path = self._write_epub()
        structure = unpack_epub_structure(epub_path)
        chapter_blocks = structure["parsed_documents"]["chapter.xhtml"]["blocks"]
        self.assertTrue(
            any(not block["text"].strip() and block["id"] for block in chapter_blocks)
        )

        extracted = extract_clean_epub(epub_path)

        self.assertIn(
            "Second ordinary paragraph remains separate.\n\n***\n\n"
            "Third ordinary paragraph remains separate.",
            extracted,
        )
        self.assertNotRegex(extracted, r"\n{4,}")
        self.assertEqual(extracted.count("Invented footnote target resolves once."), 1)
        self.assertIn("[Footnote: Invented footnote target resolves once.]", extracted)

        segments = _prepare(extracted)

        # The ornament is not voiced; the paragraph before it carries the break.
        self.assertEqual(
            [
                (segment["original_sentence"], segment.get("speech_plan"))
                for segment in segments[-2:]
            ],
            [
                ("Second ordinary paragraph remains separate.", {"scene_break_after": True}),
                ("Third ordinary paragraph remains separate.", None),
            ],
        )
        self.assertNotIn("***.", [segment["original_sentence"] for segment in segments])

    def test_a_horizontal_rule_is_a_scene_break(self):
        for rule in ("<hr/>", "<hr>", '<hr class="scene"/>'):
            with self.subTest(rule=rule):
                extracted = extract_clean_epub(
                    self._write_epub(f"<p>First scene ends.</p>{rule}<p>Second scene opens.</p>")
                )

                self.assertIn("First scene ends.\n\n***\n\nSecond scene opens.", extracted)
                segments = _prepare(extracted)
                self.assertNotIn("***.", [segment["original_sentence"] for segment in segments])
                self.assertEqual(
                    [
                        (segment["original_sentence"], segment.get("speech_plan"))
                        for segment in segments
                        if " scene " in segment["original_sentence"]
                    ],
                    [
                        ("First scene ends.", {"scene_break_after": True}),
                        ("Second scene opens.", None),
                    ],
                )

    def test_a_rule_and_an_ornament_paragraph_are_not_voiced_outside_audiobooks(self):
        extracted = extract_clean_epub(
            self._write_epub(
                "<p>First scene ends.</p><hr/><p>Second scene opens.</p>"
                "<p>* * *</p><p>Third scene opens.</p>"
            )
        )
        self.assertIn("***", extracted)
        with patch(
            "pandrator.logic.text_preprocessor.sentence_segmenter.split_text",
            side_effect=lambda paragraph: [paragraph],
        ):
            segments = preprocess_text(extracted, {**SETTINGS, "audiobook_preparation": False})
        spoken = [segment["original_sentence"] for segment in segments]
        self.assertEqual(
            [text for text in spoken if " scene " in text],
            ["First scene ends.", "Second scene opens.", "Third scene opens."],
        )
        self.assertFalse(any("*" in text for text in spoken))

    def test_a_page_break_rule_is_not_a_scene_break(self):
        for attributes in (
            'class="pagebreak"',
            'class="pb"',
            'class="pagenum"',
            'epub:type="pagebreak"',
            'role="doc-pagebreak"',
        ):
            with self.subTest(attributes=attributes):
                extracted = extract_clean_epub(
                    self._write_epub(
                        f"<p>Page one ends.</p><hr {attributes}/><p>Page two starts.</p>"
                    )
                )

                self.assertIn("Page one ends.\n\nPage two starts.", extracted)
                self.assertNotIn("***", extracted)

    def test_a_rule_inside_a_block_ends_it_and_the_block_resumes_after_it(self):
        parser = EPUBHTMLParser("chapter.xhtml")
        parser.feed("<div><p>Before the rule.<hr/>After the rule.</p><hr><p>End.</p></div>")
        parser.close()

        self.assertEqual(
            [(block["tag"], block["text"]) for block in parser.blocks],
            [
                ("p", "Before the rule."),
                ("hr", "***"),
                ("p", "After the rule."),
                ("hr", "***"),
                ("p", "End."),
            ],
        )
        # A rule sits inside the blocks that hold it, after the ones before it.
        paths = [block["element_path"] for block in parser.blocks]
        self.assertEqual(paths[1][:-1], paths[0])
        self.assertEqual(len(paths[3]), 2)
        self.assertEqual(sorted(paths[3:]), paths[3:])


class HorizontalRuleParserTests(unittest.TestCase):
    @staticmethod
    def blocks(html):
        parser = EPUBHTMLParser("chapter.xhtml")
        parser.feed(html)
        parser.close()
        return parser

    def test_a_rule_keeps_its_id_and_its_classes_are_counted(self):
        parser = self.blocks(
            '<p>One.</p><hr id="scene-2" class="ornament"/><p>Two.</p>'
            '<hr id="page-7" class="pagebreak"/><p>Three.</p>'
        )

        rule = parser.blocks[parser.ids["scene-2"]]
        self.assertEqual(
            (rule["tag"], rule["id"], rule["nested_ids"]), ("hr", "scene-2", ["scene-2"])
        )
        # A page-break rule makes no block; its id is carried by the next block.
        self.assertEqual(parser.blocks[parser.ids["page-7"]]["text"], "Three.")
        self.assertEqual(parser.classes["ornament"], 1)
        self.assertEqual(parser.classes["pagebreak"], 1)

    def test_a_rule_inside_a_page_label_element_is_not_a_scene_break(self):
        for wrapper in (
            '<span class="pagenum">',
            '<span epub:type="pagebreak">',
            '<span role="doc-pagebreak">',
        ):
            with self.subTest(wrapper=wrapper):
                parser = self.blocks(f"<p>One.</p><div>{wrapper}<hr/></span></div><p>Two.</p>")

                self.assertNotIn("hr", [block["tag"] for block in parser.blocks])

    def test_a_rule_between_the_paragraphs_of_a_page_break_wrapper_is_a_scene_break(self):
        # Some EPUBs put a whole chapter in ``<div class="pagebreak">``; its rule is a scene
        # break, as its prose is prose.
        for wrapper in ("div", "section"):
            with self.subTest(wrapper=wrapper):
                parser = self.blocks(
                    f'<{wrapper} class="pagebreak"><p>One.</p><hr/><p>Two.</p></{wrapper}>'
                )
                self.assertEqual(
                    [(block["tag"], block["text"]) for block in parser.blocks],
                    [("p", "One."), ("hr", "***"), ("p", "Two.")],
                )

    def test_a_rule_alone_in_a_page_break_wrapper_or_with_a_page_class_is_not_a_scene_break(self):
        for html in (
            '<p>One.</p><div class="pagebreak"><hr/></div><p>Two.</p>',
            '<p>One.</p><div class="pb"><hr/></div><p>Two.</p>',
            '<div class="pagebreak"><p>One.</p><hr class="pagebreak"/><p>Two.</p></div>',
            # Before the wrapper's first block the rule would open the chapter.
            '<div class="pagebreak"><hr/><p>One.</p></div>',
        ):
            with self.subTest(html=html):
                self.assertNotIn("hr", [block["tag"] for block in self.blocks(html).blocks])

    def test_a_rule_in_an_aside_or_a_table_cell_is_not_a_scene_break(self):
        for html in (
            "<aside><p>Note one.</p><hr/><p>Note two.</p></aside>",
            "<table><tr><td><p>Cell one.</p><hr/><p>Cell two.</p></td></tr></table>",
            "<table><tr><th>Head<hr/>More</th></tr></table>",
        ):
            with self.subTest(html=html):
                self.assertNotIn("hr", [block["tag"] for block in self.blocks(html).blocks])

    def test_a_rule_opening_a_notes_section_is_not_a_scene_break(self):
        for html in (
            '<p>Body.</p><section epub:type="endnotes"><hr/><ol><li>Note.</li></ol></section>',
            '<p>Body.</p><section role="doc-endnotes"><hr/><p>Note.</p></section>',
            '<p>Body.</p><div class="footnotes"><hr/><ol><li>Note.</li></ol></div>',
            '<p>Body.</p><div class="rearnotes"><hr/><p>Note.</p></div>',
            '<p>Body.</p><hr class="footnote-sep"/><p>Note.</p>',
            '<p>Body.</p><hr class="endnote-rule"/><p>Note.</p>',
            '<p>Body.</p><hr role="doc-footnote"/><p>Note.</p>',
            '<p>Body.</p><hr epub:type="endnote"/><p>Note.</p>',
        ):
            with self.subTest(html=html):
                self.assertNotIn("hr", [block["tag"] for block in self.blocks(html).blocks])


class EpubPreparationParityTests(unittest.TestCase):
    """An EPUB `<hr>` and a point-of-view name, prepared and read by the in-place rule (V1)."""

    setUp = EpubParagraphSpacingTests.setUp
    _write_epub = EpubParagraphSpacingTests._write_epub

    def test_preparation_and_the_in_place_rule_agree_on_an_epub_except_where_documented(self):
        from pandrator.logic.scene_breaks import SceneRow, detect_scene_breaks

        extracted = extract_clean_epub(
            self._write_epub(
                "<p>First scene ends here.</p><hr/><p>Second scene opens here.</p>"
                "<p>Draconia</p><p>She walked into the hall.</p>"
                "<p>Saturday Afternoon — Anna</p><p>The third scene opens here.</p>"
            )
        )
        rows = [row for row in _prepare(extracted) if "Chapter" not in row["original_sentence"]]
        prepared = {
            (row["original_sentence"], key)
            for row in rows
            for key in (row.get("speech_plan") or {})
        }
        found = detect_scene_breaks(
            SceneRow(str(index), index, "paragraph", row["original_sentence"])
            for index, row in enumerate(rows)
        )
        by_id = {str(index): row["original_sentence"] for index, row in enumerate(rows)}
        in_place = {(by_id[block_id], key) for block_id, key in found.marks()}
        # The `<hr>` row is a separator preparation drops, leaving its break on the block
        # before; the point-of-view name reads as an undashed heading on the source line only.
        self.assertNotIn("***.", by_id.values())
        self.assertEqual(
            prepared - in_place,
            {
                ("First scene ends here.", "scene_break_after"),
                ("Second scene opens here.", "scene_break_after"),
                ("Draconia.", "scene_heading"),
            },
        )
        self.assertEqual(
            in_place & prepared,
            {
                ("She walked into the hall.", "scene_break_after"),
                ("Saturday Afternoon — Anna.", "scene_heading"),
            },
        )
        self.assertEqual(in_place - prepared, set())


if __name__ == "__main__":
    unittest.main()
