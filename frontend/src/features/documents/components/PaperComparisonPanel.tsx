import { useEffect, useRef, useState } from "react";
import { compareDocuments } from "../../../shared/services/api";
import type { Citation, ComparisonProfile, Document, DocumentComparison } from "../../../types";
import { citationLocation, escapeHtml, reportEvidence, saveFile } from "../evidenceExport";
import { DocumentReaderDialog } from "./DocumentReaderDialog";

const profiles = { auto: "自动识别", research: "科研论文", contract: "合同条款", general: "通用资料" };
const modelLabels = {
  off: "", used: "模型解读仅供参考，请根据编号回看对应原文。",
  not_configured: "未配置大模型，已完成本地对比。",
  unavailable: "模型暂不可用，已保留原文对比。", unverified: "未获得有多份引文支持的解读。",
  no_evidence: "同一维度下缺少两份可对照的原文，未调用模型。",
};
const maxDocuments = 6;
const refs = (indices: number[]) => indices.map((i) => "文档 " + (i + 1)).join("、");

function downloadReport(data: DocumentComparison) {
  const notes = ["# 多文档对比报告", profiles[data.profile]];
  if (data.question) notes.push("关注问题\n\n> " + escapeHtml(data.question).replaceAll("\n", "\n> "));
  for (const doc of data.documents) {
    notes.push("文档 " + (doc.index + 1) + " · " + escapeHtml(doc.title) + " · 版本 " + doc.version_id);
    if (doc.warning) notes.push(doc.warning);
  }
  if (modelLabels[data.model_status]) notes.push(modelLabels[data.model_status]);
  for (const row of data.rows) {
    notes.push("## " + row.label, row.summary);
    const note = data.notes.find((n) => n.dimension === row.key);
    if (note) notes.push("模型解读（" + refs(note.refs) + "）\n\n" + escapeHtml(note.summary));
    for (const doc of data.documents) {
      const cite = doc.evidence[row.key];
      notes.push("### 文档 " + (doc.index + 1) + " · " + escapeHtml(doc.title),
        cite ? reportEvidence(cite) : "未定位到可验证的原文。");
    }
  }
  saveFile(new Blob([notes.join("\n\n")], { type: "text/markdown;charset=utf-8" }), "多文档对比报告.md");
}

function ComparisonResults({ data, onOpen }: { data: DocumentComparison; onOpen: (c: Citation) => void }) {
  const [onlyChanges, setOnlyChanges] = useState(false);
  const differences = data.rows.filter((row) => row.kind === "different" || row.kind === "different_amount");
  const rows = onlyChanges ? differences : data.rows;
  return <div className="compare-results">
    <div className="section-heading">
      <h3 className="paper-result-title">{profiles[data.profile]} · {data.documents.length} 份文档</h3>
      <button type="button" className="secondary-action" onClick={() => downloadReport(data)}>下载完整报告</button>
    </div>
    <details className="compare-trace">
      <summary>查看对比过程 · {data.rows.length} 个维度 · {Math.round(data.elapsed_ms)} ms</summary>
      <ol>{data.documents.map((doc) => <li key={doc.version_id}>{doc.title} · {doc.tools.join(" → ")} · {doc.elapsed_ms} ms</li>)}</ol>
    </details>
    {data.documents.map((doc) => doc.warning &&
      <p className="analysis-warning" key={doc.version_id}>{doc.title} · {doc.warning}</p>)}
    {modelLabels[data.model_status] && <p className="muted" role="status">{modelLabels[data.model_status]}</p>}
    <div className="compare-filters">
      <button type="button" aria-pressed={!onlyChanges} onClick={() => setOnlyChanges(false)}>全部维度 {data.rows.length}</button>
      <button type="button" disabled={!differences.length} aria-pressed={onlyChanges}
        onClick={() => setOnlyChanges(true)}>仅看差异 {differences.length}</button>
    </div>
    <div className="paper-table-scroll" tabIndex={0} role="region" aria-label="多文档原文对比表">
      <table className="paper-table compare-grid" style={{ minWidth: 152 + 222 * data.documents.length }}>
        <thead><tr><th scope="col">对比维度</th>{data.documents.map((doc) =>
          <th key={doc.version_id} scope="col"><small>文档 {doc.index + 1}</small>{doc.title}</th>)}</tr></thead>
        {rows.map((row) => {
          const note = data.notes.find((n) => n.dimension === row.key);
          const repeated = row.groups.filter((group) => group.length > 1 && row.groups.length > 1);
          return <tbody key={row.key}>
            <tr>
              <th scope="row" data-kind={row.kind}>{row.label}
                <small>{row.summary}</small>
                {row.missing.length > 0 && <small>{data.documents.length - row.missing.length}/{data.documents.length} 份有依据</small>}
                {repeated.map((group) => <small key={group[0]}>{refs(group)} 原文相同</small>)}
              </th>
              {data.documents.map((doc) => {
                const citation = doc.evidence[row.key];
                return <td key={doc.version_id}>{citation ? <>
                  {row.highlights[doc.index] && <strong className="compare-highlight">{row.highlights[doc.index]}</strong>}
                  <p>{citation.quote}</p>
                  <button type="button" className="secondary-action" onClick={() => onOpen(citation)}
                    aria-label={doc.title + " · " + row.label + " · 查看原文"}>查看原文 · {citationLocation(citation)}</button>
                </> : <span className="muted">未定位到证据</span>}</td>;
              })}
            </tr>
            {note && <tr><td colSpan={data.documents.length + 1} className="compare-note">
              <strong>模型解读 · {refs(note.refs)}</strong> {note.summary}
            </td></tr>}
          </tbody>;
        })}
      </table>
    </div>
  </div>;
}

