from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    from . import media_studio_catalog as catalog
except ImportError:
    import media_studio_catalog as catalog


class MediaStudioCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.root = self.base / "authorized"
        self.root.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def put(self, rel, content=b"test"):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def scan(self, **kwargs):
        return catalog.scan_catalog(self.root, **kwargs)

    def test_metadata_only_categories_utc_month_and_reserved_directory(self):
        photo = self.put("Trips/FAMILY.JPG", b"fixture")
        epoch = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        os.utime(photo, ns=(epoch, epoch))
        self.put("Organized/Document.pdf")
        self.put("sample.MKV")
        self.put("sound.WaV")
        self.put("unknown.xyz")
        self.put(".mil1n-media-studio/favorites.json")
        self.put("Trips/.MIL1N-MEDIA-STUDIO/internal.json")
        # No content reads during metadata scans.
        with patch.object(catalog.os, "read", side_effect=AssertionError("unexpected content read")):
            result = self.scan()
        self.assertFalse(result.errors)
        self.assertFalse(result.cancelled)
        self.assertFalse(result.truncated)
        self.assertEqual(len(result.entries), 5)
        self.assertGreaterEqual(result.skipped, 2)
        by_name = {e.relative_path: e for e in result.entries}
        self.assertEqual(by_name["Trips/FAMILY.JPG"].month, "2026-01")
        self.assertEqual(by_name["Trips/FAMILY.JPG"].size, 7)
        self.assertEqual(by_name["Trips/FAMILY.JPG"].category, "Images")
        self.assertEqual(by_name["Organized/Document.pdf"].category, "Documents")
        self.assertEqual(by_name["sample.MKV"].category, "Videos")
        self.assertEqual(by_name["sound.WaV"].category, "Audio")
        self.assertEqual(by_name["unknown.xyz"].category, "Other")
        self.assertEqual(catalog.filter_entries(result.entries, "family", "Images", "2026-01")[0].name, "FAMILY.JPG")
        self.assertEqual(catalog.filter_entries(result.entries, "", "All", "All"), result.entries)
        self.assertEqual(catalog.filter_entries(result.entries, "nonexistent"), [])

    def create_symlink(self, path, target, is_dir=False):
        try:
            path.symlink_to(target, target_is_directory=is_dir)
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation unavailable on this system")

    def test_symlinks_and_root_ancestor_rejected(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "outside.jpg").write_bytes(b"not authorized")
        self.put("inside.png")
        self.create_symlink(self.root / "linked-directory", outside, True)
        self.create_symlink(self.root / "linked-file.jpg", outside / "outside.jpg")
        self.create_symlink(self.base / "linked-root", self.root, True)
        rows = self.scan()
        self.assertEqual([x.relative_path for x in rows.entries], ["inside.png"])
        self.assertEqual(rows.skipped, 2)
        with self.assertRaises(ValueError):
            catalog.scan_catalog(self.base / "linked-root")
        with self.assertRaises(ValueError):
            catalog.scan_catalog(self.root / "linked-directory")

    def test_nonrecursive_scan_and_path_fallback(self):
        self.put("top.txt")
        self.put("sub/nested.txt")
        self.assertEqual([x.relative_path for x in self.scan(recursive=False).entries], ["top.txt"])
        with patch.object(catalog, "_POSIX_DIRFD", False):
            rows = self.scan()
        self.assertEqual([x.relative_path for x in rows.entries], ["sub/nested.txt", "top.txt"])
        self.assertFalse(rows.errors)

    def test_size_first_duplicate_hashing_and_no_mutation(self):
        a = self.put("a.jpg", b"ABC")
        b = self.put("Organized/b.png", b"ABC")
        self.put("c.wav", b"XYZ")
        self.put("unique.txt", b"only unique size")
        rows = self.scan().entries
        original = {x.relative_path: (x.size, x.mtime_ns) for x in rows}
        with patch.object(catalog, "_hash_file", wraps=catalog._hash_file) as hashing:
            dup = catalog.find_duplicates(self.root, rows)
        self.assertEqual(hashing.call_count, 3)  # singleton-size file not read
        self.assertEqual(dup.hashed, 3)
        self.assertFalse(dup.errors)
        self.assertEqual(len(dup.groups), 1)
        group = dup.groups[0]
        self.assertEqual(group.sha256, hashlib.sha256(b"ABC").hexdigest())
        self.assertEqual(group.size, 3)
        self.assertEqual(group.distinct_files, 2)
        self.assertEqual({x.relative_path for x in group.entries}, {"a.jpg", "Organized/b.png"})
        self.assertEqual({x.relative_path: (x.size, x.mtime_ns) for x in self.scan().entries}, original)
        self.assertEqual(a.read_bytes(), b.read_bytes())

    def test_hardlink_aliases_do_not_imply_distinct_copies(self):
        a = self.put("first.jpg", b"same")
        try:
            os.link(a, self.root / "second.jpg")
        except OSError:
            self.skipTest("hard links unavailable")
        rows = self.scan().entries
        dup = catalog.find_duplicates(self.root, rows)
        self.assertEqual(len(dup.groups), 1)
        self.assertEqual(len(dup.groups[0].entries), 2)
        self.assertEqual(dup.groups[0].distinct_files, 1)

    def test_windows_path_and_descriptor_metadata_times(self):
        # Emulate CPython's Windows lstat/fstat difference without removing
        # validation of actual file identity, size, mtime or birth time.
        common = dict(st_mode=0o100644, st_dev=12, st_ino=34,
                      st_size=3, st_mtime_ns=100, st_birthtime_ns=25)
        path_stat = SimpleNamespace(**common, st_ctime_ns=25)
        handle_stat = SimpleNamespace(**common, st_ctime_ns=26)
        root_stat = SimpleNamespace(st_dev=12)
        with patch.object(catalog.os, "name", "nt"):
            row = catalog.MediaEntry("x.png", "Images", 3, 100, "1970-01",
                                     12, 34, catalog._stable_metadata_time(path_stat))
            catalog._verify_file(handle_stat, row, root_stat)
            for field, value in (("st_ino", 77), ("st_mtime_ns", 101),
                                 ("st_size", 4), ("st_birthtime_ns", 27)):
                modified = SimpleNamespace(**vars(handle_stat))
                setattr(modified, field, value)
                with self.assertRaises(ValueError):
                    catalog._verify_file(modified, row, root_stat)

    def test_changed_files_not_hashed_with_stale_catalogue(self):
        a = self.put("a.png", b"123")
        self.put("b.png", b"123")
        rows = self.scan().entries
        a.write_bytes(b"changed")
        dup = catalog.find_duplicates(self.root, rows)
        self.assertEqual(dup.hashed, 1, dup.errors)
        self.assertEqual(dup.groups, [])
        self.assertEqual([i.relative_path for i in dup.errors], ["a.png"])

    def test_replaced_link_not_opened_during_hash(self):
        a = self.put("a.jpg", b"abc")
        self.put("b.jpg", b"abc")
        outside = self.base / "private.txt"
        outside.write_bytes(b"abc")
        rows = self.scan().entries
        a.unlink()
        self.create_symlink(a, outside)
        dup = catalog.find_duplicates(self.root, rows)
        self.assertEqual(dup.hashed, 1, dup.errors)
        self.assertFalse(dup.groups)
        self.assertEqual([e.relative_path for e in dup.errors], ["a.jpg"])
        self.assertEqual(outside.read_bytes(), b"abc")

    def test_unsafe_relative_paths_and_duplicate_input_rejected(self):
        self.put("one.png", b"a")
        self.put("two.png", b"a")
        row1, row2 = self.scan().entries
        outside = replace(row1, relative_path="../private.txt")
        reserved = replace(row2, relative_path=".mil1n-media-studio/data")
        dup = catalog.find_duplicates(self.root, [row1, row1, row2, outside, reserved])
        self.assertEqual(dup.hashed, 2, dup.errors)
        self.assertEqual(len(dup.groups), 1)
        self.assertEqual(len(dup.groups[0].entries), 2)
        self.assertEqual(len(dup.errors), 2)

    def test_scan_and_hash_cancellation_with_progress(self):
        self.put("a.png", b"x")
        self.put("b.png", b"x")
        self.put("c.png", b"x")
        counter = []
        partial = self.scan(progress=lambda n: counter.append(n), cancel=lambda: len(counter) >= 1)
        self.assertTrue(partial.cancelled)
        self.assertEqual(counter, [1])
        counter.clear()
        dup = catalog.find_duplicates(self.root, self.scan().entries, progress=lambda n: counter.append(n), cancel=lambda: len(counter) >= 1)
        self.assertTrue(dup.cancelled)
        self.assertEqual(dup.hashed, 1, dup.errors)
        self.assertEqual(dup.groups, [])

    def test_file_identity_checked_before_any_content_read(self):
        self.put("a.jpg", b"x")
        self.put("b.jpg", b"x")
        entries = self.scan().entries
        forged = [replace(e, inode=e.inode + 1) for e in entries]
        with patch.object(catalog.os, "read", side_effect=AssertionError("wrong identity read")):
            dup = catalog.find_duplicates(self.root, forged)
        self.assertEqual(dup.hashed, 0)
        self.assertEqual(len(dup.errors), 2)

    def test_bounds_and_unknown_category(self):
        for i in range(5):
            self.put(f"{i}.whatever")
        with patch.object(catalog, "MAX_ENTRIES", 2):
            rows = self.scan()
        self.assertTrue(rows.truncated)
        self.assertTrue(rows.errors)
        self.assertEqual(len(rows.entries), 2)
        self.assertTrue(all(x.category == "Other" for x in rows.entries))


if __name__ == "__main__":
    unittest.main(verbosity=2)
