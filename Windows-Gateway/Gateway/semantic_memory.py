"""Project-scoped semantic search over existing SQLite notes. CPU, cached model only."""
import json,sys,os,sqlite3,re,ctypes,tempfile
from pathlib import Path
from contextlib import closing
from semantic_smoke import MODEL

ROOT=Path(__file__).resolve().parent.parent
DB=ROOT/"Memory"/"tasks.sqlite3"
MAX_NOTES=64
def validate(project,query,limit):
    if not isinstance(project,str) or not re.fullmatch(r"[\w .-]{1,80}",project):raise ValueError("Invalid project")
    if not isinstance(query,str) or not query.strip() or len(query)>1000:raise ValueError("Invalid query")
    if type(limit) is not int or not 1<=limit<=10:raise ValueError("Invalid limit")
def rows(project,db):
    if not db.is_file():return []
    with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as c:
        c.row_factory=sqlite3.Row
        found=c.execute("SELECT id,project,body,created FROM notes WHERE project=? ORDER BY created DESC,id LIMIT ?",(project,MAX_NOTES+1)).fetchall()
        if len(found)>MAX_NOTES:raise ValueError("Project exceeds bounded search capacity; indexing required")
        return [dict(x) for x in found]
def embed(texts):
    from ctypes import wintypes
    class Mem(ctypes.Structure):
        _fields_=[("length",wintypes.DWORD),("load",wintypes.DWORD)]+[(k,ctypes.c_ulonglong) for k in ("total","avail","page_total","page_avail","virt_total","virt_avail","extended")]
    m=Mem();m.length=ctypes.sizeof(m)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):raise RuntimeError("Resource probe failed")
    if m.avail<1536*1024**2:raise RuntimeError("RAM floor")
    os.environ["HF_HUB_OFFLINE"]="1"
    os.environ["TRANSFORMERS_OFFLINE"]="1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"]="1"
    import numpy as np
    from fastembed import TextEmbedding
    cache=Path(os.environ["LOCALAPPDATA"])/"BRAIN-MCP/toolkit/semantic-model-cache"
    model=TextEmbedding(model_name=MODEL,cache_dir=str(cache),threads=1,cuda=False,local_files_only=True)
    # Long notes are split at character boundaries, preserving a small overlap.
    # Each piece may still be truncated at the model's 128-token limit.
    chunks=[];owners=[]
    for i,t in enumerate(texts):
        for start in range(0,len(t),240):
            chunks.append(t[start:start+280]);owners.append(i)
    vectors=np.asarray(list(model.embed(chunks,batch_size=4)),dtype=np.float32)
    if vectors.shape!=(len(chunks),384) or not np.isfinite(vectors).all():raise RuntimeError("Invalid vectors")
    norms=np.linalg.norm(vectors,axis=1)
    if np.any(norms<=0):raise RuntimeError("Zero vector")
    vectors/=norms[:,None]
    # Max cosine across query and note chunks; no calibrated probability.
    q=vectors[np.array(owners)==0]
    scores=(vectors@q.T).max(axis=1)
    return [float(scores[np.array(owners)==i].max()) for i in range(1,len(texts))]
def search(project,query,limit=5,*,db=DB,encoder=embed):
    validate(project,query,limit)
    notes=rows(project,db)
    if not notes:return {"notes":[],"project":project,"searched":0,"model":MODEL}
    if sum(len(r["body"]) for r in notes)>16000:raise ValueError("Project exceeds bounded text budget; indexing required")
    scores=encoder([query]+[r["body"] for r in notes])
    import math
    if len(scores)!=len(notes) or any(not math.isfinite(x) or not -1.00001<=x<=1.00001 for x in scores):raise RuntimeError("Invalid scores")
    ranked=sorted(zip(scores,notes),key=lambda x:(-x[0],x[1]["id"]))
    return {"project":project,"searched":len(notes),"model":MODEL,"notes":[{**r,"score":round(s,6)} for s,r in ranked[:limit]],"method":"local cosine; bounded per-project; no persistent vector index"}
def selftest():
    with tempfile.TemporaryDirectory() as td:
        db=Path(td)/"notes.sqlite3"
        with closing(sqlite3.connect(db)) as c:
            c.execute("CREATE TABLE notes(id TEXT,project TEXT,body TEXT,created TEXT)")
            c.executemany("INSERT INTO notes VALUES(?,?,?,?)",[
                ("relevant","fixture","The laptop battery needs charging.","1"),
                ("unrelated","fixture","A recipe for tomato soup.","2"),
                ("other","other-project","بطارية الكمبيوتر المحمول تحتاج إلى الشحن.","3")])
            c.commit()
        r=search("fixture","بطارية الكمبيوتر المحمول تحتاج إلى الشحن.",2,db=db)
        assert r["searched"]==2 and [n["id"] for n in r["notes"]]==["relevant","unrelated"],r
        return {"passed":True,"searched":2,"top_score":r["notes"][0]["score"],"other_project_excluded":True,"model":MODEL}
if __name__=="__main__":
    try:
        if sys.argv[1:]==["--self-test"]:result=selftest()
        elif not sys.argv[1:]:
            raw=sys.stdin.read(8193)
            if len(raw)>8192:raise ValueError("Input too large")
            args=json.loads(raw)
            if set(args)!={"project","query","limit"}:raise ValueError("Invalid fields")
            result=search(**args)
        else:raise ValueError("Unsupported argument")
        print(json.dumps(result,ensure_ascii=True))
    except Exception as e:
        print(json.dumps({"error":type(e).__name__}))
        raise SystemExit(1)
