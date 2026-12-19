import { useEffect, useRef, useState } from "react";
import type { AssistantReport, AssistantStep, AssistantTask, Citation, Document } from "../../../types";
import { API_BASE } from "../../../shared/services/api";
import { QuestionSteps } from "../../../shared/components/QuestionSteps";
import { citationLocation, escapeHtml, reportEvidence, saveFile } from "../evidenceExport";
import { DocumentReaderDialog } from "./DocumentReaderDialog";

const base = API_BASE + "/assistant/runs";
const labels: Record<string, string> = { supervisor: "意图识别", question: "证据问答", combine: "汇总核验", plan: "任务计划", decision: "选择工具", execute: "执行结果", replan: "调整计划", reflect: "结果评估", verify: "核验结果" };
const routes = {qa:"证据问答", task:"任务分析", hybrid:"问答与分析", blocked:"需要确认"};
type Run = { run_id: string; status: string; goal: string; online: boolean; trace?: AssistantStep[]; report: AssistantReport | null };
type Event = { type: string; run_id?: string; trace?: AssistantStep[]; report?: AssistantReport };
const rowTitle = (s: AssistantReport["stats"][number]) =>
  "文档 " + (s.document + 1) + " · 表 " + s.table + " · " + s.column +
    (s.where.length ? "（" + s.where.join(" = ") + "）" : "") +
    (s.group_by ? " · " + s.group_by + " = " + (s.group || "空白") : "") +
    (s.operator ? " · " + s.operator + " " + s.threshold + s.threshold_unit : "");
const delta = (v: AssistantReport["changes"][number]) =>
  "文档 " + (v.target+1) + " 相对文档 " + (v.base+1) + " 的" + v.metric + "差值为 " + v.difference + " 个百分点";

const statusText = {pending:"等待", running:"执行中", retry:"待调整", done:"已通过", blocked:"未完成"};
const toolNames: Record<string, string> = {search:"检索", compare:"对比", statistics:"统计", delta:"差值"};

export function TaskPlan({ tasks }: {tasks?: AssistantTask[]}) {
  if (!tasks?.length) return null;
  return <div className="paper-table-scroll" tabIndex={0}>
    <table className="assistant-stats">
      <caption>任务计划 · 已通过 {tasks.filter(t=>t.status==="done").length} / {tasks.length}</caption>
      <thead><tr>{["子任务","文档编号","依赖","执行次数","状态与核验结果"].map(h=><th scope="col" key={h}>{h}</th>)}</tr></thead>
      <tbody>{tasks.map(t=><tr key={t.id}>
        <th scope="row">{t.id} · {toolNames[t.tool]}<br/>{t.objective}</th>
        <td>{t.documents.join("、")}</td><td>{t.depends_on.join("、") || "无"}</td><td>{t.attempts}</td>
        <td><strong className={t.status==="blocked" ? "analysis-warning" : undefined}>{statusText[t.status]}</strong>
          {t.reason && <><br/><small>{t.reason}</small></>}</td>
      </tr>)}</tbody>
    </table>
  </div>;
}

function markdown(data: AssistantReport) {
  const parts = ["# 文档任务报告", escapeHtml(data.goal), escapeHtml(data.summary)];
  if (data.supervisor) parts.push(routes[data.supervisor.route] + (data.complete ? " · 已完成" : " · 存在未完成项"));
  data.documents.forEach((d,i) => parts.push("文档 " + (i+1) + " · " + escapeHtml(d.title) + " · " + d.version_id));
  data.tasks?.forEach(t => parts.push(escapeHtml(t.id+" · "+t.objective+"（"+statusText[t.status]+"）"+t.reason)));
  data.warnings.forEach(w => parts.push("> " + escapeHtml(w)));
  data.rows.forEach(r => parts.push("**" + r.label + "** " + r.summary + "（" +
    (data.documents.length - r.missing.length) + "/" + data.documents.length + " 份有依据）"));
  data.changes.forEach(v => parts.push(delta(v), escapeHtml(v.sample)));
  data.stats.forEach(s => parts.push("## " + escapeHtml(rowTitle(s)), [
    "有效值 " + s.count, "空值 " + s.empty, "均值 " + s.mean + s.unit, "最小值 " + s.min + s.unit,
    "最大值 " + s.max + s.unit, s.total == null ? "" : "合计 " + s.total + s.unit].filter(Boolean).join("，")));
  data.evidence.forEach(e => parts.push("## 文档 " + (e.document + 1) + " · " + e.label, reportEvidence(e.citation)));
  saveFile(new Blob([parts.join("\n\n")], { type: "text/markdown;charset=utf-8" }), "DocPilot.md");
}

