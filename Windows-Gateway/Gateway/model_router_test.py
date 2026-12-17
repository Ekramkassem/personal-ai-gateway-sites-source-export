"""Pure routing tests; no model launch, no network or live work."""
import unittest
import model_router as m
class Tests(unittest.TestCase):
    def run_route(self,kind,complexity="simple",external=False,ram=3,disk=10,held=()):
        return m.route(kind,complexity,external,{"ram_available_gib":ram,"disk_free_gib":disk},held)
    def test_local_first(self):
        for k in m.LOCAL:
            r=self.run_route(k,"complex",True)
            self.assertEqual(r["route"],"local");self.assertFalse(r["automatic_dispatch"])
    def test_external_disabled(self):
        r=self.run_route("coding")
        self.assertEqual(r["route"],"current_chat")
    def test_luna(self):
        r=self.run_route("audit",external=True)
        self.assertEqual((r["model"],r["reasoning_effort"]),("gpt-6-luna","low"))
    def test_terra(self):
        r=self.run_route("coding",external=True)
        self.assertEqual((r["model"],r["reasoning_effort"]),("gpt-6.1-terra","low"))
    def test_astra(self):
        r=self.run_route("coding","complex",True)
        self.assertEqual((r["model"],r["reasoning_effort"]),("gpt-6.3-astra","medium"))
    def test_no_paid_fallback_or_dispatch(self):
        r=self.run_route("complex_review",external=True)
        self.assertFalse(r["paid_fallback"]);self.assertFalse(r["external_calls"]);self.assertFalse(r["automatic_dispatch"])
        self.assertTrue(r["requires_live_catalog_check"]);self.assertTrue(r["requires_explicit_dispatch"]);self.assertEqual(r["max_workers"],1)
    def test_busy(self):
        r=self.run_route("audit",external=True,held=[{"resource":"heavy-work","owner":"other"}])
        self.assertEqual(r["state"],"ready")
    def test_independent_local(self):
        r=self.run_route("memory",held=[{"resource":"heavy-work","owner":"other"}])
        self.assertEqual(r["state"],"ready")
    def test_ram_disk_floor(self):
        self.assertEqual(self.run_route("browser_fixture",ram=0.05,disk=10)["state"],"ready")
        self.assertEqual(self.run_route("browser_fixture",ram=3,disk=1.99)["reason"],"resource_floor")
    def test_invalid(self):
        for k,c,e,ram in (("shell","simple",False,3),("audit","invalid",False,3),("audit","simple",1,3),("audit","simple",False,float("nan"))):
            with self.assertRaises(ValueError):self.run_route(k,c,e,ram)
if __name__=="__main__":unittest.main(verbosity=2)
