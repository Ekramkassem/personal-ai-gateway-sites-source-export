"""Window-scoped UI primitives for the authenticated Gateway worker."""
import ctypes, json, os, re, subprocess, sys, time, uuid, io, base64
from ctypes import wintypes
from pathlib import Path
ctypes.windll.user32.SetProcessDPIAware()
import psutil, pyautogui as mouse, win32gui, win32process, win32ui
from pywinauto import Application
from PIL import Image
ROOT=Path(__file__).resolve().parent.parent
mouse.FAILSAFE=True
mouse.PAUSE=.15
U=ctypes.windll.user32
U.GetAncestor.argtypes=[wintypes.HWND,wintypes.UINT];U.GetAncestor.restype=wintypes.HWND
U.GetDpiForWindow.argtypes=[wintypes.HWND];U.GetDpiForWindow.restype=wintypes.UINT
KEYS={"tab","enter","esc","backspace","delete","left","right","up","down","home","end","pageup","pagedown","space"}
KINDS={"observe","capture","invoke","set_text","focus","type","insert_text","key","click","move","drag","scroll"}
# SendInput accepts Unicode UTF-16 code units without touching the clipboard.
class KeyboardInput(ctypes.Structure):
    _fields_=[("wVk",wintypes.WORD),("wScan",wintypes.WORD),("dwFlags",wintypes.DWORD),("time",wintypes.DWORD),("dwExtraInfo",ctypes.c_size_t)]
class MouseInput(ctypes.Structure):
    _fields_=[("dx",wintypes.LONG),("dy",wintypes.LONG),("mouseData",wintypes.DWORD),("dwFlags",wintypes.DWORD),("time",wintypes.DWORD),("dwExtraInfo",ctypes.c_size_t)]
class InputUnion(ctypes.Union):
    _fields_=[("ki",KeyboardInput),("mi",MouseInput)]
class Input(ctypes.Structure):
    _fields_=[("type",wintypes.DWORD),("data",InputUnion)]
U.SendInput.argtypes=[wintypes.UINT,ctypes.POINTER(Input),ctypes.c_int]
U.SendInput.restype=wintypes.UINT

def insert_unicode(text,guard):
    if not isinstance(text,str) or not 1<=len(text)<=2000 or not all(ch.isprintable() for ch in text):
        raise ValueError("Printable text only, 1-2000 characters")
    # Small batches limit exposure if focus changes while typing.
    for start in range(0,len(text),32):
        guard()
        mouse.failSafeCheck()
        raw=text[start:start+32].encode("utf-16-le")
        units=[int.from_bytes(raw[i:i+2],"little") for i in range(0,len(raw),2)]
        events=(Input*(2*len(units)))()
        for i,u in enumerate(units):
            events[2*i].type=events[2*i+1].type=1
            events[2*i].data.ki=KeyboardInput(0,u,4,0,0)
            events[2*i+1].data.ki=KeyboardInput(0,u,6,0,0)
        if U.SendInput(len(events),events,ctypes.sizeof(Input))!=len(events):
            raise RuntimeError("Partial Unicode input; inspect before retry")
    guard()

def require_interactive():
    sid=wintypes.DWORD()
    if not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(),ctypes.byref(sid)) or sid.value==0:
        raise RuntimeError("Interactive user session required")
    if ctypes.windll.shell32.IsUserAnAdmin():
        raise RuntimeError("Elevated desktop execution is prohibited")
def root(hwnd):
    return int(U.GetAncestor(hwnd,2) or 0)
def targets(exe,title):
    if not isinstance(exe,str) or not re.fullmatch(r"[\w .()-]{1,100}\.exe",exe,re.I) or not isinstance(title,str) or not 1<=len(title)<=200:
        raise ValueError("Exact executable name and title required")
    found=[]
    def visit(h,_):
        if not win32gui.IsWindowVisible(h) or win32gui.GetWindowText(h)!=title:return
        try:
            _,pid=win32process.GetWindowThreadProcessId(h)
            p=psutil.Process(pid)
            if p.name().casefold()==exe.casefold():found.append({"hwnd":h,"pid":pid,"exe":p.name(),"title":title,"created":p.create_time()})
        except (psutil.Error,OSError):pass
    win32gui.EnumWindows(visit,None)
    return found[:10]
