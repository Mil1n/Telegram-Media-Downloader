"""MIL1N Media Studio. Local-only desktop browser UI; no external requests."""
from __future__ import annotations
import argparse
import base64
import dataclasses
import hmac
import json
import os
from pathlib import Path, PurePosixPath
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import media_studio_catalog as catalog
import media_studio_organizer as organizer
import media_studio_archive as archive

UI=Path(__file__).with_name("media_studio_ui")
META=".mil1n-media-studio"
MAX_BODY=8*1024*1024
MIMES={".png":"image/png",".jpg":"image/jpeg",".jpeg":"image/jpeg",".gif":"image/gif",".webp":"image/webp",".bmp":"image/bmp"}
TEXT_EXT={".txt",".md",".csv",".json",".log",".srt",".vtt"}
OPEN_EXT=set(MIMES)|TEXT_EXT|{".pdf",".mp4",".webm",".mov",".mkv",".avi",".m4v",".mp3",".wav",".ogg",".opus",".m4a",".flac",".aac"}
def is_link(s):return stat.S_ISLNK(s.st_mode) or bool(getattr(s,"st_file_attributes",0)&0x400)
def require_root(root):
    if not isinstance(root,(str,os.PathLike)) or not os.fspath(root).strip():
        raise ValueError("Выберите конкретную локальную папку.")
    return catalog.validate_root(Path(root).expanduser())
def relative_path(raw):
    if not isinstance(raw,str) or not raw or len(raw)>1024 or "\\" in raw or ":" in raw or "\0" in raw:raise ValueError("Недопустимый путь.")
    p=PurePosixPath(raw)
    if p.is_absolute() or any(x in (".","..") or x.casefold()==META for x in p.parts) or "/".join(p.parts)!=raw:raise ValueError("Недопустимый путь.")
    return p
def local_file(root,raw):
    p=require_root(root);device=p.stat().st_dev;parts=relative_path(raw).parts
    for i,part in enumerate(parts):
        p=p/part;s=p.lstat()
        if is_link(s) or s.st_dev!=device:raise ValueError("Ссылки, точки перенаправления и вложенные диски недоступны.")
        if i<len(parts)-1 and not stat.S_ISDIR(s.st_mode):raise ValueError("Папка не найдена.")
    if not stat.S_ISREG(s.st_mode):raise ValueError("Необычные файлы недоступны.")
    return p
def metadata_path(root,name,create=False):
    d=require_root(root)/META
    if create:
        try:d.mkdir(mode=0o700)
        except FileExistsError:pass
    if not d.exists():return None
    s=d.lstat()
    if is_link(s) or not stat.S_ISDIR(s.st_mode):raise ValueError("Небезопасная папка настроек.")
    p=d/name
    if p.exists() or p.is_symlink():
        s=p.lstat()
        if is_link(s) or not stat.S_ISREG(s.st_mode):raise ValueError("Небезопасный файл настроек.")
    return p
def get_favorites(root):
    try:
        p=metadata_path(root,"favorites.json")
        if not p or not p.exists() or p.stat().st_size>1024*1024:return []
        data=json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data,list):return []
        result=[]
        for x in data[:10000]:
            try:relative_path(x);result.append(x)
            except ValueError:pass
        return sorted(set(result))
    except (OSError,ValueError,json.JSONDecodeError):return []
def save_favorites(root,paths):
    p=metadata_path(root,"favorites.json",True)
    with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=p.parent,delete=False,prefix=".favorites-") as f:
        name=f.name;json.dump(sorted(set(paths)),f,ensure_ascii=False);f.flush();os.fsync(f.fileno())
    try:os.replace(name,p)
    finally:
        if os.path.exists(name):os.unlink(name)
def pick_directory():
    # The separate process keeps native dialog on its main thread.
    code="import tkinter as t;from tkinter import filedialog;r=t.Tk();r.withdraw();r.attributes('-topmost',True);p=filedialog.askdirectory(title='MIL1N Media Studio — выбери папку',mustexist=True);r.destroy();print(p)"
    try:
        result=subprocess.run([sys.executable,"-c",code],capture_output=True,encoding="utf-8",timeout=300,check=True)
        return result.stdout.strip()
    except (OSError,subprocess.SubprocessError):raise ValueError("Системный диалог недоступен. Вставьте путь к папке вручную.")
