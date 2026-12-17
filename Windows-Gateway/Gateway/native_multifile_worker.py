"""Fixed one-shot multifile worker; explicit admissions only."""
from pathlib import Path
from reservation_bridge import require_user
from native_code_dispatch import Dispatch
from native_multifile import Jobs,ROOT
BASE=ROOT/'Logs/NativeMultifileDispatch'
def dispatch():return Dispatch(base=BASE,job_store=Jobs())
if __name__=='__main__':
    import sys
    require_user()
    if len(sys.argv)!=1:raise SystemExit(2)
    dispatch().once()
