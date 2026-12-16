"""Offline regression tests: run python3 -m unittest discover -s scripts -p 'test_*.py'."""
import unittest
from unittest.mock import patch
import update_data as collector


class UpdatedNewsTests(unittest.TestCase):
    def build(self, raw, old=None, translations=None, parts=None):
        with patch.object(collector, "translation_available", return_value=True), \
             patch.object(collector, "translate_block", return_value=("Патч", "test")), \
             patch.object(collector, "translate_many", return_value=parts or ["Исправлена ошибка."]) as translate:
            result = collector.build_items([raw], old or {}, translations or {})
            return result[0], translate

    def test_same_gid_changed_body_is_translated_again(self):
        raw = {"gid": "1", "date": 100, "title": "Patch", "contents": "<p>Fixed a bug.</p>"}
        first, _ = self.build(raw)
        changed = {**raw, "contents": "<p>Fixed a bug.</p><p>Added new vacuum pump fixes.</p>"}
        updated, translate = self.build(changed, {"1": first}, parts=["Исправлена ошибка.", "Добавлены исправления насоса."])
        translate.assert_called_once()
        self.assertEqual(updated["gid"], first["gid"])
        self.assertEqual(updated["date"], first["date"])
        self.assertNotEqual(updated["body_en"], first["body_en"])
        self.assertIn("насоса", updated["body"])
        self.assertTrue(updated["translated"])

    def test_unchanged_body_reuses_translation(self):
        raw = {"gid": "1", "date": 100, "title": "Patch", "contents": "<p>Fixed a bug.</p>"}
        first, _ = self.build(raw)
        repeated, translate = self.build(raw, {"1": first})
        translate.assert_not_called()
        self.assertEqual(repeated["body"], first["body"])

    def test_partial_translation_is_retried_not_marked_ready_for_vk(self):
        raw = {"gid": "1", "date": 100, "title": "Patch", "contents": "<p>First fix.</p><p>Second fix.</p>"}
        partial, _ = self.build(raw, parts=["Первое исправление.", None])
        self.assertFalse(partial["translated"])
        completed, translate = self.build(raw, {"1": partial}, parts=["Первое исправление.", "Второе исправление."])
        translate.assert_called_once()
        self.assertTrue(completed["translated"])


class FormattingTests(unittest.TestCase):
    def paragraphs(self, text):
        return collector.serialize(collector.paragraph_nodes(collector.sanitize_html(text)))

    def test_blank_lines_become_paragraphs_and_inline_tags_stay_inline(self):
        body = self.paragraphs('<h2>Новость</h2>\n\nПервый абзац.\n\nТекст <b>важный</b> и <a href="https://example.com">ссылка</a>.')
        self.assertIn('<p>Первый абзац.</p>', body)
        self.assertIn('<p>Текст <b>важный</b> и <a ', body)
        self.assertEqual(body.count('<p>'), 2)
        self.assertEqual(self.paragraphs(body), body)

    def test_existing_blocks_lists_images_and_video_are_preserved(self):
        source = '<p>Абзац <b>жирный</b>.</p><ul><li>Пункт</li></ul><img src="https://example.com/a.png"><pre>a\n\nb</pre>'
        body = self.paragraphs(source)
        self.assertEqual(body.count('<p>'), 1)
        self.assertIn('<li>Пункт</li>', body)
        self.assertIn('<pre>a\n\nb</pre>', body)
        self.assertIn('<img ', body)

    def test_translation_cannot_remove_inline_spaces_or_paragraphs(self):
        raw = {"gid": "1", "date": 100, "title": "Patch", "contents":
               '<h2>Update</h2>\n\nFirst paragraph.\n\nUse <b>FMOD banks</b> and <a href="https://example.com">example</a>.\n\nLast paragraph.'}
        with patch.object(collector, "translation_available", return_value=True), \
             patch.object(collector, "translate_block", return_value=("Обновление", "test")), \
             patch.object(collector, "translate_many", side_effect=lambda parts: [p.strip() for p in parts]):
            item = collector.build_items([raw], {}, {})[0]
        self.assertEqual(item['body'].count('<p>'), 3)
        self.assertIn('Use <b>FMOD banks</b> and <a ', item['body'])
        # Canonical original must stay unchanged, otherwise every old article
        # would be needlessly translated again and trigger false revisions.
        self.assertNotIn('<p>', item['body_en'])

    def test_legacy_spacing_can_be_restored_without_changing_link_target(self):
        source = collector.sanitize_html('Our <a href="mailto:bugs@example.com">bugs@example.com</a>. Please report.')
        target = collector.sanitize_html('Наш<a href="mailto:bugs@example.com">bugs@example.com</a>.Пожалуйста, сообщите.')
        body = collector.serialize(collector.restore_inline_spacing(source, target))
        self.assertIn('Наш <a ', body)
        self.assertIn('href="mailto:bugs@example.com"', body)

    def test_spacing_restoration_does_not_guess_for_different_structures(self):
        source = collector.sanitize_html('Our <b>text</b>.')
        target = collector.sanitize_html('<p>Наш <b>текст</b>.</p>')
        before = collector.serialize(target)
        self.assertEqual(collector.serialize(collector.restore_inline_spacing(source, target)), before)


if __name__ == "__main__":
    unittest.main()