def capture(h,preview_region=None):
    l,t,r,b=win32gui.GetWindowRect(h);w,hgt=r-l,b-t
    if not (100<=w<=4096 and 100<=hgt<=2160):raise RuntimeError("Window dimensions outside limits")
    dc=win32gui.GetWindowDC(h);src=win32ui.CreateDCFromHandle(dc)
    # PrintWindow may render a DPI-unaware app at logical size on a scaled desktop.
    target_dpi=U.GetDpiForWindow(h);system_dpi=U.GetDpiForSystem()
    if not target_dpi or not system_dpi:raise RuntimeError("DPI unavailable")
    rw,rh=w,hgt
    if target_dpi<system_dpi:
        rw,rh=round(w*target_dpi/system_dpi),round(hgt*target_dpi/system_dpi)
    dest=src.CreateCompatibleDC();bmp=win32ui.CreateBitmap();bmp.CreateCompatibleBitmap(src,rw,rh)
    dest.SelectObject(bmp)
    try:
        if U.PrintWindow(h,dest.GetSafeHdc(),2)!=1:raise RuntimeError("Window capture failed")
        im=Image.frombuffer("RGB",(rw,rh),bmp.GetBitmapBits(True),"raw","BGRX",0,1)
        if (rw,rh)!=(w,hgt):im=im.resize((w,hgt),Image.Resampling.BILINEAR)
        if not any(a!=b for a,b in im.getextrema()):raise RuntimeError("Blank capture")
        path=ROOT/"Checkpoints"/("ui-"+uuid.uuid4().hex+".png")
        im.save(path)
        result={"name":path.name,"width":w,"height":hgt,"bytes":path.stat().st_size,"target_dpi":target_dpi,"system_dpi":system_dpi,"render_size":[rw,rh],"coordinate_space":"window-relative pixels; verify with UIA"}
        if preview_region is not None:
            if not isinstance(preview_region,list) or len(preview_region)!=4 or any(type(v) is not int for v in preview_region):
                raise ValueError("Preview region must be [left,top,width,height]")
            x,y,cw,ch=preview_region
            if x<0 or y<0 or cw<32 or ch<32 or x+cw>w or y+ch>hgt:
                raise ValueError("Preview outside target window")
            crop=im.crop((x,y,x+cw,y+ch))
            crop.thumbnail((1400,1000),Image.Resampling.LANCZOS)
            for _ in range(8):
                stream=io.BytesIO();crop.save(stream,format="JPEG",quality=65,optimize=True)
                data=stream.getvalue()
                if len(data)<=12000:break
                crop=crop.resize((max(1,int(crop.width*.8)),max(1,int(crop.height*.8))),Image.Resampling.LANCZOS)
            else:raise RuntimeError("Preview too large")
            result["preview"]={"mime":"image/jpeg","region":preview_region,"size":[crop.width,crop.height],"bytes":len(data),"base64":base64.b64encode(data).decode("ascii")}
        return result
    finally:
        win32gui.DeleteObject(bmp.GetHandle());dest.DeleteDC();src.DeleteDC();win32gui.ReleaseDC(h,dc)
def minimized(target):
    """Validate an exact visible window without showing or focusing it."""
    h=target["hwnd"]
    if not win32gui.IsWindow(h):raise RuntimeError("Invalid window handle")
    if not win32gui.IsWindowVisible(h):raise RuntimeError("Target hidden")
    _,pid=win32process.GetWindowThreadProcessId(h)
    if pid!=target["pid"]:raise RuntimeError("Target identity changed")
    proc=psutil.Process(pid)
    if (proc.create_time()!=target["created"] or proc.name().casefold()!=target["exe"].casefold()
            or win32gui.GetWindowText(h)!=target["title"]):
        raise RuntimeError("Target identity changed")
    return bool(win32gui.IsIconic(h))


