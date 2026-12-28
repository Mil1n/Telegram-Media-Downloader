import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import media_studio_organizer as organize

class Organizer(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
    def file(self,rel,value=b"synthetic"):
        path=self.root / rel
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(value)
        return path
    def plan(self,selected,layout="category-date"):
        return organize.plan_moves(self.root,selected,layout)
    def execute(self,plan):
        return organize.execute_plan(self.root,plan,confirmed=True)
    def undo(self,op):
        return organize.undo_operation(self.root,op,confirmed=True)
    def test_preview_explicit_files_unchanged_and_layouts(self):
        a=self.file("photo.jpg")
        self.file("untouched.txt")
        os.utime(a,(1704067200,1704067200))
        for layout,dst in {
            "category-date":"Organized/Image/2024-01/photo.jpg",
            "category":"Organized/Image/photo.jpg",
            "date-category":"Organized/2024-01/Image/photo.jpg",
            "date":"Organized/2024-01/photo.jpg"
        }.items():
            p=self.plan(["photo.jpg"],layout)
            self.assertEqual(p["entries"][0]["destination"],dst)
        self.assertTrue(a.exists())
        self.assertFalse((self.root/"Organized").exists())
        self.assertFalse((self.root/organize.JOURNAL).exists())
        with self.assertRaises(ValueError):organize.execute_plan(self.root,p)
    def test_collision_names_case_insensitive_and_roundtrip(self):
        a=self.file("one/a.png",b"one");b=self.file("two/A.png",b"two")
        existing=self.file("Organized/Image/a.png",b"existing")
        p=self.plan(["one/a.png","two/A.png"],"category")
        self.assertEqual([x["destination"] for x in p["entries"]],["Organized/Image/a (2).png","Organized/Image/A (3).png"])
        expected=[x["metadata"] for x in p["entries"]]
        result=self.execute(p)
        self.assertIsNone(result["error"]);self.assertEqual(result["status"],"moved")
        op=result["operation_id"]
        self.assertFalse(a.exists());self.assertFalse(b.exists())
        self.assertEqual(existing.read_bytes(),b"existing")
        self.assertEqual(organize.list_operations(self.root),[op])
        self.assertEqual(organize.inspect_operation(self.root,op)["entries"][0]["destination_status"],"match")
        with self.assertRaises(ValueError):organize.undo_operation(self.root,op)
        result=self.undo(op)
        self.assertIsNone(result["error"]);self.assertEqual(result["status"],"restored")
        self.assertEqual(a.read_bytes(),b"one");self.assertEqual(b.read_bytes(),b"two")
        self.assertEqual([organize._meta(a),organize._meta(b)],expected)
        self.assertEqual(existing.read_bytes(),b"existing")
        self.assertIsNone(self.undo(op)["error"])
    def test_stale_preview_and_modified_source_refused(self):
        a=self.file("a.jpg")
        p=self.plan(["a.jpg"],"category")
        self.file("Organized/Image/a.jpg",b"collision")
        with self.assertRaises(ValueError):self.execute(p)
        self.assertTrue(a.exists())
        p=self.plan(["a.jpg"],"category");a.write_bytes(b"new")
        with self.assertRaises(ValueError):self.execute(p)
        self.assertFalse((self.root/organize.JOURNAL).exists())
    def test_undo_preflight_refuses_changed_destination_and_source_collision(self):
        self.file("a.jpg");self.file("b.jpg")
        p=self.plan(["a.jpg","b.jpg"],"category");r=self.execute(p);op=r["operation_id"]
        d=self.root/p["entries"][0]["destination"]
        assert d.exists()
        self.file("a.jpg",b"new")
        refused=self.undo(op)
        self.assertIsNotNone(refused["error"])
        self.assertEqual((self.root/"a.jpg").read_bytes(),b"new")
        self.assertTrue((self.root/p["entries"][1]["destination"]).exists())
        (self.root/"a.jpg").unlink()
        d.write_bytes(b"changed")
        refused=self.undo(op)
        self.assertIsNotNone(refused["error"]);self.assertEqual(d.read_bytes(),b"changed")
    def test_path_traversal_and_reserved_rejected(self):
        self.file("a.txt")
        for path in ["../a.txt","/a.txt","a/../a.txt","C:/a.txt","x\\y","NUL.txt","a.txt:stream","Organized/a.txt",".mil1n-media-studio/key","a.txt."]:
            with self.subTest(path=path),self.assertRaises((ValueError,OSError)):
                self.plan([path])
        with self.assertRaises(ValueError):self.plan(["a.txt","a.txt"])
    def test_symlink_source_and_destination_ancestors_refused(self):
        a=self.file("a.jpg")
        outside=self.root/"outside";outside.mkdir()
        try:
            (self.root/"link.jpg").symlink_to(a)
            (self.root/"folderlink").symlink_to(outside,target_is_directory=True)
            (self.root/"Organized").symlink_to(outside,target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unsupported")
        with self.assertRaises(ValueError):self.plan(["link.jpg"])
        with self.assertRaises(ValueError):self.plan(["folderlink/a.jpg"])
        with self.assertRaises(ValueError):self.plan(["a.jpg"])
        self.assertEqual(list(outside.iterdir()),[])
    def test_tampered_journal_rejected(self):
        self.file("a.jpg");r=self.execute(self.plan(["a.jpg"],"category"))
        op=r["operation_id"];path=self.root/organize.JOURNAL/(op+".json")
        packet=json.loads(path.read_text())
        packet["record"]["entries"][0]["source"]="../outside"
        path.write_text(json.dumps(packet))
        with self.assertRaises(ValueError):self.undo(op)
    def test_tampered_preview_refused(self):
        self.file("a.jpg")
        p=self.plan(["a.jpg"])
        p["entries"][0]["destination"]="../escape"
        with self.assertRaises(ValueError):self.execute(p)
    def test_failure_after_rename_recover_by_explicit_undo(self):
        self.file("a.jpg");self.file("b.jpg")
        actual=organize._move
        def crash(root,source,destination,metadata):
            actual(root,source,destination,metadata)
            raise OSError("synthetic interruption")
        with patch.object(organize,"_move",side_effect=crash):
            r=self.execute(self.plan(["a.jpg","b.jpg"],"category"))
        self.assertIsNotNone(r["error"]);op=r["operation_id"]
        observed=organize.inspect_operation(self.root,op)
        self.assertEqual(observed["entries"][0]["state"],"moving")
        self.assertEqual(observed["entries"][0]["destination_status"],"match")
        self.assertTrue((self.root/"b.jpg").exists())
        r=self.undo(op)
        self.assertIsNone(r["error"])
        self.assertTrue((self.root/"a.jpg").exists())
        self.assertEqual(r["status"],"restored")
    def test_new_collision_between_preflight_and_rename_never_overwrites(self):
        a=self.file("a.jpg",b"source")
        p=self.plan(["a.jpg"],"category")
        actual=organize._rename_noreplace
        def collide(src_parent,src_name,dst_parent,dst_name,expected=None):
            if expected is not None:
                (dst_parent/dst_name).write_bytes(b"other")
            return actual(src_parent,src_name,dst_parent,dst_name,expected)
        with patch.object(organize,"_rename_noreplace",side_effect=collide):
            result=self.execute(p)
        self.assertIsNotNone(result["error"])
        self.assertEqual(a.read_bytes(),b"source")
        self.assertEqual((self.root/p["entries"][0]["destination"]).read_bytes(),b"other")
    def test_missing_destination_refuses_undo_and_reports_attention(self):
        self.file("a.jpg")
        r=self.execute(self.plan(["a.jpg"],"category"));op=r["operation_id"]
        target=self.root/r["entries"][0]["destination"]
        target.unlink()  # synthetic fixture, simulates user removing a moved file
        self.assertEqual(organize.inspect_operation(self.root,op)["status"],"needs-attention")
        r=self.undo(op)
        self.assertIsNotNone(r["error"]);self.assertFalse((self.root/"a.jpg").exists())
    def test_undo_reparse_parent_and_invalid_id_refused(self):
        self.file("source/a.jpg")
        r=self.execute(self.plan(["source/a.jpg"],"category"));op=r["operation_id"]
        parent=self.root/"source";parent.rmdir()
        outside=self.root/"outside";outside.mkdir()
        try:parent.symlink_to(outside,target_is_directory=True)
        except OSError:self.skipTest("symlinks unsupported")
        result=self.undo(op)
        self.assertIsNotNone(result["error"]);self.assertEqual(list(outside.iterdir()),[])
        with self.assertRaises(ValueError):organize.inspect_operation(self.root,"../evil")
    def test_hardlink_refused(self):
        a=self.file("a.jpg")
        try:os.link(a,self.root/"hard.jpg")
        except OSError:self.skipTest("hardlinks unsupported")
        with self.assertRaises(ValueError):self.plan(["a.jpg"])

if __name__=="__main__":
    unittest.main()
