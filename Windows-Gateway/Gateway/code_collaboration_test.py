import base64,hashlib,os,tempfile,unittest,uuid
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import code_collaboration as m
def sha(b):return hashlib.sha256(b).hexdigest()
class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/"store";self.c=m.Collaboration(self.root)
        self.i=uuid.uuid4().hex;self.c.allocate(self.i)
    def upload(self,b):
        h=sha(b)
        for at in range(0,len(b),m.CHUNK):self.c.put(h,at,b[at:at+m.CHUNK])
        self.c.seal(h,len(b));return h
    def test_large_full_roundtrip(self):
        raw=(b"print('large code')\n"*270000)+b"\x00\xff";h=self.upload(raw)
        out=bytearray();at=0
        while True:
            v=self.c.chunk(h,at);part=base64.b64decode(v["data"]);self.assertEqual(sha(part),v["chunk_sha256"]);out.extend(part);at=v["next_offset"]
            if v["eof"]:break
        self.assertEqual(bytes(out),raw);self.assertEqual(sha(out),h)
    def test_resume_and_duplicate(self):
        b=b"a"*m.CHUNK+b"xyz";h=sha(b);self.c.put(h,0,b[:m.CHUNK])
        self.assertEqual(self.c.offset(h)["offset"],m.CHUNK)
        self.assertTrue(self.c.put(h,0,b[:m.CHUNK])["duplicate"])
        self.c.put(h,m.CHUNK,b[m.CHUNK:]);self.c.seal(h,len(b))
        self.assertTrue(self.c.seal(h,len(b))["duplicate"])
    def test_conflicting_retry(self):
        h=sha(b"abc");self.c.put(h,0,b"a")
        with self.assertRaises(ValueError):self.c.put(h,0,b"b")
    def test_bad_offset(self):
        with self.assertRaises(ValueError):self.c.put(sha(b"a"),1,b"a")
    def test_digest_mismatch(self):
        h=sha(b"abc");self.c.put(h,0,b"bad")
        with self.assertRaises(ValueError):self.c.seal(h,3)
        self.assertFalse(self.c.offset(h)["sealed"])
    def test_empty(self):
        h=self.upload(b"");self.assertTrue(self.c.chunk(h)["eof"])
    def test_invalid_b64(self):
        with self.assertRaises(ValueError):self.c.put_b64(sha(b"a"),0,"!")
    def test_path_denial(self):
        for p in ("../x.py","a/../x.py","C:/x.py","a\\x.py",".git/config","a/NUL.py","a/secret.json","a/x.py:foo","x.py ","x.exe"):
            with self.subTest(p=p),self.assertRaises(ValueError):self.c.target(self.i,p)
    def test_commonjs_path_allowed(self):
        path = self.c.target(self.i, "source/test/fixture.test.cjs")
        self.assertEqual(path.suffix, ".cjs")

    def test_unknown_workspace(self):
        with self.assertRaises(FileNotFoundError):self.c.target(uuid.uuid4().hex,"x.py")
    def test_conflict_and_idempotence(self):
        a=self.upload(b"old");b=self.upload(b"new");z=self.upload(b"third")
        self.assertEqual(self.c.apply(self.i,"x.py",None,a)["state"],"applied")
        self.assertEqual(self.c.apply(self.i,"x.py",a,b)["state"],"applied")
        self.assertEqual(self.c.apply(self.i,"x.py",a,b)["state"],"already_present")
        self.assertEqual(self.c.apply(self.i,"x.py",a,z)["state"],"conflict")
        self.assertEqual(self.c.snapshot(self.i,"x.py")["sha256"],b)
    def test_disjoint_workspaces(self):
        j=uuid.uuid4().hex;self.c.allocate(j);a=self.upload(b"alpha");b=self.upload(b"beta")
        with ThreadPoolExecutor(2) as ex:
            f=ex.submit(self.c.apply,self.i,"x.py",None,a);g=ex.submit(self.c.apply,j,"x.py",None,b)
            self.assertEqual(f.result()["state"],"applied");self.assertEqual(g.result()["state"],"applied")
        self.assertEqual(self.c.snapshot(self.i,"x.py")["sha256"],a)
        self.assertEqual(self.c.snapshot(j,"x.py")["sha256"],b)
    def test_external_edit_detected(self):
        a=self.upload(b"old");b=self.upload(b"new")
        self.c.apply(self.i,"x.py",None,a);self.c.target(self.i,"x.py").write_bytes(b"outside")
        self.assertEqual(self.c.apply(self.i,"x.py",a,b)["state"],"conflict")
        self.assertEqual(self.c.target(self.i,"x.py").read_bytes(),b"outside")
    def test_tampered_blob(self):
        a=self.upload(b"old");self.c.blob(a).write_bytes(b"bad")
        with self.assertRaises(ValueError):self.c.apply(self.i,"x.py",None,a)
    def test_quota(self):
        with patch.object(m,"MAX_STORE",2):
            with self.assertRaises(ValueError):self.c.put(sha(b"abc"),0,b"abc")
    def test_hardlink(self):
        p=self.c.target(self.i,"x.py");p.write_bytes(b"test");q=p.with_name("link.py")
        try:os.link(p,q)
        except OSError:self.skipTest("hard links unavailable")
        self.assertEqual(self.c.snapshot(self.i,"x.py")["sha256"],sha(b"test"))

    def test_sha_file_accepts_windows_system_executable(self):
        if os.name != "nt":self.skipTest("Windows executable test")
        exe=Path(os.environ.get("SystemRoot",r"C:\Windows"))/"System32"/"cmd.exe"
        if not exe.is_file():self.skipTest("cmd.exe unavailable")
        self.assertGreater(exe.stat().st_nlink,1)
        self.assertEqual(m.sha_file(exe),sha(exe.read_bytes()))
    def test_failed_replace_keeps_base(self):
        a=self.upload(b"old");b=self.upload(b"new");self.c.apply(self.i,"x.py",None,a)
        with patch.object(m.os,"replace",side_effect=OSError("injected")):
            with self.assertRaises(OSError):self.c.apply(self.i,"x.py",a,b)
        self.assertEqual(self.c.target(self.i,"x.py").read_bytes(),b"old")
        self.assertEqual(list(self.c.target(self.i,"x.py").parent.glob(".gateway-*.tmp")),[])
if __name__=="__main__":unittest.main(verbosity=2)
