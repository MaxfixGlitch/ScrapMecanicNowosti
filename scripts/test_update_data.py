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


if __name__ == "__main__":
    unittest.main()
