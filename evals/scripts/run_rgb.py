"""DocPilot RGB Chinese paired probe. No test labels go to DocPilot."""
import argparse, collections, contextvars, hashlib, json, logging, random
import sys, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE = Path(__file__).resolve().parents[1] / "raw" / "rgb"
sys.path.insert(0, str(Path(__file__).resolve().parent))
from evaluate_assistant_decisions import Settings, TestClient, create_app, ingest, wrap_http_app
from app.infrastructure.llm.client import OpenAICompatibleLLMProvider, LLMProviderError

SEED = 20261219
events = contextvars.ContextVar("requests")

class Meter(OpenAICompatibleLLMProvider):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.calls = self.tokens = 0
        self.lock = threading.Lock()
    def _post(self, path, request_body):
        rec = {}
        events.get().append(rec)
        with self.lock:
            if self.calls >= 330 or self.tokens >= 360000:
                rec["error"] = "budget"
                raise LLMProviderError("budget")
            self.calls += 1
        try:
            reply = super()._post(path, request_body)
            rec["tokens"] = (reply.get("usage") or {}).get("total_tokens")
            with self.lock:
                self.tokens += rec["tokens"] or 0
            return reply
        except LLMProviderError as ex:
            rec["error"] = ex.code
            raise

def read(name):
    f = BASE/("zh_"+name+".json")
    digest = hashlib.sha256(f.read_bytes()).hexdigest()
    print(name, digest, flush=True)
    rows = [json.loads(line) for line in f.read_text(encoding="utf-8").split("\n") if line.strip()]
    random.Random(SEED).shuffle(rows)
    return rows

def samples(n):
    plain, multi = read("refine"), [r for r in read("int") if len(r["positive"])==2]
    for i, (x,y) in enumerate(zip(plain[:n],multi[:n])):
        for j, (group, row, k) in enumerate([("clean",x,5),("noise60",x,2),("reject",x,0),("integrate",y,2)]):
            rng = random.Random(SEED+10*i+j)
            if group == "integrate":
                pos = [rng.choice(g) for g in row["positive"]]
            else:
                pos = row["positive"][:k]
            docs = [(True,d) for d in pos] + [(False,d) for d in row["negative"][:5-k]]
            rng.shuffle(docs)
            assert len(docs)==5, (i,group,row["id"])
            yield dict(key=f"{i:02d}-{group}", group=group, rgb_id=row["id"], question=row["query"],
                       gold=row["answer"], positive=[b for b,d in docs], docs=[d for b,d in docs])

def hits(text, gold):
    text = text.lower().replace(" ","")
    return [any(s.lower() in text for s in (g if isinstance(g,list) else [g])) for g in gold]

