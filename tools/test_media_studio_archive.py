import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from media_studio_archive import (
    ArchiveCancelled, ArchiveError, SCHEMA, build_manifest, copy_archive,
    load_manifest, save_manifest, validate_manifest, verify_manifest,
)


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.root = self.base / "source"
        self.dest = self.base / "dest"
        self.root.mkdir()
        self.dest.mkdir()
        (self.root / "folder").mkdir()
        (self.root / "folder" / "sample.txt").write_bytes(b"synthetic A")
        (self.root / "sample.txt").write_bytes(b"synthetic B")
        (self.root / "unselected.txt").write_bytes(b"not included")
        self.paths = ["folder/sample.txt", "sample.txt"]
        self.manifest = build_manifest(self.root, self.paths)

    def tearDown(self):
        self.temp.cleanup()

    def test_hash_manifest_round_trip_and_path_privacy(self):
        self.assertEqual(self.manifest["schema"], SCHEMA)
        self.assertEqual(self.manifest["files"][0]["sha256"], hashlib.sha256(b"synthetic A").hexdigest())
        self.assertEqual(self.manifest["files"][0]["size"], 11)
        path = self.base / "manifest.json"
        save_manifest(self.manifest,path)
        self.assertNotIn(str(self.root), path.read_text())
        self.assertEqual(load_manifest(path),self.manifest)
        with self.assertRaises(FileExistsError): save_manifest(self.manifest,path)

    def test_verification_same_changed_missing(self):
        self.assertEqual(verify_manifest(self.root,self.manifest)["same"], self.paths)
        (self.root / "folder" / "sample.txt").write_bytes(b"changed")
        (self.root / "sample.txt").unlink()
        report=verify_manifest(self.root,self.manifest)
        self.assertEqual(report, {"same":[],"missing":["sample.txt"],"changed":["folder/sample.txt"],"errors":{}})

    def test_verified_copy_only_selected_preserves_source(self):
        progress=[]
        report=copy_archive(self.root,self.dest,self.manifest,progress=lambda *a:progress.append(a))
        self.assertEqual(report,{"copied":self.paths,"errors":{}})
        self.assertEqual(verify_manifest(self.dest,self.manifest)["same"],self.paths)
        self.assertFalse((self.dest/"unselected.txt").exists())
        self.assertEqual((self.root/"sample.txt").read_bytes(),b"synthetic B")
        self.assertEqual(progress,[(1,2,self.paths[0]),(2,2,self.paths[1])])
        with self.assertRaises(ArchiveError):copy_archive(self.root,self.dest,self.manifest)
    
    def test_changed_source_is_not_copied(self):
        (self.root / "sample.txt").write_bytes(b"updated")
        report=copy_archive(self.root,self.dest,self.manifest)
        self.assertEqual(report["copied"],[self.paths[0]])
        self.assertIn("sample.txt",report["errors"])
        self.assertFalse((self.dest/"sample.txt").exists())

    def test_bad_path_and_collisions(self):
        for names in [["../x"],["/x"],["C:/x"],["x\\y"],["a//b"],["x/./y"],["CON.txt"],["x."],["x\x00"],["a","A"],["a","a/b"],["A/x","a/y"]]:
            with self.subTest(names=names):
                with self.assertRaises(ArchiveError):build_manifest(self.root,names)

    def test_manifest_validation_before_copy(self):
        bad={"schema":SCHEMA,"files":[{"path":"../escape","size":1,"sha256":"0"*64}]}
        with self.assertRaises(ArchiveError):copy_archive(self.root,self.dest,bad)
        self.assertEqual(list(self.dest.iterdir()),[])
        for record in [{"path":"a","size":True,"sha256":"0"*64},{"path":"a","size":1,"sha256":"not a hash"}]:
            with self.assertRaises(ArchiveError):validate_manifest({"schema":SCHEMA,"files":[record]})
        dup=self.base/"dup.json"
        dup.write_text('{"schema":"x","schema":"y","files":[]}')
        with self.assertRaises(ArchiveError):load_manifest(dup)

    def test_destination_inside_source_denied(self):
        nested=self.root/"backup";nested.mkdir()
        with self.assertRaises(ArchiveError):copy_archive(self.root,nested,self.manifest)
        self.assertEqual(list(nested.iterdir()),[])

    def test_symlink_and_linked_parent_denied(self):
        try:
            (self.root/"link").symlink_to(self.root/"sample.txt")
            (self.root/"linked").symlink_to(self.root/"folder",target_is_directory=True)
            (self.base/"destlink").symlink_to(self.dest,target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Symlinks unavailable")
        for name in ("link","linked/sample.txt"):
            with self.assertRaises((ArchiveError,OSError)):build_manifest(self.root,[name])
        with self.assertRaises(ArchiveError):copy_archive(self.root,self.base/"destlink",self.manifest)
        (self.root/"sample.txt").unlink()
        (self.root/"sample.txt").symlink_to(self.root/"unselected.txt")
        report=verify_manifest(self.root,self.manifest)
        self.assertIn("sample.txt", report["errors"])
        self.assertNotIn(str(self.root),json.dumps(report))

    def test_destination_collision_after_preflight_never_overwrites(self):
        # Simulate another process creating the second selected path mid-copy.
        def progress(done,total,name):
            if done==1:(self.dest/"sample.txt").write_bytes(b"existing")
        report=copy_archive(self.root,self.dest,self.manifest,progress=progress)
        self.assertEqual(report["copied"],[self.paths[0]])
        self.assertIn("sample.txt",report["errors"])
        self.assertEqual((self.dest/"sample.txt").read_bytes(),b"existing")

    def test_cancel_before_copy_or_hash(self):
        with self.assertRaises(ArchiveCancelled):build_manifest(self.root,self.paths,cancelled=lambda:True)
        with self.assertRaises(ArchiveCancelled):copy_archive(self.root,self.dest,self.manifest,cancelled=lambda:True)
        self.assertEqual(list(self.dest.iterdir()),[])


if __name__=="__main__":unittest.main()
