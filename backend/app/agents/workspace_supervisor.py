"""One checkpointed graph for evidence questions, task DAGs and combined goals."""
from __future__ import annotations

import re
from time import perf_counter

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from app.agents import workbench
from app.agents.document_comparison import Context
from app.agents.task_planning import document_scope, structured, table_request
from app.agents.workbench import State
from app.agents.workspace_evidence import evidence_run


class Assignment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    questions: list[StrictInt] = Field(max_length=16)


ROUTER = (
    "按原始分句的编号分配工作。questions 只列需要从原文回答事实的分句编号，"
    "包括多对象事实问答和条件查询。其余分句将全部交给任务工作流。"
    "文档对比、表格筛选汇总、指标差值、依赖前序结果的操作及其条件属于任务。"
    "若只做任务则返回空数组。混合请求同时保留两类分句。不输出新问题或答案。"
)
TASK = re.compile(
    r"对比|比较|差异|异同|区别|各篇|各份|百分点|差值|差多少|差几个|差了多少|提升了多少|"
    r"计算.{0,20}提升|分析.{0,10}提升|均值|平均|总和|求和|合计|统计(?!局)|最大值|最小值|"
    r"汇总|列数据|分组|加起来|合起来|总计|共计|表格|左表|右表|\b(?:compare|sum)\b", re.I)
ASK = re.compile(r"查找|查询|查一下|检索|搜索|回答|说明|告诉我|何时|多久|什么|哪|是否|多少|几天|谁|如何|[?？]")
FOLLOW = re.compile(r"上述|刚才|前者|后者|上次|其中|那.+呢|继续|它的")
SEPARATOR = re.compile(
    r"[，,；;。！？?!]+(?!\d)|(?:同时|然后|接着|以及|并且|并|再|和)(?=请?再?(?:查找|查询|检索|统计|计算|对比|比较|汇总|回答|说明))")
TITLES = {"qa": "证据问答", "task": "任务分析", "hybrid": "证据问答与任务分析", "blocked": "范围核验失败"}
RECALL = re.compile(r"(?:上一条|上次回答|刚才的回答|这个答案)?的?(?:依据|出处|原文)(?:是什么|在哪[里儿]?)?[？?。]?")


def _local_assign(parts, state):
    tasks = {i for i, text in enumerate(parts, 1) if TASK.search(text)}
    if not tasks:
        if state["memory"] and state["memory"][-1]["stats"] and table_request(state):
            return set(), set(range(1, len(parts)+1))
        return set(range(1, len(parts)+1)), set()
    questions = {i for i, text in enumerate(parts, 1) if i not in tasks and ASK.search(text)}
    return questions, tasks


