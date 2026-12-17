import hashlib,base64,html,unittest
import ui_theme as ui
class Tests(unittest.TestCase):
 def test_rich_text_escaped(self):
  s=ui.rich("# Heading\n\n**مرحبا** `<script>`\n\n- first\n- second\n\n```js\n<img src=x onerror=alert(1)>\n```")
  self.assertIn('<h2 dir="auto">Heading</h2>',s)
  self.assertIn("<strong>مرحبا</strong>",s)
  self.assertIn("&lt;script&gt;",s);self.assertIn("&lt;img",s)
  self.assertNotIn("<img ",s);self.assertNotIn("<script>",s)
  self.assertIn("<ul>",s)
 def test_fixed_script_hash(self):
  page=ui.document("Test <script>","<p>Fixture</p>",ui.THREAD,script=True)
  h=base64.b64encode(hashlib.sha256(ui.SCRIPT.encode()).digest()).decode()
  self.assertIn("script-src 'sha256-"+h+"'",html.unescape(page))
  self.assertEqual(page.count("<script>"),1)
  self.assertIn("&lt;script&gt;",page)
 def test_no_script_default(self):
  page=ui.document("Overview","<p>Fixture</p>")
  self.assertNotIn("<script>",page)
  self.assertIn("default-src 'none'",html.unescape(page))
 def test_local_time_offsets_and_rollover(self):
  from datetime import timezone,timedelta
  winter=timezone(timedelta(hours=2));summer=timezone(timedelta(hours=3))
  self.assertEqual(ui.local_time("2026-12-13T12:39:00Z",winter),"2026-12-13 14:39 UTC+02:00")
  self.assertEqual(ui.local_time("2026-07-13T23:39:00+00:00",summer),"2026-07-14 02:39 UTC+03:00")
  self.assertEqual(ui.local_time("2026-12-13T14:39:00+02:00",winter),"2026-12-13 14:39 UTC+02:00")
  self.assertEqual(ui.local_time("2026-12-13T12:39:00"),"Unknown time")
  self.assertEqual(ui.local_time(None),"Unknown time")
if __name__=="__main__":unittest.main(verbosity=2)