async function checked(response: Response) {
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(body?.error?.message ?? "请求失败，请重新选择文档。");
  }
  return response;
}

async function readEvents(response: Response, onEvent: (event: Event) => void) {
  const reader = response.body?.getReader();
  if (!reader) throw new Error("浏览器无法读取进度");
  const decoder = new TextDecoder();
  let buffer = "", terminal = false;
  try {
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      const lines = buffer.split("\n");
      buffer = lines.pop() ?? "";
      for (const line of lines) {
        if (!line.startsWith("data: ")) continue;
        const event = JSON.parse(line.slice(6)) as Event;
        onEvent(event);
        if (["completed", "paused", "failed"].includes(event.type)) terminal = true;
      }
      if (done) break;
    }
    if (!terminal) throw new Error("连接中断，请刷新任务状态。");
  } finally { reader.releaseLock(); }
}

export function AssistantResult({ data, open }: { data: AssistantReport; open: (c: Citation) => void }) {
  return <div className="assistant-result">
    <h3>{data.supervisor ? routes[data.supervisor.route] : "分析结果"}
      {data.supervisor && <small className={data.complete ? "" : "analysis-warning"}> · {data.complete ? "已完成" : "存在未完成项"}</small>}
    </h3>
    <p className="assistant-summary">{data.summary}</p>
    {data.question_result && <>
      <QuestionSteps trace={data.question_result.trace} />
      {data.question_result.candidates.length > 0 && <details className="assistant-evidence">
        <summary>待核对片段 · {data.question_result.candidates.length} 条，未作为答案依据</summary>
        {data.question_result.candidates.map(({citation,document}) => <div key={citation.citation_id}>
          <p>{citation.quote}</p>
          <button type="button" className="secondary-action" onClick={() => open(citation)}>查看文档 {document+1} 原文</button>
        </div>)}
      </details>}
    </>}
    <ol>{data.documents.map(d => <li key={d.version_id}>{d.title}</li>)}</ol>
    {data.warnings.map(w => <p key={w} className="analysis-warning">{w}</p>)}
    {data.changes.map((v,i) => <div className="assistant-change" key={i}>
      <strong>{delta(v)}</strong><p>{v.sample}</p></div>)}
    {data.stats.length > 0 && <div className="paper-table-scroll" tabIndex={0}>
      <table className="assistant-stats"><thead><tr>{["来源与列名","有效 / 空值","合计","均值","最小","最大"].map(h =>
        <th scope="col" key={h}>{h}</th>)}</tr></thead><tbody>
        {data.stats.map((s,i) => <tr key={i}>
          <th scope="row"><button className="assistant-link" type="button" onClick={() => {
            const item = data.evidence.find(e => e.citation.citation_id === s.source);
            if (item) open(item.citation);
          }}>{rowTitle(s)}</button></th>
          <td>{s.count} / {s.empty}</td><td>{s.total == null ? "—" : s.total + s.unit}</td>
          <td>{s.mean}{s.unit}</td><td>{s.min}{s.unit}</td><td>{s.max}{s.unit}</td>
        </tr>)}
      </tbody></table>
    </div>}
    {data.rows.map(r => <p key={r.key}><strong>{r.label}</strong>　{r.summary}
      {r.missing.length > 0 && <small> · 文档 {r.missing.map(i=>i+1).join("、")} 缺少依据</small>}</p>)}
    {data.evidence.map((e,i) => <details key={i} open={data.evidence.length <= 3} className="assistant-evidence">
      <summary>文档 {e.document+1} · {e.label} · {citationLocation(e.citation)}</summary>
      <p>{e.citation.quote}</p>
      <button type="button" className="secondary-action" onClick={() => open(e.citation)}>定位原文</button>
    </details>)}
    <small>共 {data.calls} 次工具请求 · {data.rounds} 次模型请求 · {data.replans ?? 0} 次重规划 · {data.tokens ? data.tokens + " tokens" : "无用量数据"}</small>
  </div>;
}

