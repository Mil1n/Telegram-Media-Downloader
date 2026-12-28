"""Create a local media catalogue from explicitly selected, authorized folder metadata."""
import stat
from collections import Counter
from datetime import datetime, timezone
import argparse
from html import escape
from pathlib import Path
import sys

STYLE = """*{box-sizing:border-box}body{font:16px/1.6 system-ui,sans-serif;background:#0d1523;color:#e8eef8;margin:0}main{max-width:1000px;margin:auto;padding:30px 16px}h1{font-size:clamp(1.7rem,5vw,2.7rem);margin-bottom:0}p{color:#bdcada}section{border:1px solid #536a83;padding:18px;border-radius:12px;margin:18px 0;background:#17263a}.cards{display:flex;flex-wrap:wrap;gap:14px}.card{flex:1;min-width:150px;padding:12px;border:1px solid #536a83;border-radius:9px}.card b{display:block;font-size:1.55rem;color:#79e3cd}table{width:100%;border-collapse:collapse;overflow-wrap:anywhere}th,td{text-align:left;padding:9px;border-bottom:1px solid #42556a}th{color:#a7e8e1}.changed{background:#263c49}caption{text-align:left;color:#bdcada;margin:8px}a{color:#88f5e1}@media(max-width:500px){table{font-size:13px}th,td{padding:5px}}"""
def safe(value):
    return escape("not available" if value is None else str(value), quote=True)

def page(title, note, body):
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
            '<title>'+safe(title)+'</title><style>'+STYLE+'</style></head><body><main><h1>'+safe(title)+'</h1><p>'+safe(note)+'</p>'+body+'</main></body></html>')

def cards(items):
    return '<div class="cards">'+''.join('<div class="card"><span>'+safe(label)+'</span><b>'+safe(value)+'</b></div>' for label,value in items)+'</div>'

def table(headers, rows, highlight=None):
    highlight=highlight or set()
    return ('<section><table><thead><tr>'+''.join('<th scope="col">'+safe(h)+'</th>' for h in headers)
        +'</tr></thead><tbody>'+''.join('<tr'+(' class="changed"' if i in highlight else '')+'>'+''.join('<td>'+safe(value)+'</td>' for value in row)+'</tr>' for i,row in enumerate(rows))+'</tbody></table></section>')

def emit(html, output):
    if output is None:
        print(html)
    else:
        with output.open("x", encoding="utf-8") as file:
            file.write(html+"\n")
        print("Saved local report.")

TYPE={"jpg":"Image","jpeg":"Image","png":"Image","webp":"Image","gif":"Image","bmp":"Image","svg":"Image","mp4":"Video","webm":"Video","mov":"Video","avi":"Video","mkv":"Video","wav":"Audio","mp3":"Audio","ogg":"Audio","m4a":"Audio","flac":"Audio","opus":"Audio","pdf":"Document","txt":"Document"}
LIMIT=10000

def classify(name):
    extension=Path(name).suffix.lower().lstrip(".")
    return TYPE.get(extension,"Other")

def list_files(folder):
    if not folder.is_dir() or folder.is_symlink():
        raise ValueError("Choose a real local folder.")
    rows=[]
    for child in folder.iterdir():
        info=child.lstat()
        if not stat.S_ISREG(info.st_mode):
            continue
        if len(rows)>=LIMIT:
            raise ValueError("Too many files (limit 10,000). Choose a smaller folder.")
        rows.append((child.name,classify(child.name),info.st_size,datetime.fromtimestamp(info.st_mtime,timezone.utc).strftime("%Y-%m-%d")))
    return rows

def summarize(rows,kind=None,query=""):
    query=query.casefold()
    rows=sorted((r for r in rows if (kind is None or r[1]==kind) and query in r[0].casefold()),key=lambda r:(r[1],r[0].casefold()))
    counts=Counter(r[1] for r in rows)
    return rows,counts,sum(r[2] for r in rows)

def size_text(n):
    value=float(n)
    for unit in ("B","KiB","MiB","GiB","TiB"):
        if value<1024 or unit=="TiB":
            return f"{value:.0f} {unit}" if unit=="B" else f"{value:.1f} {unit}"
        value/=1024

def render(rows,kind=None,query=""):
    rows,counts,total=summarize(rows,kind,query)
    body=cards([("Files",len(rows)),("Total size",size_text(total)),("Categories",len(counts))])
    body+='<h2>Categories</h2>'+table(("Type by filename extension","Count"),sorted(counts.items()))
    body+='<h2>File catalogue</h2>'+table(("Name","Type by extension","Size","Modified UTC"),[(name,kind,size_text(n),when) for name,kind,n,when in rows])
    return page("Local media catalogue","Only filename, file size and modification date from the selected folder. Files remain unmoved and unopened. No Telegram connection; classify only files you are authorized to keep.",body)

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder",type=Path,help="Authorized existing local folder, non-recursive")
    parser.add_argument("--type",choices=sorted(set(TYPE.values())|{"Other"}),dest="kind")
    parser.add_argument("--query",default="",help="Filter by filename")
    parser.add_argument("--output",type=Path,help="New local HTML file")
    args=parser.parse_args(argv)
    try:
        emit(render(list_files(args.folder),args.kind,args.query),args.output)
        return 0
    except (OSError,ValueError,OverflowError) as error:
        print("Error: "+str(error),file=sys.stderr)
        return 1
if __name__=="__main__":
    raise SystemExit(main())
