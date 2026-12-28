"""Synthetic localhost API integration, no real user files or network service."""
import json, tempfile, threading, unittest
from pathlib import Path
from urllib.request import Request,urlopen
from urllib.error import HTTPError
from media_studio import create_server

class MediaStudioServerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)/"source";self.root.mkdir()
        (self.root/"a.txt").write_text("same",encoding="utf-8");(self.root/"b.txt").write_text("same",encoding="utf-8")
        self.target=Path(self.temp.name)/"target";self.target.mkdir()
        self.server=create_server();self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.url=f"http://127.0.0.1:{self.server.server_port}"
    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join();self.temp.cleanup()
    def request(self,action,data=None,token=True,origin=None,host=None):
        headers={"Content-Type":"application/json","Origin":origin or self.url}
        if token:headers["Authorization"]="Bearer "+self.server.token
        if host:headers["Host"]=host
        req=Request(self.url+"/api/"+action,json.dumps(data or {}).encode(),headers=headers)
        try:
            with urlopen(req,timeout=10) as r:return r.status,json.load(r)
        except HTTPError as e:return e.code,json.load(e)
    def ok(self,action,data=None):
        status,result=self.request(action,data);self.assertEqual(status,200,result);return result
    def test_local_icon(self):
        import base64, re
        with urlopen(self.url+"/",timeout=10) as response:
            html=response.read().decode("utf-8")
            self.assertIn("img-src 'self' data:",response.headers["Content-Security-Policy"])
        encoded=re.search(r'<link rel="icon" type="image/svg\+xml" href="data:image/svg\+xml;base64,([^"]+)"',html).group(1)
        self.assertEqual(base64.b64decode(encoded),Path(__file__).with_name("media_studio_ui").joinpath("icon.svg").read_bytes().strip())
        self.assertIn('class="mark" src="data:image/svg+xml;base64,'+encoded,html)
    def test_api_security(self):
        self.assertEqual(self.request("scan",{"root":str(self.root)},token=False)[0],403)
        self.assertEqual(self.request("scan",{"root":str(self.root)},origin="https://example.invalid")[0],403)
        self.assertEqual(self.request("scan",{"root":str(self.root)},host="evil.local")[0],403)
        self.assertEqual(self.request("preview",{"path":"a.txt"})[0],400)
        self.ok("scan",{"root":str(self.root)})
        self.assertEqual(self.request("preview",{"path":"../private.txt"})[0],400)
        self.assertEqual(self.request("execute",{"planId":"forged","confirmed":True})[0],400)
    def test_catalog_duplicates_favorites_move_undo_archive(self):
        scan=self.ok("scan",{"root":str(self.root)});self.assertEqual(len(scan["entries"]),2)
        self.assertEqual(self.ok("preview",{"path":"a.txt"})["text"],"same")
        self.assertEqual(self.ok("favorite",{"path":"a.txt"})["favorites"],["a.txt"])
        duplicates=self.ok("duplicates",{"paths":["a.txt","b.txt"]});self.assertEqual(duplicates["groups"][0]["distinct_files"],2)
        plan=self.ok("plan",{"paths":["a.txt"],"layout":"category-date"});dest=plan["plan"]["entries"][0]["destination"]
        self.assertTrue((self.root/"a.txt").exists());self.assertEqual(self.request("execute",{"planId":plan["planId"],"confirmed":False})[0],400)
        result=self.ok("execute",{"planId":plan["planId"],"confirmed":True})["result"]
        self.assertEqual(result["status"],"moved");self.assertFalse((self.root/"a.txt").exists());self.assertTrue((self.root/dest).exists())
        op=result["operation_id"];self.assertIn(op,self.ok("operations")["operations"])
        self.assertEqual(self.ok("inspect",{"id":op})["result"]["status"],"moved")
        self.assertEqual(self.ok("undo",{"id":op,"confirmed":True})["result"]["status"],"restored")
        self.assertEqual((self.root/"a.txt").read_text(),"same")
        scan=self.ok("scan",{"root":str(self.root)});self.assertEqual(scan["favorites"],["a.txt"])
        manifest=self.ok("manifest",{"paths":["a.txt","b.txt"]})["manifest"]
        self.assertEqual(len(manifest["files"]),2)
        self.assertEqual(len(self.ok("verify",{"manifestText":json.dumps(manifest)})["result"]["same"]),2)
        self.assertEqual(self.request("verify",{"manifestText":'{"schema":"x","schema":"y","files":[]}'})[0],400)
        self.assertEqual(len(self.ok("archiveCopy",{"destination":str(self.target),"confirmed":True})["result"]["copied"]),2)
        self.assertTrue((self.root/"a.txt").exists());self.assertEqual((self.target/"a.txt").read_text(),"same")
        self.assertEqual(self.request("archiveCopy",{"destination":str(self.target),"confirmed":True})[0],400)

if __name__=="__main__":unittest.main()
