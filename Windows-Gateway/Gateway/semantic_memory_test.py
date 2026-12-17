"""Semantic search policy tests, independent of the model and real memory."""
import sqlite3,tempfile,unittest
from pathlib import Path
from contextlib import closing
import semantic_memory as m
class Tests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.db=Path(t.name)/"notes.sqlite3"
        with closing(sqlite3.connect(self.db)) as c:
            c.execute("CREATE TABLE notes(id TEXT,project TEXT,body TEXT,created TEXT)")
            c.executemany("INSERT INTO notes VALUES(?,?,?,?)",[("a","P","battery","1"),("b","P","soup","2"),("c","Q","secret unrelated project","3")]);c.commit()
    def test_scoped_rank(self):
        def encoder(texts):
            self.assertEqual(texts,["query","soup","battery"]);return [.1,.8]
        r=m.search("P","query",2,db=self.db,encoder=encoder)
        self.assertEqual([n["id"] for n in r["notes"]],["a","b"])
    def test_empty_no_model(self):
        def unexpected(_):raise AssertionError("model called")
        self.assertEqual(m.search("None","query",db=self.db,encoder=unexpected)["searched"],0)
    def test_validation(self):
        for args in [("../bad","q",1),("P","",1),("P","q",0),("P","q",True),("P","x"*1001,1)]:
            with self.assertRaises(ValueError):m.search(*args,db=self.db)
    def test_capacity(self):
        with closing(sqlite3.connect(self.db)) as c:
            c.executemany("INSERT INTO notes VALUES(?,?,?,?)",[(str(i),"P","x","4") for i in range(65)]);c.commit()
        with self.assertRaises(ValueError):m.search("P","q",db=self.db)
    def test_budget(self):
        with closing(sqlite3.connect(self.db)) as c:
            c.executemany("INSERT INTO notes VALUES(?,?,?,?)",[(str(i),"P","x"*4000,"4") for i in range(5)]);c.commit()
        with self.assertRaises(ValueError):m.search("P","q",db=self.db)
    def test_invalid_scores(self):
        for scores in [[.1],[.1,float("nan")],[0,2]]:
            with self.assertRaises(RuntimeError):m.search("P","q",db=self.db,encoder=lambda _:scores)
if __name__=="__main__":unittest.main(verbosity=2)