def _dispatch(state: State, runtime: Runtime[Context]):
    start = perf_counter()
    ctx = runtime.context
    goal = state["goal"]
    parts = [p.strip() for p in SEPARATOR.split(goal) if p.strip()] or [goal]
    calls = tokens = 0
    origin = "本地规则"
    warnings = []
    try:
        allowed = document_scope(goal, ctx.sources)
        questions, required = _local_assign(parts, state)
        if RECALL.fullmatch(goal):
            questions = {1}
            origin = "回看上次依据"
        elif state["online"] and hasattr(ctx.model, "call_tools") and len(parts) <= 16:
            calls = 1
            try:
                choice, tokens = structured(ctx.model, "route_goal", Assignment, ROUTER,
                    {"clauses": dict(enumerate(parts, 1)), "document_count": len(allowed),
                     "previous_has_stats": bool(state["memory"] and state["memory"][-1]["stats"])})
                selected = set(choice.questions)
                if (len(selected) != len(choice.questions) or not selected <= set(range(1,len(parts)+1))
                        or required & selected or (required and not questions <= selected)):
                    raise ValueError("invalid assignment")
                questions = selected
                origin = "模型分流"
            except (ValueError, RuntimeError):
                warnings.append("模型分流未通过校验，已使用本地规则。")
        elif state["online"] and not hasattr(ctx.model, "call_tools"):
            warnings.append("模型不支持工具分流，已使用本地规则。")
        question = "，".join(p for i,p in enumerate(parts,1) if i in questions)
        task = "，".join(p for i,p in enumerate(parts,1) if i not in questions)
        kind = "hybrid" if question and task else "qa" if question else "task"
        if kind == "qa":
            question = goal
        elif kind == "task":
            task = goal
        nums = [n for n in document_scope(question, ctx.sources) if n in allowed] if question else []
        if question and not nums:
            raise ValueError("问答文档范围不明确")
        if task and not set(document_scope(task, ctx.sources)) <= set(allowed):
            # A global restriction in the question clause also applies to the task.
            task = "、".join(f"文档{n}" for n in allowed) + "，" + task
        memory = state["memory"] if len(allowed) == len(ctx.sources) else []
        if task and len(document_scope(task, ctx.sources)) < len(ctx.sources):
            memory = []
    except ValueError as exc:
        warnings.append(str(exc))
        kind, question, task, nums, memory = "blocked", "", "", [], []
    dispatch = dict(kind=kind, origin=origin, original=goal, question=question, numbers=nums,
                    task=task, rounds=calls, tokens=tokens, warnings=warnings)
    return {"dispatch": dispatch, "goal": task or goal, "memory": memory,
            "trace": workbench._event(state, "supervisor", origin + " · " + TITLES[kind], start, [])}


def _plan(state: State, runtime: Runtime[Context]):
    start = perf_counter()
    d = state["dispatch"]
    if d["task"]:
        update = workbench._plan(state, runtime)
        if d["question"]:
            update["trace"][-1]["detail"] = "先核对问答依据，再执行分析 · " + update["trace"][-1]["detail"]
        update["warnings"] = d["warnings"] + update["warnings"]
        update["rounds"] += d["rounds"]
        update["tokens"] += d["tokens"]
        return update
    return {"tasks": [], "rounds": d["rounds"], "tokens": d["tokens"], "warnings": d["warnings"],
            "trace": workbench._event(state, "plan",
                "在选定版本内检索并逐项核验原文" if d["question"] else "请核对文档选择或筛选条件", start, [])}


def _recall(state, ctx):
    previous = state["memory"][-1] if state["memory"] else {}
    evidence = []
    for item in previous.get("replay", []):
        n, cite = item["document"], item["citation"]
        if n+1 not in state["dispatch"]["numbers"] or "待核对" in item["label"]:
            continue
        source = ctx.sources[n]
        a, b = cite["char_start"], cite["char_end"]
        if (source["version_id"] == cite["version_id"] and source["document_id"] == cite["document_id"]
                and 0 <= a < b <= len(source["extracted_text"])
                and source["extracted_text"][a:b] == cite["quote"]):
            evidence.append(item)
    return {"supported": bool(evidence), "evidence": evidence, "candidates": [], "model_status": None,
            "rounds": 0, "tokens": 0, "reason": "" if evidence else "上次结果没有可回放的原文依据。",
            "trace": {"tool_calls": 1, "elapsed_ms": 0, "outcome": "answered" if evidence else "insufficient_evidence",
                      "steps": [{"node": "recall", "detail": f"回放 {len(evidence)} 条原文", "ms": 0}]}}


