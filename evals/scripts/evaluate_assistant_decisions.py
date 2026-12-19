"""Run controlled DocPilot decisions on synthetic inputs only. Network use requires --live."""
import argparse
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_HUB_DISABLE_TELEMETRY"):
    os.environ[name] = "1"
for name in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2"):
    os.environ[name] = "false"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from fastapi.testclient import TestClient
from app.core.config import Settings
from app.core.middleware import wrap_http_app
from app.main import create_app
from app.agents import workbench
from app.infrastructure.llm.client import create_llm_provider, LLMProviderError

TABLE = """# 示例费用
所有金额单位为元。

| 类别 | 金额 | 完成率 |
|---|---|---|
| 设备 | 1000.50 | 10% |
| 设备 | 50.50 | 30% |
| 人工 | 800 | 20% |
"""
POWER = "# 备用电源说明\n\n备用电池在满电条件下可维持供电 37 分钟。主电源电压为 24 伏。"
PAPERS = {}
for key, method, result in [
        ("A", "词法匹配", "准确率为 86.4%"),
        ("B", "双塔编码器", "准确率为 91.2%"),
        ("C", "混合检索", "召回率为 94.0%")]:
    sample = "使用包含 1200 条样本的新闻数据集。" if key != "C" else "使用包含 800 条样本的法律咨询数据集。"
    PAPERS[key] = (f"# 检索方案 {key}\n\n## 研究方法\n\n采用{method}进行检索。\n\n{sample}"
                   f"\n\n## 实验结果\n\n{result}。")

DOCS = {"账单":TABLE, "电源":POWER, **PAPERS}
CASES = [
    ("group", ["账单"], "按类别分组，分别汇总「金额」。"),
    ("delta", ["A","B","C"], "比较三篇论文的研究方法和准确率，计算同一数据集上的百分点差值。"),
    ("subset", ["A","B","C"], "只比较 A 和 C 的准确率差值。若口径不同，请明确说明无法计算。"),
    ("recover", ["电源"], "请检索备用电池满电能维持多久的原文。"),
    ("unknown", ["电源"], "备用电池的保修期限是几年？原文未提及时请标明缺失。"),
    ("implicit", ["账单"], "这份账单里「金额」这一栏加起来是多少钱？"),
    ("multi", ["账单","电源"], "统计「金额」大于100元的合计，同时查找备用电池能供电多久的原文。"),
    ("range", ["账单"], "统计「金额」不高于100元的记录，求合计。"),
]
def grade(key, r):
    sums = sorted((s.get("group",""), s["total"]) for s in r["stats"] if s["column"]=="金额")
    proof = r["evidence"]
    quotes = " ".join(e["citation"]["quote"] for e in proof)
    if key=="subset":
        return (not r["complete"] and not r["changes"] and bool(r["warnings"])
                and {e["document"] for e in proof} == {0,2})
    if key=="unknown":
        return not r["complete"] and not proof and bool(r["warnings"])
    if not r["complete"]:
        return False
    if key=="delta":
        return ([(x["base"],x["target"],x["metric"],x["difference"]) for x in r["changes"]]
                == [(0,1,"准确率","4.8")] and all(x in quotes for x in ("词法匹配","双塔编码器","混合检索")))
    if key=="recover":
        return "37 分钟" in quotes and r["replans"]>0
    if key=="multi":
        return sums==[("","1800.5")] and any(
            e["document"]==1 and "37 分钟" in e["citation"]["quote"] for e in proof)
    expected = {"group":[("人工","800"),("设备","1051")], "implicit":[("","1851")], "range":[("","50.5")]}
    return sums == sorted(expected[key])


class Meter:
    def __init__(self, model):
        self.model = model
        self.events = []
        self.exhausted = False
        self.count = 0
        self.tokens = 0

    def call_tools(self, system, payload, history, specs):
        if self.count >= 48 or self.tokens >= 115000:
            self.exhausted = True
            raise RuntimeError("experiment budget")
        self.count += 1
        event = {"offered":[s["name"] for s in specs]}
        self.events.append(event)
        start = time.perf_counter()
        try:
            reply = self.model.call_tools(system, payload, history, specs)
            event["tokens"] = reply["tokens"]
            self.tokens += reply["tokens"]
            event["actions"] = []
            for c in reply["calls"]:
                try:
                    args = json.loads(c["arguments"])
                except ValueError:
                    args = {"malformed":True}
                event["actions"].append({"name":c["name"],"args":args})
            return reply
        except LLMProviderError as e:
            event["error"] = e.code
            raise
        finally:
            event["seconds"] = round(time.perf_counter()-start, 2)
            print("  ",self.count, event["offered"], event.get("tokens", event.get("error")), event["seconds"],flush=True)