def ask(client, row, ids, texts, model):
    requests = []
    events.set(requests)
    t = time.perf_counter()
    session = client.post("/api/v1/chat/sessions",json={"version_ids":ids}).raise_for_status().json()
    ans = client.post("/api/v1/chat/"+session["session_id"]+"/ask",
                      json={"question":row["question"],"version_ids":ids}).raise_for_status().json()
    refs = []
    for r in ans["citations"]:
        v = r["version_id"]
        a,b = r["char_start"],r["char_end"]
        refs.append(dict(doc=ids.index(v) if v in ids else -1,quote=r["quote"],start=a,end=b,
                         exact=v in ids and 0<=a<b<=len(texts[v]) and texts[v][a:b]==r["quote"]))
    answered = ans["status"]=="answered" and bool(ans.get("answer"))
    refusal = ans["status"]=="insufficient_evidence" and not ans.get("answer")
    match = hits("\n".join(r["quote"] for r in refs) if answered else "",row["gold"])
    ok = refusal if row["group"]=="reject" else answered and all(match)
    return {**{k:v for k,v in row.items() if k!="docs"}, "model":model, "requests":requests,
            "seconds":round(time.perf_counter()-t,3), "answered":answered, "refusal":refusal,
            "pass":ok, "matches":match, "citations":refs, "trace":ans["agent_trace"]["steps"],
            "input_matches":hits("\n".join(texts[v] for v in ids),row["gold"]),
            **{k:ans.get(k) for k in ("status","answer","answer_source","reason","model_status")}}

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--live",action="store_true")
    p.add_argument("--n",type=int,default=30,choices=range(1,31))
    p.add_argument("--out", default="results")
    p.add_argument("--workers",type=int,default=3,choices=range(1,5))
    a = p.parse_args()
    if not a.out or Path(a.out).name != a.out or ":" in a.out:
        p.error("--out must be a simple file stem")
    if not all((BASE / f"zh_{name}.json").is_file() for name in ("int", "refine")):
        p.error(f"Place zh_refine.json and zh_int.json under {BASE}")
    logging.disable(logging.WARNING)
    config = Settings()
    if a.live and (config.llm_provider!="openai_compatible" or not config.llm_base_url.startswith("https://")):
        raise ValueError("Requires configured HTTPS provider")
    dest = BASE/(a.out+".jsonl")
    done = set()
    if dest.exists():
        with dest.open(encoding="utf-8") as old:
            for line in old:
                r = json.loads(line)
                assert r["model"] == (config.llm_model if a.live else "local")
                done.add(r["key"])
    todo = [r for r in samples(a.n) if r["key"] not in done]
    if not todo: return dest
    with tempfile.TemporaryDirectory(prefix="dp-rgb-") as folder, dest.open("a",encoding="utf-8") as out:
        root = Path(folder)
        cfg = config.model_copy(update=dict(database_url="sqlite:///"+(root/"test.db").as_posix(),
              upload_dir=root/"files",llm_provider="mock",auth_required=False,task_workers=1,
              embedding_provider="local",rerank_model=""))
        app = create_app(cfg)
        with TestClient(wrap_http_app(app)) as client:
            print(cfg.embedding_model,cfg.embedding_device,len(app.state.embedding_provider.embed(["测试"])[0]),flush=True)
            model = config.llm_model if a.live else "local"
            meter = Meter(config) if a.live else None
            if meter: app.state.llm_provider = meter
            cache,texts = {},{}
            def prepare(row):
                ids = []
                occurrence = collections.Counter()
                for d in row["docs"]:
                    occurrence[d] += 1
                    tag = (d, occurrence[d])
                    if tag not in cache:
                        # Preserve duplicate RGB passages while bypassing upload byte deduplication.
                        v = ingest(client,"P"+str(len(cache)),d+"\n"*(occurrence[d]-1))
                        cache[tag] = v
                        texts[v] = app.state.database.one("SELECT extracted_text FROM document_versions WHERE version_id=?",(v,))["extracted_text"]
                    ids.append(cache[tag])
                assert len(set(ids))==5
                return ids
            def record(future):
                r = future.result()
                errors = [e["error"] for e in r["requests"] if "error" in e]
                if errors:
                    print("API errors",errors,flush=True)
                    return False
                print(json.dumps(r,ensure_ascii=False),file=out,flush=True)
                print(r["key"],r["rgb_id"],r["status"],r["pass"],r["seconds"],meter.calls if meter else 0,flush=True)
                return True
            try:
                with ThreadPoolExecutor(max_workers=a.workers) as pool:
                    pending = collections.deque()
                    for i,row in enumerate(todo):
                        pending.append(pool.submit(ask,client,row,prepare(row),texts,model))
                        if len(pending)>=a.workers or i==0:
                            if not record(pending.popleft()):
                                for f in pending: record(f)
                                raise SystemExit(2)
                    if not all([record(f) for f in pending]): raise SystemExit(2)
            finally:
                if meter:
                    print("requests",meter.calls,"tokens",meter.tokens,flush=True)
                    meter.close()

    return dest

if __name__ == "__main__":
    result_file = main()
    groups = collections.defaultdict(list)
    for line in result_file.read_text(encoding="utf-8").splitlines():
        result = json.loads(line)
        groups[result["group"]].append(result["pass"])
    for group, scores in groups.items():
        print(f"{group}: {sum(scores)}/{len(scores)}")
