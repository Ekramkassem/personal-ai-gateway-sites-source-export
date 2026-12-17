"""Bounded local operation registry, phase 1. No shell or generic execution."""
import ctypes
import hashlib
import json
import os
import platform
import re
import shutil
import stat
from pathlib import Path

ROOT=Path(__file__).resolve().parent.parent
EXCHANGE=ROOT/"RemoteExchange"
MAX_BYTES=16384
MAX_ITEMS=100
SCHEMAS={
    "system_status":{},
    "gateway_dashboard":{},
    "process_list":{"limit":"integer 1..100 (optional, default 50)"},
    "file_list":{"path":"relative directory (optional, default empty)"},
    "file_info":{"path":"relative file"},
    "file_read":{"path":"relative UTF-8 file","offset":"byte offset (optional, default 0)"},
    "capabilities":{},
}
def safe_path(root,rel,allow_root=False):
    if not isinstance(rel,str) or len(rel)>512:raise ValueError("path")
    if rel=="" and allow_root:parts=[]
    else:
        parts=rel.split("/")
        if any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_. -]{0,127}",p) or p.endswith((".", " ")) or p.split(".")[0].upper() in {"CON","PRN","AUX","NUL",*(f"COM{i}" for i in range(1,10)),*(f"LPT{i}" for i in range(1,10))} for p in parts):
            raise ValueError("path")
    q=root.joinpath(*parts)
    for x in (q,*q.parents):
        s=x.lstat()
        if stat.S_ISLNK(s.st_mode) or getattr(s,"st_file_attributes",0)&1024:raise ValueError("reparse")
    return q
def regular(p):
    s=p.stat()
    if not stat.S_ISREG(s.st_mode) or s.st_nlink!=1:raise ValueError("not regular single-link file")
    return s
def system_status():
    class MEM(ctypes.Structure):
        _fields_=[("length",ctypes.c_ulong),("load",ctypes.c_ulong)]+[(x,ctypes.c_ulonglong) for x in ("total","available","page_total","page_available","virtual_total","virtual_available","extended")]
    m=MEM();m.length=ctypes.sizeof(m)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):raise OSError("memory query")
    d=shutil.disk_usage(ROOT)
    return {"os":platform.system(),"logical_cpus":os.cpu_count(),"memory_total_bytes":m.total,"memory_available_bytes":m.available,"memory_load_percent":m.load,"workspace_disk_total_bytes":d.total,"workspace_disk_free_bytes":d.free}
def processes(limit):
    from ctypes import wintypes as w
    class ENTRY(ctypes.Structure):
        _fields_=[("size",w.DWORD),("usage",w.DWORD),("pid",w.DWORD),("heap",ctypes.c_size_t),("module",w.DWORD),("threads",w.DWORD),("parent",w.DWORD),("priority",w.LONG),("flags",w.DWORD),("exe",w.WCHAR*260)]
    k=ctypes.WinDLL("kernel32",use_last_error=True)
    k.CreateToolhelp32Snapshot.argtypes=[w.DWORD,w.DWORD];k.CreateToolhelp32Snapshot.restype=w.HANDLE
    k.Process32FirstW.argtypes=k.Process32NextW.argtypes=[w.HANDLE,ctypes.POINTER(ENTRY)]
    k.Process32FirstW.restype=k.Process32NextW.restype=w.BOOL
    k.CloseHandle.argtypes=[w.HANDLE];k.CloseHandle.restype=w.BOOL
    h=k.CreateToolhelp32Snapshot(2,0)
    if h in (None,ctypes.c_void_p(-1).value):raise OSError("process snapshot")
    rows=[];e=ENTRY();e.size=ctypes.sizeof(e)
    try:
        ok=k.Process32FirstW(h,ctypes.byref(e))
        if not ok:raise OSError("process enumeration")
        while ok and len(rows)<limit:
            rows.append({"pid":e.pid,"name":e.exe,"threads":e.threads})
            ok=k.Process32NextW(h,ctypes.byref(e))
        return {"processes":rows,"truncated":bool(ok)}
    finally:k.CloseHandle(h)
def integer(v,lo,hi):
    if type(v)!=int or not lo<=v<=hi:raise ValueError("integer range")
    return v
def args_only(args,allowed,required=()):
    if not isinstance(args,dict) or set(args)-set(allowed) or set(required)-set(args):raise ValueError("arguments")
def dispatch(operation,args,root=EXCHANGE):
    if operation not in SCHEMAS:raise ValueError("unsupported operation")
    if operation=="capabilities":
        args_only(args,());return {"protocol":2,"operations":SCHEMAS,"scope":"RemoteExchange","mutating":False}
    if operation=="system_status":
        args_only(args,());return system_status()
    if operation=="gateway_dashboard":
        args_only(args,())
        import dashboard
        return dashboard.snapshot()
    if operation=="process_list":
        args_only(args,("limit",));return processes(integer(args.get("limit",50),1,MAX_ITEMS))
    if operation=="file_list":
        args_only(args,("path",));p=safe_path(root,args.get("path",""),True)
        rows=[];seen=0
        with os.scandir(p) as entries:
            for e in entries:
                seen+=1
                if seen>MAX_ITEMS:break
                try:
                    q=safe_path(root,(p.relative_to(root)/e.name).as_posix())
                    s=q.stat()
                    if stat.S_ISDIR(s.st_mode):rows.append({"name":e.name,"type":"directory"})
                    elif stat.S_ISREG(s.st_mode) and s.st_nlink==1:rows.append({"name":e.name,"type":"file","size":s.st_size})
                except (OSError,ValueError):continue
        return {"entries":sorted(rows,key=lambda x:x["name"]),"truncated":seen>MAX_ITEMS}
    args_only(args,("path","offset") if operation=="file_read" else ("path",),("path",))
    p=safe_path(root,args["path"]);s=regular(p)
    if operation=="file_info":return {"size":s.st_size,"mtime_ns":s.st_mtime_ns}
    offset=integer(args.get("offset",0),0,s.st_size)
    with p.open("rb") as f:
        opened=os.fstat(f.fileno())
        if (opened.st_dev,opened.st_ino)!=(s.st_dev,s.st_ino) or opened.st_nlink!=1:raise ValueError("file changed")
        f.seek(offset);data=f.read(MAX_BYTES)
    # UTF-8 chunks only; if at a split multibyte character, shorten chunk.
    if offset+len(data)<s.st_size:
        for n in range(4):
            try:text=data.decode("utf-8");break
            except UnicodeDecodeError as e:
                if e.reason!="unexpected end of data" or not data:raise ValueError("not UTF-8 text")
                data=data[:-1]
        else:raise ValueError("not UTF-8 text")
    else:text=data.decode("utf-8")
    return {"text":text,"offset":offset,"next_offset":offset+len(data),"eof":offset+len(data)>=s.st_size,"chunk_sha256":hashlib.sha256(data).hexdigest()}
def result(operation,args,root=EXCHANGE):
    try:
        v={"ok":True,"data":dispatch(operation,args,root)}
        if len(json.dumps(v,ensure_ascii=True).encode())>48000:raise ValueError("result limit")
        return v
    except (OSError,ValueError,TypeError,UnicodeError,OverflowError) as e:
        code=getattr(e,"code",None) or type(e).__name__
        detail=str(e).strip()[:240] if str(e) else type(e).__name__
        return {"ok":False,"error":type(e).__name__,"error_code":code,"detail":detail}