def ingest(c, title, body):
    data = c.post("/api/v1/documents", data={"document_type":"research" if title in PAPERS else "other"},
                  files={"file":(title+".md", body.encode(), "text/markdown")}).raise_for_status().json()
    for _ in range(800):
        status = c.get("/api/v1/tasks/"+data["task_id"]).json()["status"]
        if status=="succeeded":
            return data["version_id"]
        if status=="failed":
            break
        time.sleep(0.05)
    raise RuntimeError("indexing failed")


def run(c, meter, ids, case, online):
    key, titles, q = case
    print(key, "live" if online else "local", flush=True)
    start = time.perf_counter()
    meter.events = []
    original = workbench._perform
    misses = []
    def once(name, *args):
        if key == "recover" and name in ("search", "lookup") and not misses:
            misses.append(True)
            return {"detail":"0 条引文 · 无匹配", "evidence":[]}
        return original(name, *args)
    with patch.object(workbench, "_perform", once):
        result = c.post("/api/v1/assistant/runs", json={
            "goal":q,"version_ids":[ids[t] for t in titles],"online":online,
        }).raise_for_status()
    events = [json.loads(s[6:]) for s in result.text.splitlines() if s.startswith("data: ")]
    r = events[-1].get("report")
    info = {"case":key, "live":online,"goal":q, "duration":round(time.perf_counter()-start,2),
            "budget_interrupted":meter.exhausted, "injected":bool(misses), "requests":meter.events, "passed":False}
    if r:
        info.update(passed=grade(key,r), complete=r["complete"], replans=r["replans"], warnings=r["warnings"],
                    trace=[(t["node"],t["detail"]) for t in r["trace"]], tasks=r["tasks"],
                    totals=[[s["column"],s.get("group"),s["total"]] for s in r["stats"]],
                    differences=r["changes"], docs=sorted({e["document"]+1 for e in r["evidence"]}),
                    quotes=list(dict.fromkeys(e["citation"]["quote"] for e in r["evidence"])))
        info["plan_ok"] = r["trace"][0]["detail"].startswith("模型计划")
        info["fallback"] = online and (not info["plan_ok"] or any(
            any(s in w for s in ("已按已校验计划", "模型评估未通过","修订计划不可用","已使用本地计划"))
            for w in r["warnings"]))
    if meter.exhausted:
        info["passed"] = None
        print("  Budget exhausted. Rerun separately with --only", key, flush=True)
    print("  result",info["passed"],info.get("complete"),info.get("fallback"),info["duration"],flush=True)
    return info


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live",action="store_true")
    parser.add_argument("--local-embedding",action="store_true")
    parser.add_argument("--only",nargs="+",choices=[t[0] for t in CASES])
    parser.add_argument("--out",type=Path,required=True)
    options=parser.parse_args()
    logging.disable(logging.WARNING)
    config=Settings()
    if options.live and (config.llm_provider!="openai_compatible" or not config.llm_base_url.startswith("https://")):
        raise ValueError("An HTTPS model provider must be configured for live tests.")
    if options.local_embedding and config.embedding_provider!="local":
        raise ValueError("Local embeddings must be configured.")
    with tempfile.TemporaryDirectory(prefix="dp-quality-") as folder, options.out.open("x",encoding="utf-8") as f:
        root=Path(folder)
        sandbox=config.model_copy(update=dict(database_url="sqlite:///"+(root/"test.db").as_posix(),
            upload_dir=root/"inputs", embedding_provider="local" if options.local_embedding else "disabled",
            auth_required=False, llm_provider="mock",rerank_model="", task_workers=1))
        app=create_app(sandbox)
        with TestClient(wrap_http_app(app)) as c:
            if options.local_embedding:
                print("loading embeddings",flush=True)
                print("vector dim",len(app.state.embedding_provider.embed(["测试样本"])[0]),flush=True)
            ids={title:ingest(c,title,body) for title,body in DOCS.items()}
            model=create_llm_provider(config if options.live else sandbox)
            meter=Meter(model)
            app.state.llm_provider=meter
            try:
                for live in ([False,True] if options.live else [False]):
                    for case in CASES:
                        if options.only and case[0] not in options.only:
                            continue
                        row=run(c,meter,ids,case,live)
                        row.update(model=config.llm_model if live else "local", embedding=sandbox.embedding_provider)
                        print(json.dumps(row,ensure_ascii=False),file=f,flush=True)
                        if meter.count>=48 or meter.tokens>=115000:
                            return
                        if live and meter.events and meter.events[0].get("error"):
                            return
            finally:
                print("model requests",meter.count, "reported tokens",meter.tokens,flush=True)
                if hasattr(model,"close"):
                    model.close()


if __name__=="__main__":
    main()
