"""Owner identity and authenticated job policy. No interactive approval UI."""
import ctypes
import hashlib
import json
import os
import sys
import uuid
import time
from contextlib import contextmanager
from pathlib import Path

import win32api
import win32con
import win32crypt
import win32security as sec

from reliable_execution import canonical, exclusive
import remote_probe_agent_v8_gemini_candidate as probe

VERSION = 1
OWNER = "S-1-5-21-1401200783-3535583387-778750868-1000"
HOME = Path(os.environ["LOCALAPPDATA"]) / "PersonalAIGateway" / "OwnerPolicy"
DESCRIPTIONS = {
    "host_terminal_submit": "Automatically execute the authenticated, digest-bound job as the limited-user interactive owner. No local approval popup. No filesystem or network sandbox.",
    "desktop_job_submit": "Automatically execute the authenticated, digest-bound job as the limited-user interactive owner against the exact verified window and process identity. No local approval popup.",
    "host_terminal_kick": "Recovery only. Signal the validated limited-user worker. Never replay uncertain outcomes.",
    "desktop_job_kick": "Recovery only. Signal the validated limited-user worker. Never replay uncertain outcomes.",
}
MODE = dict(terminal_requires_local_consent=False,
            terminal_execution_mode="limited_interactive_owner_automatic",
            desktop_execution_mode="limited_interactive_owner_automatic",
            approval_policy_version=2,
            consent="authenticated_gateway_job_no_local_prompt",
            automatic_wakeup=True, tool_descriptions=DESCRIPTIONS)


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def require_owner():
    token = sec.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    sid = sec.ConvertSidToStringSid(sec.GetTokenInformation(token, sec.TokenUser)[0])
    session = ctypes.c_ulong()
    if (sid != OWNER or sec.GetTokenInformation(token, sec.TokenElevation)
            or ctypes.windll.shell32.IsUserAnAdmin()
            or not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
            or not session.value):
        raise PermissionError("Limited interactive Windows owner required")
    return sid


def identity():
    sid = require_owner()
    credentials = probe.load()
    return dict(version=VERSION, owner=sid, device=probe.DEVICE,
                client=digest([probe.BASE, credentials["site"], credentials["device"]]))


def private_dir():
    require_owner()
    for p in (*reversed(HOME.parents), HOME):
        if p.is_symlink() or (p.exists() and p.lstat().st_file_attributes & 1024):
            raise PermissionError("Policy reparse point")
    HOME.mkdir(exist_ok=True)
    sd = sec.ConvertStringSecurityDescriptorToSecurityDescriptor(
        "D:P(A;OICI;FA;;;" + OWNER + ")(A;OICI;FA;;;SY)", 1)
    sec.SetNamedSecurityInfo(str(HOME), sec.SE_FILE_OBJECT,
                             sec.DACL_SECURITY_INFORMATION | sec.PROTECTED_DACL_SECURITY_INFORMATION,
                             None, None, sd.GetSecurityDescriptorDacl(), None)
    return HOME / "grants.dpapi"


@contextmanager
def locked():
    from contextlib import ExitStack
    with ExitStack() as stack:
        for attempt in range(100):
            try:
                stack.enter_context(exclusive(HOME / "policy.lock", HOME))
                break
            except OSError:
                if attempt == 99:
                    raise
                time.sleep(.02)
        yield


def access(change=None):
    path = private_dir()
    with locked():
        if path.is_symlink() or (path.exists() and (path.stat().st_nlink != 1 or path.stat().st_size > 1048576)):
            raise PermissionError("Unsafe policy file")
        if path.exists():
            data = json.loads(win32crypt.CryptUnprotectData(path.read_bytes(), None, None, None, 1)[1])
            if data["version"] != VERSION:
                raise PermissionError("Incompatible policy")
        else:
            data = dict(version=VERSION, epoch=uuid.uuid4().hex, grants={})
        if change:
            change(data)
        if change or not path.exists():
            raw = win32crypt.CryptProtectData(canonical(data), "Gateway owner grants", None, None, None, 1)
            if len(raw) > 1048576:
                raise ValueError("Policy full")
            probe.atomic(path, raw)
        return data


def ticket():
    return digest([identity(), access()["epoch"]])


def revoke(key):
    def remove(data):
        del data["grants"][key]
        data["epoch"] = uuid.uuid4().hex
    access(remove)


def authorize(expected, resolve):
    """Authorize only a current authenticated Gateway job ticket and stable scope.

    No local popup, per-action consent, or persistent broad grant is created.
    Owner identity, authenticated client identity, ticket epoch, and exact
    scope revalidation remain mandatory.
    """
    if (not isinstance(expected, str) or len(expected) != 64
            or any(ch not in "0123456789abcdef" for ch in expected)
            or ticket() != expected):
        return False
    scope = resolve()
    if not isinstance(scope, dict):
        return False
    if ticket() != expected or resolve() != scope:
        return False
    return ticket() == expected

if __name__ == "__main__":
    if sys.argv[1:] == ["list"]:
        print(json.dumps(access()["grants"], indent=2))
    elif len(sys.argv) == 3 and sys.argv[1] == "revoke":
        revoke(sys.argv[2])
    else:
        raise SystemExit("owner_policy.py list | revoke GRANT_ID")
