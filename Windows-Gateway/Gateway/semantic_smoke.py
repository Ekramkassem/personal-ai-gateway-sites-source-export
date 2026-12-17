"""Synthetic multilingual embedding proof; no user notes or paid APIs."""
import json, math, ctypes, os
from pathlib import Path

MODEL="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
def main():
    import ctypes.wintypes as wt
    class Mem(ctypes.Structure):
        _fields_=[("length",wt.DWORD),("load",wt.DWORD)]+[(k,ctypes.c_ulonglong) for k in ("total","avail","page_total","page_avail","virt_total","virt_avail","extended")]
    m=Mem();m.length=ctypes.sizeof(m)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)): raise OSError("Resource probe failed")
    if m.avail<1536*1024**2:
        return {"passed":False,"deferred":True,"reason":"RAM floor","available_mib":m.avail//1024**2}
    import numpy as np
    from fastembed import TextEmbedding
    cache=Path(os.environ["LOCALAPPDATA"])/"BRAIN-MCP/toolkit/semantic-model-cache"
    model=TextEmbedding(model_name=MODEL,cache_dir=str(cache),threads=1)
    samples=["The laptop battery needs charging.","A recipe for tomato soup.","بطارية الكمبيوتر المحمول تحتاج إلى الشحن.","The weather is sunny today."]
    vectors=np.asarray(list(model.embed(samples,batch_size=4)),dtype=np.float32)
    if vectors.shape!=(4,384) or not np.isfinite(vectors).all(): raise RuntimeError("Invalid embedding shape")
    norms=np.linalg.norm(vectors,axis=1)
    if np.any(norms<=0): raise RuntimeError("Zero embedding")
    similarity=(vectors@vectors[2])/(norms*norms[2])
    passed=bool(similarity[0]>max(similarity[1],similarity[3]))
    return {"passed":passed,"deferred":False,"dimensions":384,"arabic_english_relevance":round(float(similarity[0]),4),"unrelated_max":round(float(max(similarity[1],similarity[3])),4),"model":MODEL}
if __name__=="__main__":
    r=main();print(json.dumps(r));raise SystemExit(0 if r["passed"] or r.get("deferred") else 1)