export function TaskAssistant({ documents, current }: {documents: Document[]; current: Document}) {
  const [ids, setIds] = useState([current.latest_version_id]);
  const [goal, setGoal] = useState("");
  const [online, setOnline] = useState(false);
  const [pause, setPause] = useState(false);
  const [run, setRun] = useState<Run | null>(null);
  const [trace, setTrace] = useState<AssistantStep[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [focus, setFocus] = useState<Citation | null>(null);
  const pending = useRef<AbortController | null>(null);
  const key = "docpilot.assistant." + ids.join(".");
  const active = focus && documents.find(d => d.latest_version_id === focus.version_id);
  const ready = ids.length > 0 && ids.every(id => documents.some(d => d.latest_version_id === id && d.status === "indexed"));

  function remember(id?: string) {
    try { if (id) sessionStorage.setItem(key,id); else sessionStorage.removeItem(key); } catch { /* Storage is optional. */ }
  }

  async function restore(id: string) {
    pending.current?.abort();
    const c = new AbortController();
    pending.current = c;
    setBusy(true); setError("");
    try {
      const value: Run = await (await checked(await fetch(base+"/"+encodeURIComponent(id), {signal:c.signal, cache:"no-store"}))).json();
      if (c.signal.aborted) return;
      setRun(value);
      setTrace(value.report?.trace ?? value.trace ?? []);
    } catch (ex) {
      if (!c.signal.aborted) setError(ex instanceof Error ? ex.message : "读取失败");
    } finally { if (!c.signal.aborted) setBusy(false); }
  }

  useEffect(() => {
    setRun(null); setTrace([]); setError(""); setFocus(null); setOnline(false); setBusy(false);
    let saved: string | null = null;
    try { saved = sessionStorage.getItem(key); } catch { /* Ignore disabled storage. */ }
    if (saved) void restore(saved);
    return () => pending.current?.abort();
  }, [key]);

  async function start(resume: boolean) {
    if (busy || !ready || (resume ? !run : !goal.trim())) return;
    const c = new AbortController();
    pending.current = c;
    setBusy(true); setError(""); setTrace([]);
    try {
      const response = await checked(await fetch(resume ? base+"/"+run!.run_id+"/resume" : base, {
        method:"POST", signal:c.signal, headers:{"Content-Type":"application/json", Accept:"text/event-stream"},
        body: resume ? undefined : JSON.stringify({mode:"auto", version_ids:ids, goal:goal.trim(), online,
          pause_after_plan:pause, previous:run?.report ? run.run_id : undefined}),
      }));
      await readEvents(response, e => {
        if (c.signal.aborted) return;
        if (e.run_id) {
          remember(e.run_id);
          setRun({run_id:e.run_id, goal:resume ? run!.goal : goal.trim(), status:"running", report:null,
            online:resume ? run!.online : online});
          if (!resume) setGoal("");
        }
        if (e.trace) setTrace(e.trace);
        if (["completed","failed","paused"].includes(e.type)) {
          setRun(prev => prev && {...prev,status:e.type,report:e.report ?? null});
        }
      });
    } catch (ex) {
      if (!c.signal.aborted) setError(ex instanceof Error ? ex.message : "执行失败");
    } finally { if (!c.signal.aborted) setBusy(false); }
  }

  async function excel() {
    if (!run?.report) return;
    try {
      const res = await checked(await fetch(base+"/"+run.run_id+"/report.xlsx"));
      saveFile(await res.blob(), "DocPilot.xlsx");
    } catch (e) { setError(e instanceof Error ? e.message : "导出失败"); }
  }

  return <section className="tool-card task-assistant" id="tool-assistant">
    <div className="section-heading"><h2>智能助手</h2>
      {run && <button className="secondary-action" disabled={busy} onClick={() => {
        remember(); setRun(null); setTrace([]); setError(""); setGoal(""); setOnline(false);
      }}>新建会话</button>}
    </div>
    <p className="muted">自动选择证据问答、文档对比或表格统计。一次可以提出多个要求。</p>
    <form className="compact-form paper-compare-form" onSubmit={e=>{e.preventDefault(); void start(false);}}>
      <fieldset disabled={busy}><legend>按勾选顺序分析 · 已选 {ids.length} / 6</legend>
        <div className="paper-options">{documents.map(d => {
          const v = d.latest_version_id, selected = ids.includes(v);
          return <label key={v}><input type="checkbox" checked={selected}
            disabled={!selected && (ids.length>=6 || d.status!=="indexed")}
            onChange={() => setIds(selected ? ids.filter(id=>id!==v) : [...ids,v])}/>
            {selected && (ids.indexOf(v)+1)+". "}{d.display_name}{d.status!=="indexed" && "（等待索引）"}</label>;
        })}</div>
      </fieldset>
      <label>{run?.report ? "继续追问" : "想了解或分析什么？"}
        <textarea rows={3} value={goal} maxLength={500} disabled={busy} onChange={e=>setGoal(e.target.value)}
          placeholder="查询服务期限，并按类别汇总「金额」。也可以比较两篇论文的准确率，计算百分点差值。"/>
      </label>
      <label className="compare-ai"><input type="checkbox" checked={online} disabled={busy}
        onChange={e=>setOnline(e.target.checked)}/>使用在线模型分流、问答与评估（会发送问题、文档名、相关原文、近期上下文和部分工具结果）</label>
      {!online && <small className="muted">本地模式使用规则回答和分析。通用问题可能只返回待核对的原文。</small>}
      <label className="compare-ai"><input type="checkbox" checked={pause} disabled={busy}
        onChange={e=>setPause(e.target.checked)}/>生成计划后暂停，确认再执行</label>
      <button className="primary-action" disabled={busy || !ready || !goal.trim() || !!run && !run.report}>
        {busy ? "处理中…" : run?.report ? "继续追问" : "开始执行"}</button>
    </form>
    {error && <p role="alert" className="analysis-warning">{error}</p>}
    {run && <div className="assistant-progress">
      <strong>{run.goal}</strong>
      <TaskPlan tasks={run.report?.tasks ?? trace[trace.length-1]?.tasks} />
      <ol aria-live="polite">{trace.map((t,i) => <li key={i}>
        <strong>{labels[t.node] || t.node}</strong>　{t.detail} <small>{t.ms} ms</small></li>)}</ol>
      {!busy && !run.report && (run.status === "running" ?
        <button className="secondary-action" onClick={()=>void restore(run.run_id)}>刷新任务状态</button> :
        <button className="primary-action" disabled={!ready} onClick={()=>void start(true)}>
          {run.status==="failed" ? "执行中断，重试" : "按计划继续"}{run.online ? "（使用模型）" : "（本地）"}</button>)}
      {run.report && <>
        <div className="assistant-exports">
          <button className="secondary-action" onClick={()=>void excel()}>下载 Excel</button>
          <button className="secondary-action" onClick={()=>markdown(run.report!)}>下载 Markdown</button>
          <button className="secondary-action" onClick={()=>window.print()}>打印 / 存为 PDF</button>
        </div>
        <AssistantResult data={run.report} open={setFocus}/>
      </>}
    </div>}
    {focus && active && <DocumentReaderDialog document={active} focus={focus} annotations={[]} onClose={()=>setFocus(null)}/>}
  </section>;
}