export function PaperComparisonPanel({ documents, currentId }: { documents: Document[]; currentId: string }) {
  const [ids, setIds] = useState([currentId]);
  const [question, setQuestion] = useState("");
  const [profile, setProfile] = useState<ComparisonProfile>("auto");
  const [useModel, setUseModel] = useState(false);
  const [result, setResult] = useState<DocumentComparison | null>(null);
  const [focus, setFocus] = useState<Citation | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const pending = useRef<AbortController | null>(null);
  const isReady = (doc: Document) => doc.status === "parsed" || doc.status === "indexed";
  const selected = ids.map((id) => documents.find((d) => d.document_id === id))
    .filter((doc): doc is Document => !!doc && isReady(doc));
  const waiting = Boolean(question.trim()) && selected.some((doc) => doc.status !== "indexed");
  const focusDocument = focus && selected.find((doc) => doc.latest_version_id === focus.version_id);
  const versions = selected.map((doc) => doc.latest_version_id);
  const stale = result && (versions.length !== result.documents.length ||
    result.documents.some((doc, i) => doc.version_id !== versions[i]));
  const disabled = waiting || versions.length < 2 || versions.length > maxDocuments;

  useEffect(() => () => pending.current?.abort(), []);

  function reset() {
    setResult(null);
    setFocus(null);
    setError("");
  }

  async function run() {
    if (pending.current || disabled) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    reset();
    try {
      const data = await compareDocuments(versions, profile, question.trim(), useModel, controller.signal);
      if (!controller.signal.aborted) setResult(data);
    } catch (failure) {
      if (!controller.signal.aborted) setError(failure instanceof Error ? failure.message : "对比未完成");
    } finally {
      if (pending.current === controller) pending.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return <section id="tool-paper-compare" className="tool-card paper-comparison">
    <div className="section-heading"><h2>多文档对比</h2></div>
    <form className="compact-form paper-compare-form" onChange={reset}
      onSubmit={(event) => { event.preventDefault(); void run(); }}>
      <fieldset>
        <legend>选择 2–{maxDocuments} 份文档 · 已选 {selected.length} 份</legend>
        <div className="paper-options">
          {documents.map((doc) => {
            const checked = ids.includes(doc.document_id);
            return <label key={doc.document_id}>
              <input type="checkbox" checked={checked} disabled={busy || (!checked && (!isReady(doc) || selected.length >= maxDocuments))}
                onChange={(event) => setIds(event.target.checked ? [...ids, doc.document_id] : ids.filter((id) => id !== doc.document_id))} />
              <span>{doc.display_name}<small> · {isReady(doc) ? doc.archive?.label ?? "文档" : "解析未完成"}</small></span>
            </label>;
          })}
        </div>
      </fieldset>
      {documents.filter(isReady).length < 2 && <p className="muted">请再上传一份文档，或在左侧加载更多文档。</p>}
      <div className="compare-inputs">
        <label>对比类型
          <select value={profile} disabled={busy} onChange={(e) => setProfile(e.target.value as ComparisonProfile)}>
            {Object.entries(profiles).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
          </select>
        </label>
        <label>关注问题（选填）
          <input value={question} maxLength={500} disabled={busy} placeholder="例如：各篇论文使用了哪些数据集？"
            onChange={(event) => setQuestion(event.target.value)} />
        </label>
      </div>
      <label className="compare-ai"><input type="checkbox" checked={useModel} disabled={busy}
        onChange={(e) => setUseModel(e.target.checked)} />让已配置的大模型归纳异同（会发送问题和原文摘录）</label>
      {waiting && <p className="muted">按问题检索需要等待索引完成，清空问题可立即对比。</p>}
      <button type="submit" className="primary-action" disabled={busy || disabled}>{busy ? "正在逐份核对原文…" : "开始对比"}</button>
    </form>
    {error && <p className="analysis-warning" role="alert">{error}</p>}
    {stale && <p role="alert">文档版本或选择范围已变化，请重新对比。</p>}
    {result && !stale && <ComparisonResults data={result} onOpen={setFocus} />}
    {!stale && focus && focusDocument && <DocumentReaderDialog key={focus.citation_id} document={focusDocument}
      annotations={[]} focus={focus} onClose={() => setFocus(null)} />}
  </section>;
}