def read_preview_bytes(root,entry,limit):
    """Use the catalogue's anchored validation; verify identity before reading."""
    root=require_root(root);root_info=root.lstat();parts=catalog._parts(entry.relative_path)
    parent_fd=file_fd=None
    flags=os.O_RDONLY|getattr(os,"O_BINARY",0)|getattr(os,"O_NOFOLLOW",0)|getattr(os,"O_NONBLOCK",0)
    try:
        if catalog._POSIX_DIRFD:
            parent_fd=catalog._open_dir(root,root_info,parts[:-1])
            before=os.stat(parts[-1],dir_fd=parent_fd,follow_symlinks=False)
            catalog._verify_file(before,entry,root_info)
            file_fd=os.open(parts[-1],flags,dir_fd=parent_fd)
        else:
            target,before=catalog._checked_path(root,root_info,parts)
            catalog._verify_file(before,entry,root_info)
            file_fd=os.open(target,flags)
        opened=os.fstat(file_fd);catalog._verify_file(opened,entry,root_info)
        chunks=[];remaining=limit
        while remaining:
            chunk=os.read(file_fd,min(remaining,65536))
            if not chunk:break
            chunks.append(chunk);remaining-=len(chunk)
        finished=os.fstat(file_fd);catalog._verify_file(finished,entry,root_info)
        if opened.st_ctime_ns!=finished.st_ctime_ns:raise ValueError("File metadata changed during preview; rescan the catalogue.")
        _,after=catalog._checked_path(root,root_info,parts)
        catalog._verify_file(after,entry,root_info)
        return b"".join(chunks)
    finally:
        if file_fd is not None:os.close(file_fd)
        if parent_fd is not None:os.close(parent_fd)
def file_preview(root,entry):
    ext=PurePosixPath(entry.relative_path).suffix.lower()
    if ext in TEXT_EXT:
        data=read_preview_bytes(root,entry,16385)
        return {"kind":"text","text":data[:16384].decode("utf-8",errors="replace"),"truncated":len(data)>16384}
    if ext in MIMES:
        if entry.size>8*1024*1024:return {"kind":"unsupported","text":"Изображение больше 8 МБ. Откройте его локальным просмотрщиком."}
        data=read_preview_bytes(root,entry,8*1024*1024+1)
        try:
            from PIL import Image,ImageOps
            import io
            with Image.open(io.BytesIO(data)) as im:
                if im.width*im.height>30_000_000:return {"kind":"unsupported","text":"Изображение слишком большое для предпросмотра."}
                im=ImageOps.exif_transpose(im);im.thumbnail((800,600));out=io.BytesIO();im.convert("RGB").save(out,format="JPEG",quality=80)
                return {"kind":"image","url":"data:image/jpeg;base64,"+base64.b64encode(out.getvalue()).decode("ascii")}
        except ImportError:
            if len(data)>2*1024*1024:return {"kind":"unsupported","text":"Для этого изображения установите Pillow или откройте его локально."}
            return {"kind":"image","url":"data:"+MIMES[ext]+";base64,"+base64.b64encode(data).decode("ascii")}
        except (OSError,ValueError):return {"kind":"unsupported","text":"Не удалось прочитать изображение. Откройте его локально."}
    return {"kind":"unsupported","text":"Для аудио, видео и документов нажмите «Открыть файл» (локальный системный проигрыватель/просмотрщик)."}