def _question(state: State, runtime: Runtime[Context]):
    start = perf_counter()
    ctx, d = runtime.context, state["dispatch"]
    q = d["question"]
    if state["memory"] and FOLLOW.search(q) and len(d["numbers"]) == len(ctx.sources):
        q += "（上次问题：" + state["memory"][-1]["goal"][:120] + "）"
    # Strip only routing prefixes after resolving the selected versions.
    q = re.sub(r"^(?:请)?(?:先|并|再)?(?:查询|查找|检索|回答|请问)\s*(?=.{2,})", "", q)
    if len(d["numbers"]) == 1:
        q = re.sub(r"^(?:仅|只)?(?:在|根据|从|看)?(?:第[一二三四五六1-6]份文档|文档[一二三四五六1-6])"
                   r"(?:中|的)?[，\s]*(?=.{2,})", "", q)
    qa = _recall(state, ctx) if RECALL.fullmatch(d["original"]) else evidence_run(ctx, q, d["numbers"])
    detail = "已核验原文" if qa["supported"] else qa["reason"] or "未获得足够依据"
    updates = {"qa_result": qa, "rounds": state["rounds"]+qa["rounds"],
               "tokens": state["tokens"]+qa["tokens"],
               "trace": workbench._event(state, "question", detail, start, state["tasks"])}
    # Share only verified, in-scope facts with later tool selection, reflection and replanning.
    rules = state.get("rules", {})
    if rules:
        excerpts = [{"document": e["document"]+1, "quote": e["citation"]["quote"][:240]}
                    for e in qa["evidence"] if e["document"]+1 in rules["documents"]]
        if excerpts:
            updates["rules"] = {**rules, "verified_qa": excerpts}
    return updates


def _finish(state: State, runtime: Runtime[Context]):
    start = perf_counter()
    d, qa = state["dispatch"], state.get("qa_result")
    task = state.get("task_report")
    result = dict(task) if task else {
        "documents": [{"title": s["display_name"], "version_id": s["version_id"]}
                      for s in runtime.context.sources],
        "calls": 0, "replans": 0, "stats": [], "changes": [], "rows": [], "tasks": [],
        "warnings": list(state["warnings"]), "evidence": [], "rounds": state["rounds"], "tokens": state["tokens"]}
    complete = (d["kind"] != "blocked" and (not d["question"] or bool(qa and qa["supported"]))
                and (not d["task"] or bool(task and task["complete"])))
    summary = []
    if qa:
        result["question_result"] = {"question": d["question"], "supported": qa["supported"],
            "reason": qa["reason"], "model_status": qa["model_status"], "trace": qa["trace"],
            "candidates": qa["candidates"]}
        result["calls"] += qa["trace"]["tool_calls"]
        if qa["model_status"]:
            result["warnings"] = [*result["warnings"], "模型问答未通过核验，请复核原文。"]
        if qa["supported"]:
            summary.append("\n".join(e["citation"]["quote"] for e in qa["evidence"]))
            result["evidence"] = [*qa["evidence"], *result["evidence"]]
        else:
            summary.append(qa["reason"] or "问答缺少依据")
    if task:
        summary.append(task["summary"])
    detail = "所有部分均已核验" if complete else "存在未完成项，已区分有效结果和缺失依据"
    trace = workbench._event(state, "combine", detail, start, state["tasks"])
    result.update(goal=d["original"], summary="\n".join(summary) or detail, complete=complete, trace=trace,
                  supervisor={"route": d["kind"], "origin": d["origin"], "task": d["task"],
                              "question": d["question"]})
    return {"trace": trace, "report": result}


def workflow(saver):
    graph = StateGraph(State, context_schema=Context)
    graph.add_node("supervisor", _dispatch)
    graph.add_node("plan", _plan)
    graph.add_node("question", _question)
    graph.add_node("combine", _finish)
    workbench.add_task_nodes(graph)
    graph.add_edge(START, "supervisor")
    graph.add_edge("supervisor", "plan")
    graph.add_conditional_edges("plan", lambda s: s["dispatch"]["kind"],
                                {"qa":"question", "hybrid":"question", "task":"decision", "blocked":"combine"})
    graph.add_conditional_edges("question", lambda s: "decision" if s["dispatch"]["task"] else "combine",
                                ["decision", "combine"])
    graph.add_edge("verify", "combine")
    graph.add_edge("combine", END)
    return graph.compile(checkpointer=saver)
