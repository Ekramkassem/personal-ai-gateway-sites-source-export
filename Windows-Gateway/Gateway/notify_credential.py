"""Read the fixed, user-authorized Gmail credential from Windows Credential Manager."""
import ctypes
from ctypes import wintypes
import os,re

TARGET="Personal AI Gateway SMTP"
SENDER="yosiffathy2020@gmail.com"

def read_password():
    if os.name!="nt" or os.environ.get("USERNAME","").casefold()!="yosif":return None
    class Credential(ctypes.Structure):
        _fields_=[("Flags",wintypes.DWORD),("Type",wintypes.DWORD),("TargetName",wintypes.LPWSTR),("Comment",wintypes.LPWSTR),("LastWritten",wintypes.FILETIME),("CredentialBlobSize",wintypes.DWORD),("CredentialBlob",ctypes.POINTER(ctypes.c_ubyte)),("Persist",wintypes.DWORD),("AttributeCount",wintypes.DWORD),("Attributes",ctypes.c_void_p),("TargetAlias",wintypes.LPWSTR),("UserName",wintypes.LPWSTR)]
    api=ctypes.WinDLL("Advapi32",use_last_error=True)
    p=ctypes.POINTER(Credential)()
    api.CredReadW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ctypes.POINTER(ctypes.POINTER(Credential))]
    api.CredReadW.restype=wintypes.BOOL
    api.CredFree.argtypes=[ctypes.c_void_p]
    if not api.CredReadW(TARGET,1,0,ctypes.byref(p)):return None
    try:
        c=p.contents
        if c.UserName!=SENDER or not 0<c.CredentialBlobSize<=128:return None
        password=ctypes.string_at(c.CredentialBlob,c.CredentialBlobSize).decode("utf-16-le").replace(" ","")
        return password if re.fullmatch("[a-zA-Z0-9]{16}",password) else None
    except (ValueError,UnicodeError):return None
    finally:api.CredFree(p)

def configuration():
    password=read_password()
    if not password:return None
    return {"HOST":"smtp.gmail.com","SENDER":SENDER,"USERNAME":SENDER,"PASSWORD":password}