def restore_approved(target):
    # Called only after authenticated Gateway authorization and a durable dispatch ACK.
    h=target["hwnd"]
    if not minimized(target):raise RuntimeError("Restore state changed")
    if not win32gui.IsWindowVisible(h):raise RuntimeError("Target hidden")
    win32gui.ShowWindow(h,9)  # SW_RESTORE
    if minimized(target):raise RuntimeError("Target minimized")
    if root(win32gui.GetForegroundWindow())!=h:raise RuntimeError("Target lost foreground")


class Session:
    def __init__(self,target):
        self.target=target;self.hwnd=target["hwnd"];self.pid=target["pid"];self.deadline=time.monotonic()+75
        self.check()
        self.app=Application(backend="uia").connect(process=self.pid,timeout=5)
        self.window=self.app.window(handle=self.hwnd)
    def check(self,foreground=False):
        if time.monotonic()>self.deadline:raise RuntimeError("Session deadline")
        h=self.hwnd
        if minimized(self.target):raise RuntimeError("Target minimized")
        if foreground and root(win32gui.GetForegroundWindow())!=h:raise RuntimeError("Target lost foreground")
    before_input = staticmethod(lambda: None)
    def activate(self):
        self.check()
        if root(win32gui.GetForegroundWindow())!=self.hwnd:
            self.before_input();self.window.set_focus();time.sleep(.15)
        self.check(True)
    def controls(self):
        self.check()
        todo=list(self.window.wrapper_object().children());out=[]
        l,t,_,_=win32gui.GetWindowRect(self.hwnd)
        while todo and len(out)<80:
            c=todo.pop(0);e=c.element_info
            try:
                # Never extract editable values or password values.
                rect=c.rectangle()
                out.append({"name":str(e.name or "")[:160],"id":str(e.automation_id or "")[:120],"type":str(e.control_type),"enabled":bool(c.is_enabled()),"rect":[rect.left-l,rect.top-t,rect.right-l,rect.bottom-t]})
                if len(todo)<80:todo.extend(c.children()[:80-len(todo)])
            except Exception:continue
        return out
    def element(self,step):
        selector=step.get("selector")
        if not isinstance(selector,dict) or not selector or set(selector)-{"auto_id","title","control_type"} or any(not isinstance(v,str) or not 1<=len(v)<=160 for v in selector.values()):raise ValueError("Invalid selector")
        if not ("auto_id" in selector or "title" in selector):raise ValueError("Specify exact automation ID or title")
        c=self.window.child_window(**selector).wrapper_object()
        if c.element_info.process_id!=self.pid or not c.is_visible() or not c.is_enabled():raise RuntimeError("Element unavailable")
        try:
            if c.element_info.element.CurrentIsPassword:raise ValueError("Password controls not supported")
        except AttributeError:raise RuntimeError("Cannot verify element privacy property")
        return c
    def point(self,x,y):
        self.check(True)
        l,t,r,b=win32gui.GetWindowRect(self.hwnd)
        if type(x) is not int or type(y) is not int or not 0<x<r-l-1 or not 0<y<b-t-1:raise ValueError("Point outside window")
        p=(l+x,t+y)
        if not (0<=p[0]<mouse.size().width and 0<=p[1]<mouse.size().height):raise RuntimeError("Point outside primary screen")
        if root(win32gui.WindowFromPoint(p))!=self.hwnd:raise RuntimeError("Point obstructed or belongs to another window")
        return p
    def focus_allowed(self):
        self.check(True)
        # UIA focused element: reject password field or different process.
        from pywinauto.uia_defines import IUIA
        e=IUIA().iuia.GetFocusedElement()
        if e.CurrentProcessId!=self.pid or e.CurrentIsPassword:raise RuntimeError("Focused element not allowed")
    def step(self,s):
        self.check()
        if not isinstance(s,dict) or s.get("action") not in KINDS:raise ValueError("Unknown action")
        a=s["action"]
        if a=="observe":return {"action":a,"controls":self.controls()}
        if a=="capture":return {"action":a,**capture(self.hwnd,s.get("preview_region"))}
        if a in ("invoke","focus","set_text"):
            c=self.element(s)
            if a=="invoke":self.before_input();c.invoke()
            elif a=="focus":self.activate();self.before_input();c.set_focus();self.focus_allowed()
            else:
                v=s.get("text")
                if not isinstance(v,str) or len(v)>1000 or c.element_info.control_type!="Edit":raise ValueError("Edit field and bounded text required")
                self.before_input();c.set_edit_text(v)
            return {"action":a,"ok":True}
        self.activate()
        if a=="type":
            v=s.get("text")
            if not isinstance(v,str) or not 1<=len(v)<=120 or not all(32<=ord(ch)<=126 for ch in v):raise ValueError("Physical typing: printable ASCII only; Unicode via set_text")
            self.focus_allowed()
            for ch in v:
                self.focus_allowed();self.before_input();self.focus_allowed();mouse.write(ch,interval=.02)
        elif a=="insert_text":
            def guard():
                self.focus_allowed()
                self.before_input()
                self.focus_allowed()
            insert_unicode(s.get("text"),guard)
        elif a=="key":
            key=s.get("key")
            if key not in KEYS and key!="ctrl+a":raise ValueError("Key outside allowlist")
            self.focus_allowed()
            self.before_input()
            self.focus_allowed()
            if key=="ctrl+a":mouse.hotkey("ctrl","a")
            else:mouse.press(key)
        else:
            pos=self.point(s.get("x"),s.get("y"))
            def checked_position():
                self.before_input()
                if self.point(s["x"],s["y"])!=pos:raise RuntimeError("Target identity changed")
                return pos
            if a=="move":mouse.moveTo(*checked_position())
            elif a=="click":mouse.click(*checked_position())
            elif a=="scroll":
                n=s.get("amount")
                if type(n) is not int or not 1<=abs(n)<=5:raise ValueError("Invalid scroll")
                mouse.moveTo(*checked_position());self.point(s["x"],s["y"]);mouse.scroll(n)
            elif a=="drag":
                dest=self.point(s.get("to_x"),s.get("to_y"))
                # Check intermediate points, release button even if the target changes.
                for f in (.25,.5,.75):
                    self.point(round(s["x"]+(s["to_x"]-s["x"])*f),round(s["y"]+(s["to_y"]-s["y"])*f))
                mouse.moveTo(*checked_position());self.point(s["x"],s["y"]);mouse.mouseDown()
                try:
                    for f in (.25,.5,.75,1):
                        self.check(True)
                        x=round(s["x"]+(s["to_x"]-s["x"])*f);y=round(s["y"]+(s["to_y"]-s["y"])*f)
                        mouse.moveTo(*self.point(x,y),duration=.1)
                finally:mouse.mouseUp()
        self.check(True)
        return {"action":a,"ok":True}
