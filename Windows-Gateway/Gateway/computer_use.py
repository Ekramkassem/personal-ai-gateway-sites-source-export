"""Computer-use smoke test: interact only with our own disposable WinForms window."""
import ctypes, json, subprocess, time, uuid
from pathlib import Path
from pywinauto import Application
from PIL import Image
import win32gui, win32ui, win32con

ROOT=Path(__file__).resolve().parent.parent
def capture(hwnd,path):
    # PrintWindow targets the fixture HWND, never capture the user's full desktop.
    l,t,r,b=win32gui.GetWindowRect(hwnd)
    width,height=r-l,b-t
    if not 100<=width<=1000 or not 100<=height<=1000: raise RuntimeError("Unexpected window size")
    dc=win32gui.GetWindowDC(hwnd)
    src=win32ui.CreateDCFromHandle(dc); dest=src.CreateCompatibleDC()
    bmp=win32ui.CreateBitmap(); bmp.CreateCompatibleBitmap(src,width,height);dest.SelectObject(bmp)
    try:
        if ctypes.windll.user32.PrintWindow(hwnd,dest.GetSafeHdc(),2)!=1: raise RuntimeError("Window capture failed")
        image=Image.frombuffer("RGB",(width,height),bmp.GetBitmapBits(True),"raw","BGRX",0,1)
        if not any(a!=b for a,b in image.getextrema()): raise RuntimeError("Blank capture")
        image.save(path)
        return {"width":width,"height":height}
    finally:
        win32gui.DeleteObject(bmp.GetHandle());dest.DeleteDC();src.DeleteDC();win32gui.ReleaseDC(hwnd,dc)
def smoke():
    token=uuid.uuid4().hex
    title="AI Workspace UI Test "+token[:8]
    path=ROOT/"Checkpoints"/("ui-"+token+".png")
    ps=Path(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
    proc=subprocess.Popen([str(ps),"-NoProfile","-STA","-File",str(ROOT/"Gateway"/"computer_fixture.ps1"),"-Title",title],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        app=Application(backend="uia").connect(process=proc.pid,timeout=15)
        window=app.window(title=title)
        window.wait("visible",timeout=15)
        button=window.child_window(title="Test action",control_type="Button")
        button.wait("ready",timeout=10)
        button.invoke()
        window.child_window(title="ACTION PASSED",control_type="Text").wait("exists",timeout=5)
        size=capture(window.handle,path)
        return {"passed":True,"action":"UI Automation button invoke","capture":path.name,"size":size}
    finally:
        # Terminate only the process this test created.
        if proc.poll() is None:
            proc.terminate()
            try: proc.wait(timeout=5)
            except subprocess.TimeoutExpired: proc.kill();proc.wait()
if __name__=="__main__":
    print(json.dumps(smoke()))