def open_file(root,entry):
    p=local_file(root,entry.relative_path)
    catalog._verify_file(p.lstat(),entry,root.lstat())
    if p.suffix.lower() not in OPEN_EXT:raise ValueError("Открытие этого типа файлов из Studio отключено.")
    if sys.platform=="win32":os.startfile(str(p))
    elif sys.platform=="darwin":subprocess.Popen(["open",str(p)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    else:subprocess.Popen(["xdg-open",str(p)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    return {"message":"Запрошено открытие в локальном приложении."}

class MediaState:
    def __init__(self):
        self.root=None;self.entries={};self.plan=None;self.plan_id=None;self.manifest=None
        self.lock=threading.Lock();self.cancel=threading.Event();self.progress={"state":"idle","done":0,"total":0}
    def update(self,done,total=0,*_):
        self.progress={"state":"working","done":done,"total":total}
    def selected(self,raw):
        if not isinstance(raw,list) or not raw or len(raw)>10000:raise ValueError("Выберите от 1 до 10 000 файлов.")
        if any(not isinstance(x,str) or x not in self.entries for x in raw):raise ValueError("Выбор устарел. Обновите каталог.")
        return list(dict.fromkeys(raw))
    def scan(self,root):
        newroot=require_root(root)
        result=catalog.scan_catalog(newroot,cancel=self.cancel.is_set,progress=self.update)
        self.root=newroot;self.entries={e.relative_path:e for e in result.entries};self.plan=None;self.plan_id=None;self.manifest=None
        return {"root":str(newroot),"entries":[dataclasses.asdict(e) for e in result.entries],"errors":[dataclasses.asdict(e) for e in result.errors],"skipped":result.skipped,"cancelled":result.cancelled,"truncated":result.truncated,"favorites":get_favorites(newroot)}
    def update_favorites_after_moves(self,result,undo):
        try:
            values=set(get_favorites(self.root));before=values.copy()
            for entry in result.get("entries",[]):
                if not undo and entry.get("destination_status")=="match" and entry.get("source_status")=="missing":
                    if entry["source"] in values:values.remove(entry["source"]);values.add(entry["destination"])
                if undo and entry.get("source_status")=="match" and entry.get("destination_status")=="missing":
                    if entry["destination"] in values:values.remove(entry["destination"]);values.add(entry["source"])
            if values!=before:save_favorites(self.root,values)
        except (ValueError,OSError):result["favorites_warning"]="Не удалось обновить пути избранного."
    def dispatch(self,action,data):
        if action=="pick":return {"path":pick_directory()}
        if action=="scan":return self.scan(data.get("root",""))
        if self.root is None:raise ValueError("Сначала выберите папку.")
        root=self.root
        if action=="duplicates":
            selected=self.selected(data["paths"]) if data.get("paths") else list(self.entries)
            result=catalog.find_duplicates(root,[self.entries[x] for x in selected],cancel=self.cancel.is_set,progress=self.update)
            return {"groups":[{**dataclasses.asdict(x),"distinct_files":x.distinct_files} for x in result.groups],"errors":[dataclasses.asdict(x) for x in result.errors],"hashed":result.hashed,"cancelled":result.cancelled}
        if action in ("preview","open","favorite"):
            item=self.selected([data.get("path")])[0]
            if action=="preview":return file_preview(root,self.entries[item])
            if action=="open":return open_file(root,self.entries[item])
            values=set(get_favorites(root));values.symmetric_difference_update({item});save_favorites(root,values);return {"favorites":sorted(values)}
        if action=="plan":
            plan=organizer.plan_moves(root,self.selected(data.get("paths")),data.get("layout","category-date"))
            self.plan=plan;self.plan_id=secrets.token_urlsafe(18)
            return {"plan":plan,"planId":self.plan_id}
        if action=="execute":
            if not self.plan or data.get("planId")!=self.plan_id or data.get("confirmed") is not True:raise ValueError("Сформируйте и подтвердите актуальный план.")
            plan=self.plan;self.plan=None;self.plan_id=None
            result=organizer.execute_plan(root,plan,confirmed=True)
            self.update_favorites_after_moves(result,undo=False)
            return {"result":result}
        if action=="operations":return {"operations":organizer.list_operations(root)}
        if action=="inspect":return {"result":organizer.inspect_operation(root,data.get("id",""))}
        if action=="undo":
            if data.get("confirmed") is not True:raise ValueError("Требуется подтверждение отмены.")
            result=organizer.undo_operation(root,data.get("id",""),confirmed=True)
            self.update_favorites_after_moves(result,undo=True)
            return {"result":result}
        if action=="manifest":
            selected=self.selected(data.get("paths"))
            self.manifest=archive.build_manifest(root,selected,progress=self.update,cancelled=self.cancel.is_set)
            return {"manifest":self.manifest}
        if action=="verify":
            supplied=data.get("manifest",self.manifest)
            if "manifestText" in data:
                def unique(pairs):
                    out={}
                    for key,value in pairs:
                        if key in out:raise ValueError("Повторяющийся ключ в манифесте.")
                        out[key]=value
                    return out
                raw=data["manifestText"]
                if not isinstance(raw,str):raise ValueError("Некорректный манифест.")
                supplied=json.loads(raw,object_pairs_hook=unique)
            if not supplied:raise ValueError("Сначала создайте или импортируйте каталог.")
            result=archive.verify_manifest(root,supplied,progress=self.update,cancelled=self.cancel.is_set)
            self.manifest=supplied
            return {"result":result}
        if action=="archiveCopy":
            if not self.manifest or data.get("confirmed") is not True:raise ValueError("Сначала создайте каталог и подтвердите копирование.")
            result=archive.copy_archive(root,data.get("destination",""),self.manifest,progress=self.update,cancelled=self.cancel.is_set)
            return {"result":result}
        raise ValueError("Неизвестная операция.")

class Handler(BaseHTTPRequestHandler):
    server_version="MediaStudio"
    def log_message(self,*args):pass
    def host_ok(self):return self.headers.get("Host")==f"127.0.0.1:{self.server.server_port}"
    def send_bytes(self,data,content_type,status=200):
        self.send_response(status);self.send_header("Content-Type",content_type);self.send_header("Content-Length",str(len(data)))
        self.send_header("Cache-Control","no-store");self.send_header("Referrer-Policy","no-referrer");self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Content-Security-Policy","default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers();self.wfile.write(data)
    def json(self,data,status=200):
        self.send_bytes(json.dumps(data,ensure_ascii=False,default=str).encode("utf-8"),"application/json; charset=utf-8",status)
    def do_GET(self):
        if not self.host_ok():return self.json({"error":"Недопустимый адрес."},403)
        paths={"/":("index.html","text/html; charset=utf-8"),"/studio.css":("studio.css","text/css; charset=utf-8"),"/studio.js":("studio.js","text/javascript; charset=utf-8")}
        if self.path not in paths:return self.json({"error":"Не найдено."},404)
        name,kind=paths[self.path];self.send_bytes((UI/name).read_bytes(),kind)
    def do_POST(self):
        expected=f"http://127.0.0.1:{self.server.server_port}"
        supplied=self.headers.get("Authorization","")
        if not self.host_ok() or self.headers.get("Origin")!=expected or not hmac.compare_digest(supplied,"Bearer "+self.server.token):
            return self.json({"error":"Недопустимая локальная сессия."},403)
        if not self.path.startswith("/api/") or self.headers.get("Content-Type","").split(";")[0]!="application/json":
            return self.json({"error":"Некорректный запрос."},400)
        try:
            size=int(self.headers.get("Content-Length","0"))
            if size<0 or size>MAX_BODY:raise ValueError("Запрос слишком большой.")
            data=json.loads(self.rfile.read(size))
            if not isinstance(data,dict):raise ValueError("Некорректный запрос.")
        except (ValueError,TypeError,json.JSONDecodeError):return self.json({"error":"Некорректный или слишком большой запрос."},400)
        s=self.server.state;action=self.path[5:]
        if action=="progress":return self.json(s.progress)
        if action=="cancel":s.cancel.set();return self.json({"message":"Запрошена остановка между файлами."})
        if not s.lock.acquire(blocking=False):return self.json({"error":"Другая операция ещё выполняется."},409)
        s.cancel.clear();s.update(0)
        try:
            result=s.dispatch(action,data);self.json(result)
        except Exception as e:self.json({"error":str(e)[:800] or "Операция не выполнена."},400)
        finally:s.progress={"state":"idle","done":0,"total":0};s.lock.release()

def create_server(port=0):
    server=ThreadingHTTPServer(("127.0.0.1",port),Handler);server.daemon_threads=False;server.token=secrets.token_urlsafe(32);server.state=MediaState();return server
def main():
    parser=argparse.ArgumentParser(description="MIL1N Media Studio — локальная медиатека");parser.add_argument("--no-browser",action="store_true");args=parser.parse_args()
    server=create_server();url=f"http://127.0.0.1:{server.server_port}/#{server.token}"
    print("MIL1N Media Studio — только локальный доступ.\n"+url+"\nДля выхода нажмите Ctrl+C после завершения операций.",flush=True)
    if not args.no_browser:webbrowser.open(url)
    try:server.serve_forever()
    except KeyboardInterrupt:print("\nЗакрытие Studio.")
    finally:server.server_close()
if __name__=="__main__":main()
