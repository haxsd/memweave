import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from memweave.basic_memory_engine import BasicMemoryEngine


class BasicMemoryEngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        root = Path(self.temp.name) / "project"
        self.engine = BasicMemoryEngine(root, Path(self.temp.name) / "index")
        await self.engine.start()

    async def asyncTearDown(self):
        await self.engine.close()
        self.temp.cleanup()

    async def test_text_search_and_context_share_one_basic_memory_index(self):
        note = await self.engine.write_note(
            "Unified memory boundary",
            "Basic Memory supplies the Markdown index and context pipeline.",
            directory="notes",
            note_type="decision",
        )
        self.assertTrue(note["created"])
        self.assertTrue((self.engine.vault / note["file_path"]).is_file())

        results = await self.engine.search("context pipeline")
        self.assertGreaterEqual(len(results), 1)
        self.assertEqual(results[0]["file_path"], note["file_path"])

        context = await self.engine.context(note["permalink"])
        self.assertGreaterEqual(len(context.results), 1)
        self.assertEqual(context.results[0].primary_result.file_path, note["file_path"])

    async def test_incremental_index_skips_unchanged_files_and_retries_changed_ones(self):
        first = await self.engine.write_note(
            "Stable rule", "This note should be skipped on the next scan.",
            directory="notes", note_type="decision",
        )
        second = await self.engine.write_note(
            "Other rule", "A second note makes the skip count observable.",
            directory="notes", note_type="decision",
        )

        initial = await self.engine.index_vault()
        self.assertEqual(initial["skipped"], 2)
        self.assertEqual(initial["failed"], [])

        repeated = await self.engine.index_vault()
        self.assertEqual(repeated["skipped"], 2)

        changed_path = self.engine.vault / first["file_path"]
        changed_path.write_text(
            changed_path.read_text(encoding="utf-8") + "\nChanged body.\n",
            encoding="utf-8",
        )
        changed = await self.engine.index_vault()
        self.assertEqual(changed["skipped"], 1)
        self.assertEqual(changed["failed"], [])
        self.assertEqual(changed["total"], 2)

        # The unchanged file keeps its manifest row and is not re-parsed.
        self.assertTrue((self.engine.vault / second["file_path"]).is_file())
