import { useEffect, useRef, useState } from "react";
import { comparePapers } from "../../../shared/services/api";
import type { Citation, Document, PaperComparison } from "../../../types";
import { citationLocation, escapeHtml, paperFields, reportEvidence, saveFile } from "../evidenceExport";
import { DocumentReaderDialog } from "./DocumentReaderDialog";

const questionColumn = ["question", "问题相关原文"] as const;
const maxPapers = 6;

export function PaperComparisonPanel({ documents, currentId }: { documents: Document[]; currentId: string }) {
  const [selectedIds, setSelectedIds] = useState([currentId]);
  const [question, setQuestion] = useState("");
  const [result, setResult] = useState<PaperComparison | null>(null);
  const [focus, setFocus] = useState<Citation | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const pending = useRef<AbortController | null>(null);
  const papers = documents.filter((item) => item.document_type === "research" || item.archive?.category === "research");
  const readyPapers = papers.filter((item) => item.status === "parsed" || item.status === "indexed");
  const selected = readyPapers.filter((item) => selectedIds.includes(item.document_id));
  const waitingForIndex = Boolean(question.trim()) && selected.some((item) => item.status !== "indexed");
  const originals = new Map(documents.map((item) => [item.latest_version_id, item]));
  const focusDocument = focus && originals.get(focus.version_id);
  const columns = result?.question ? [questionColumn, ...paperFields] : paperFields;

  useEffect(() => () => pending.current?.abort(), []);

  async function run() {
    const query = question.trim();
    if (pending.current || waitingForIndex || selected.length < 2 || selected.length > maxPapers) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setError("");
    try {
      const data = await comparePapers(selected.map((item) => item.latest_version_id), query || undefined, controller.signal);
      if (!controller.signal.aborted) setResult(data);
    } catch (failure) {
      if (!controller.signal.aborted) setError(failure instanceof Error ? failure.message : "论文对照未完成");
    } finally {
      if (pending.current === controller) pending.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  function downloadNotes() {
    if (!result) return;
    const notes = ["# 论文对照笔记"];
    if (result.question) notes.push(`研究问题\n\n> ${escapeHtml(result.question).replaceAll("\n", "\n> ")}`);
    for (const paper of result.papers) {
      notes.push(`## ${escapeHtml(paper.title)}\n\n版本 ${paper.version_id}`);
      for (const [key, label] of columns) {
        const citation = paper.evidence[key];
        notes.push(`### ${label}\n\n${citation ? reportEvidence(citation) : "未定位到原文证据。"}`);
      }
    }
    saveFile(new Blob([notes.join("\n\n")], { type: "text/markdown;charset=utf-8" }), "论文对照笔记.md");
  }

  return <section id="tool-paper-compare" className="tool-card paper-comparison">
    <div className="section-heading"><h2>论文证据对照</h2></div>
    <form className="compact-form paper-compare-form" onSubmit={(event) => { event.preventDefault(); void run(); }}>
      <fieldset>
        <legend>选择 2–{maxPapers} 篇论文（已选 {selected.length}）</legend>
        <div className="paper-options">
          {papers.map((item) => {
            const checked = selectedIds.includes(item.document_id);
            const ready = readyPapers.includes(item);
            return <label key={item.document_id}>
              <input type="checkbox" checked={ready && checked} disabled={busy || !ready || (!checked && selected.length >= maxPapers)}
                onChange={(event) => {
                  const include = event.target.checked;
                  setSelectedIds((previous) => include ? [...previous, item.document_id] : previous.filter((id) => id !== item.document_id));
                }} />
              <span>{item.display_name}{!ready && <small> · 解析未完成</small>}</span>
            </label>;
          })}
        </div>
      </fieldset>
      {readyPapers.length < 2 && <p className="muted">请上传另一篇科研论文，解析完成后即可对照。</p>}
      <label>研究问题（选填）
        <input value={question} maxLength={500} disabled={busy}
          placeholder="填写后会增加一列相关原文" onChange={(event) => setQuestion(event.target.value)} />
      </label>
      {waitingForIndex && <p className="muted">按问题检索需要等待索引完成。清空问题可立即生成对照表。</p>}
      <button type="submit" className="primary-action" disabled={busy || waitingForIndex || selected.length < 2 || selected.length > maxPapers}>
        {busy ? "正在整理原文…" : "生成证据对照表"}
      </button>
    </form>
    {error && <p className="analysis-warning" role="alert">{error}</p>}
    {result && <>
      <div className="section-heading"><h3 className="paper-result-title">{result.question || "论文证据表"}</h3>
        <button type="button" className="secondary-action" onClick={downloadNotes}>下载对照笔记</button>
      </div>
      <div className="paper-table-scroll" tabIndex={0} role="region" aria-label="论文原文对照表">
        <table className="paper-table">
          <thead><tr><th scope="col">论文</th>{columns.map(([key, label]) => <th key={key} scope="col">{label}</th>)}</tr></thead>
          <tbody>{result.papers.map((paper) => <tr key={paper.version_id}>
            <th scope="row">{paper.title}</th>
            {columns.map(([key]) => {
              const citation = paper.evidence[key];
              return <td key={key}>{citation ? <>
                <p>{citation.quote}</p>
                <button type="button" className="secondary-action" disabled={!originals.has(citation.version_id)}
                  onClick={() => setFocus(citation)}>查看原文 · {citationLocation(citation)}</button>
              </> : <span className="muted">未定位到证据</span>}</td>;
            })}
          </tr>)}</tbody>
        </table>
      </div>
    </>}
    {focus && focusDocument && <DocumentReaderDialog key={focus.citation_id} document={focusDocument} annotations={[]}
      focus={focus} onClose={() => setFocus(null)} />}
  </section>;
}