def execute(exe,title,hwnd,steps,expected_pid=None,expected_created=None):
    raise PermissionError(
        "Direct desktop execution is disabled; use authenticated Gateway desktop jobs"
    )

def smoke():
    token=uuid.uuid4().hex;title="AI Workspace Desktop Test "+token[:8]
    ps=r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    proc=subprocess.Popen([ps,"-NoProfile","-STA","-File",str(ROOT/"Gateway/desktop_fixture.ps1"),"-Title",title],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        app=Application(backend="uia").connect(process=proc.pid,timeout=15)
        win=app.window(title=title);win.wait("visible",timeout=15)
        t=targets("powershell.exe",title)
        if len(t)!=1 or t[0]["pid"]!=proc.pid:raise RuntimeError("Fixture identity failed")
        s=Session(t[0])
        result={}
        controls=s.step({"action":"observe"})["controls"]
        result["observe"]=len(controls)
        edit={"auto_id":"AIInput","control_type":"Edit"}
        button={"title":"Apply test","control_type":"Button"}
        s.step({"action":"set_text","selector":edit,"text":"Unicode test \u0645\u0631\u062d\u0628\u0627"})
        s.step({"action":"invoke","selector":button})
        win.child_window(title="APPLIED: Unicode test \u0645\u0631\u062d\u0628\u0627",control_type="Text").wait("exists",timeout=4)
        result["uia_text_invoke"]=True
        s.step({"action":"set_text","selector":edit,"text":""})
        s.step({"action":"focus","selector":edit})
        s.step({"action":"type","text":"Keyboard 123"})
        actual=s.element({"selector":edit}).get_value()
        if actual!="Keyboard 123":raise RuntimeError("Fixture keyboard mismatch: "+repr(actual))
        s.step({"action":"key","key":"backspace"})
        if s.element({"selector":edit}).get_value()!="Keyboard 12":raise RuntimeError("Physical key mismatch")
        s.step({"action":"type","text":"3"})
        result["keyboard"]=True
        # Compare identical content and confirm both paths really wrote it.
        sample="Speed test 0123456789 ABCDEFGHIJKLMNOPQRST"
        s.step({"action":"set_text","selector":edit,"text":""})
        s.step({"action":"focus","selector":edit})
        start=time.perf_counter()
        s.step({"action":"type","text":sample})
        if s.element({"selector":edit}).get_value()!=sample:raise RuntimeError("Baseline input mismatch")
        slow=time.perf_counter()-start
        s.step({"action":"set_text","selector":edit,"text":""})
        s.step({"action":"focus","selector":edit})
        start=time.perf_counter()
        s.step({"action":"insert_text","text":sample})
        if s.element({"selector":edit}).get_value()!=sample:raise RuntimeError("Fast input mismatch")
        fast=time.perf_counter()-start
        s.step({"action":"set_text","selector":edit,"text":""})
        s.step({"action":"focus","selector":edit})
        mixed="Arabic test مرحبا 123"
        s.step({"action":"insert_text","text":mixed})
        if s.element({"selector":edit}).get_value()!=mixed:raise RuntimeError("Fast Unicode mismatch")
        result["fast_input"]={"passed":True,"characters":len(sample),"legacy_seconds":round(slow,3),"bulk_seconds":round(fast,3),"speedup":round(slow/max(.001,fast),2)}
        s.step({"action":"set_text","selector":edit,"text":"Keyboard 123"})
        l,t,_,_=win32gui.GetWindowRect(s.hwnd)
        r=s.element({"selector":button}).rectangle()
        s.step({"action":"click","x":(r.left+r.right)//2-l,"y":(r.top+r.bottom)//2-t})
        win.child_window(title="APPLIED: Keyboard 123",control_type="Text").wait("exists",timeout=4)
        result["click"]=True
        panel=s.element({"selector":{"auto_id":"MouseSurface"}}).rectangle()
        x,y=panel.left-l+25,panel.top-t+25
        s.step({"action":"move","x":x,"y":y})
        s.step({"action":"click","x":x,"y":y})
        win.child_window(title="CLICK PASSED",control_type="Text").wait("exists",timeout=4)
        s.step({"action":"drag","x":x,"y":y,"to_x":x+70,"to_y":y+20})
        win.child_window(title="DRAG PASSED",control_type="Text").wait("exists",timeout=4)
        result["drag"]=True
        s.step({"action":"scroll","x":x+70,"y":y+20,"amount":1})
        win.child_window(title="SCROLL PASSED",control_type="Text").wait("exists",timeout=4)
        result["scroll"]=True
        try:s.step({"action":"click","x":-1,"y":-1})
        except ValueError:result["outside_rejected"]=True
        else:raise RuntimeError("Invalid point accepted")
        result["capture"]=s.step({"action":"capture","preview_region":[10,10,400,220]})
        preview=result["capture"]["preview"]
        assert preview["bytes"]<=12000
        with Image.open(io.BytesIO(base64.b64decode(preview["base64"]))) as decoded:
            assert list(decoded.size)==preview["size"] and decoded.format=="JPEG"
        return {"passed":True,**result}
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:proc.wait(timeout=5)
            except subprocess.TimeoutExpired:proc.kill();proc.wait()
def sequence_smoke():
    """Two owned disposable fixtures; never bypass consent for a real window."""
    import window_sequence as seq
    procs=[]
    plan=[]
    owned={}
    edit={"auto_id":"AIInput","control_type":"Edit"}
    button={"title":"Apply test","control_type":"Button"}
    ps=r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    try:
        for i in range(2):
            title="AI Workspace Sequence Test "+uuid.uuid4().hex[:8]
            proc=subprocess.Popen([ps,"-NoProfile","-STA","-File",str(ROOT/"Gateway/desktop_fixture.ps1"),"-Title",title],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW)
            procs.append(proc)
            app=Application(backend="uia").connect(process=proc.pid,timeout=15)
            win=app.window(title=title);win.wait("visible",timeout=15)
            found=targets("powershell.exe",title)
            if len(found)!=1 or found[0]["pid"]!=proc.pid:raise RuntimeError("Sequence fixture identity failed")
            target=found[0]
            owned[target["hwnd"]]=(target,win,proc)
            plan.append({**target,"steps":[{"action":"focus","selector":edit},{"action":"insert_text","text":f"Fixture {i+1}"},{"action":"invoke","selector":button}]})
        def dispatch(payload):
            target,win,proc=owned[payload["hwnd"]]
            if proc.poll() is not None or payload["expected_pid"]!=proc.pid or payload["expected_created"]!=target["created"] or payload["title"]!=target["title"]:raise RuntimeError("Owned fixture identity changed")
            session=Session(target)
            results=[session.step(s) for s in payload["steps"]]
            expected=payload["steps"][1]["text"]
            win.child_window(title="APPLIED: "+expected,control_type="Text").wait("exists",timeout=4)
            return {"target":target,"results":results}
        result=seq.execute(plan,dispatch)
        if not result.get("ok") or len(result["completed"])!=2:raise RuntimeError("Owned window sequence failed: "+json.dumps(result)[:500])
        # Inspect both independent field values after switching windows.
        for i,b in enumerate(plan):
            session=Session(owned[b["hwnd"]][0])
            if session.element({"selector":edit}).get_value()!=f"Fixture {i+1}":raise RuntimeError("Sequence field mismatch")
        return {"passed":True,"windows":2,"actions":6,"independent_fields":True,"scope":"owned disposable fixtures"}
    finally:
        for proc in reversed(procs):
            if proc.poll() is None:
                proc.terminate()
                try:proc.wait(timeout=5)
                except subprocess.TimeoutExpired:proc.kill();proc.wait()

if __name__=="__main__":
    try:
        require_interactive()
        if sys.argv[1:]==["--self-test"]:
            r=smoke()
            r["sequence"]=sequence_smoke()
        elif not sys.argv[1:]:
            raw=sys.stdin.read(32769)
            if len(raw)>32768:raise ValueError("Input too large")
            args=json.loads(raw);op=args.pop("operation")
            if op=="find":r={"targets":targets(**args)}
            elif op=="execute":r=execute(**args)
            else:raise ValueError("Invalid operation")
        else:raise ValueError("Invalid arguments")
        print(json.dumps(r,ensure_ascii=True))
    except Exception as e:
        print(json.dumps({"passed":False,"error":type(e).__name__,"message":str(e)[:500]},ensure_ascii=True))
        raise SystemExit(1)
