import unittest, io, types
from datetime import date
import stat
import media_catalog as media

class Media(unittest.TestCase):
    def test_group_by_metadata(self):
        self.assertEqual(media.classify("x.MP4"),"Video")
        rows=[("<photo>.png","Image",1024,"2026-12-27"),("video.mp4","Video",2048,"2026-12-26")]
        self.assertEqual(media.summarize(rows,"Image")[2],1024)
        html=media.render(rows)
        self.assertIn("3.0 KiB",html)
        self.assertIn("&lt;photo&gt;",html)
        self.assertNotIn("<photo>",html)
    def test_folder_skips_nonregular(self):
        folder=types.SimpleNamespace(is_dir=lambda:True,is_symlink=lambda:False)
        def entry(name,mode):
            return types.SimpleNamespace(name=name,lstat=lambda:types.SimpleNamespace(st_mode=mode,st_size=5,st_mtime=0))
        folder.iterdir=lambda:iter([entry("a.png",stat.S_IFREG),entry("b.mp4",stat.S_IFLNK),entry("folder",stat.S_IFDIR)])
        self.assertEqual([x[0] for x in media.list_files(folder)],["a.png"])

if __name__=='__main__':
    unittest.main()
