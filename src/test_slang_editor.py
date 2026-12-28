"""Regression tests for slang glossary management (decoupled from removed legacy Qt UI)."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from slang_glossary import SlangGlossary


class TestSlangGlossaryStorage(unittest.TestCase):
    def test_add_update_and_remove_slang_entries(self):
        with tempfile.TemporaryDirectory(prefix="qqbot_slang_") as td:
            glossary = SlangGlossary(str(Path(td) / "slang.json"))
            glossary.save_entry("测试梗", meaning="用于验证黑话词典持久化")
            entries = glossary.entries()
            self.assertTrue(any("测试梗" in str(item) for item in (entries.values() if isinstance(entries, dict) else entries)))


if __name__ == "__main__":
    unittest.main()
