import json,tempfile,time,unittest
from pathlib import Path
from unittest.mock import patch
import codex_usage as u
NOW=1797109000
I="12345678-1234-1234-1234-123456789abc"
J="22345678-1234-1234-1234-123456789abc"
def meta(i=I,**kw):return {"type":"session_meta","payload":{"id":i,"model_provider":"openai",**kw}}
def context(m):return {"type":"turn_context","payload":{"model":m}}
def event(t,usage=None,limits=None):
    return {"timestamp":u.iso(t),"type":"event_msg","payload":{"type":"token_count","info":{"total_token_usage":usage},"rate_limits":limits}}
def limit(used,reset=NOW+3600,id="codex"):
    return {"limit_id":id,"primary":{"window_minutes":300,"used_percent":used,"resets_at":reset},"secondary":{"window_minutes":10080,"used_percent":23,"resets_at":NOW+86400}}
class Tests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup)
        self.home=Path(td.name)/".codex";self.active=self.home/"sessions/2026/12/12";self.archive=self.home/"archived_sessions"
        self.active.mkdir(parents=True);self.archive.mkdir()
    def log(self,name,lines,archive=False):
        p=(self.archive if archive else self.active)/("rollout-"+name+".jsonl")
        p.write_text("".join(json.dumps(x)+"\n" for x in lines),encoding="utf-8");return p
    def scan(self):return u.collect(self.home,NOW)
    def test_cumulative_not_sum_events(self):
        self.log("a",[meta(),context("gpt-6-luna"),event(NOW-10,{"input_tokens":100,"output_tokens":5}),event(NOW-5,{"input_tokens":150,"output_tokens":10,"cached_input_tokens":90})])
        s=self.scan();self.assertEqual(s["totals"]["input_tokens"],{"sum":150,"sessions":1});self.assertEqual(s["by_session_model_group"]["gpt-6-luna"]["fields"]["cached_input_tokens"]["sum"],90)
        self.assertIsNone(s["totals"]["total_tokens"]["sum"])
    def test_duplicate_archive(self):
        self.log("a",[meta(),event(NOW-10,{"total_tokens":10})],True)
        self.log("b",[meta(),event(NOW-5,{"total_tokens":20})])
        s=self.scan();self.assertEqual(s["totals"]["total_tokens"]["sum"],20);self.assertEqual(s["coverage"]["duplicate_session_files"],1)
    def test_mixed_not_attributed(self):
        self.log("a",[meta(),context("gpt-6-luna"),context("gpt-6.3-astra"),event(NOW,{"total_tokens":100})])
        self.assertEqual(set(self.scan()["by_session_model_group"]),{"mixed_or_unknown"})
    def test_latest_rate_and_expiry(self):
        self.log("a",[meta(),event(NOW-30,None,limit(20)),event(NOW-5,None,limit(3)),event(NOW,None,limit(99,id="other"))])
        s=self.scan();self.assertEqual(s["rate_limits"][0]["remaining_percent"],97);self.assertTrue(s["rate_limits"][0]["fresh"]);self.assertFalse(s["live_account_query"])
        self.log("b",[meta(J),event(NOW,None,limit(4,reset=NOW-1))])
        self.assertFalse(self.scan()["rate_limits"][0]["fresh"])
    def test_stale_is_not_live(self):
        self.log("a",[meta(),event(NOW-3600,None,limit(4))])
        self.assertFalse(self.scan()["rate_limits"][0]["fresh"])
    def test_fork_and_regression_excluded(self):
        self.log("a",[meta(forked_from_id=J),event(NOW,{"total_tokens":100})])
        self.log("b",[meta(J),event(NOW-5,{"total_tokens":100}),event(NOW,{"total_tokens":20})])
        s=self.scan();self.assertEqual(s["coverage"]["excluded_usage_sessions"],2);self.assertIsNone(s["totals"]["total_tokens"]["sum"])
    def test_invalid_values_and_provider(self):
        self.log("a",[meta(),event(NOW,{"input_tokens":1,"cached_input_tokens":2},limit(101))])
        self.log("b",[meta(J,model_provider="other"),event(NOW,{"total_tokens":50},limit(1))])
        s=self.scan();self.assertIsNone(s["totals"]["input_tokens"]["sum"]);self.assertEqual(s["rate_limits"][0]["window_minutes"],10080)
    def test_no_private_payload(self):
        self.log("a",[meta(private="NEVER_PRINT"),context("PRIVATE_MODEL"),{"type":"response_item","payload":{"text":"NEVER_PRINT"}},event(NOW,{"total_tokens":10,"private":"NEVER_PRINT"},limit(3))])
        s=self.scan();t=json.dumps(s)+u.render(s)
        for x in (I,"NEVER_PRINT","PRIVATE_MODEL"):self.assertNotIn(x,t)
    def test_partial_line_and_cap(self):
        p=self.log("a",[meta(),event(NOW,{"total_tokens":20})]);p.write_bytes(p.read_bytes()+b'{"unfinished"')
        s=self.scan();self.assertTrue(s["coverage"]["partial"]);self.assertEqual(s["totals"]["total_tokens"]["sum"],20)
        with patch.object(u,"FILE_CAP",1):s=self.scan()
        self.assertEqual(s["coverage"]["skipped_files"],1);self.assertIsNone(s["totals"]["total_tokens"]["sum"])
    def test_missing_and_publish(self):
        s=self.scan();self.assertEqual(s["rate_limits"],[]);self.assertIsNone(s["cost"])
        root=self.home.parent; (root/"Logs").mkdir();u.publish(s,root)
        self.assertEqual(json.loads((root/"Logs/CodexUsage/snapshot.json").read_text()),s)
        self.assertIn("Cost unknown",(root/"Logs/CodexUsage/index.html").read_text())
    def test_official_snapshot_revalidated_and_stale(self):
        folder=self.home.parent/"Logs/CodexUsage";folder.mkdir(parents=True)
        a={"status":"ok","source":"installed_codex_app_server_current_login","model_requests":0,"owned_process_exited":True,"observed_utc":u.iso(NOW-3600),"rate_limits":[{"window_minutes":300,"used_percent":8,"remaining_percent":99,"resets_utc":u.iso(NOW+60),"fresh":True,"private":"NEVER_PRINT"}],"account_tokens":{"summary":{"lifetimeTokens":123,"private":"NEVER_PRINT"},"daily":[{"date":"2026-12-12","tokens":12}],"daily_truncated":False}}
        (folder/"account.json").write_text(json.dumps(a))
        s=u.attach_account(self.scan(),self.home.parent,NOW)
        self.assertEqual(s["official_account"]["rate_limits"][0]["remaining_percent"],92)
        self.assertFalse(s["official_account"]["rate_limits"][0]["fresh"])
        self.assertNotIn("NEVER_PRINT",json.dumps(s)+u.render(s))
        self.assertIn("Lifetime account tokens</small><b>123</b>",u.render(s))
    def test_recent_receipt_reset_expired_not_fresh(self):
        folder=self.home.parent/"Logs/CodexUsage";folder.mkdir(parents=True)
        a={"status":"ok","source":"installed_codex_app_server_current_login","model_requests":0,"owned_process_exited":True,"observed_utc":u.iso(NOW-10),"rate_limits":[{"window_minutes":300,"used_percent":8,"resets_utc":u.iso(NOW-1)},{"window_minutes":10080,"used_percent":20,"resets_utc":u.iso(NOW+1000)}]}
        (folder/"account.json").write_text(json.dumps(a))
        self.assertFalse(u.attach_account({},self.home.parent,NOW)["official_account"]["fresh"])
        a["rate_limits"][0]["resets_utc"]=u.iso(NOW+60);(folder/"account.json").write_text(json.dumps(a))
        self.assertTrue(u.attach_account({},self.home.parent,NOW)["official_account"]["fresh"])
    def test_live_response_normalization(self):
        import codex_account_usage as a
        r=a.rate_result({"rateLimitsByLimitId":{"codex":{"primary":{"usedPercent":8,"windowDurationMins":300,"resetsAt":NOW+300}}}},NOW)
        self.assertEqual(r[0]["remaining_percent"],92)
        self.assertEqual(a.rate_result({"rateLimits":{"limitId":"other"}},NOW),[])
        t=a.token_result({"summary":{"lifetimeTokens":123,"private":"NEVER_PRINT"},"dailyUsageBuckets":[{"startDate":"2026-12-12","tokens":10},{"startDate":"2026-12-13","tokens":True}],"threadUsage":[{"private":"NEVER_PRINT"}]})
        self.assertEqual(t["daily"],[{"date":"2026-12-12","tokens":10}])
        self.assertNotIn("NEVER_PRINT",json.dumps(t))
if __name__=="__main__":unittest.main(verbosity=2)
