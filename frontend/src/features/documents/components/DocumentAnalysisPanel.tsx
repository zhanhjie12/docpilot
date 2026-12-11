import { useEffect, useState } from "react";
import type { AnnotationKind, Citation, Document, DocumentAnalysis, ModelPaperBrief } from "../../../types";
import { getAnnotatedDocument, getDocumentAnalysis, getModelPaperBrief, runDocumentModelAnalysis } from "../../../shared/services/api";
import { citationLocation, escapeHtml, paperFields, reportEvidence, saveFile } from "../evidenceExport";
import { DocumentReaderDialog } from "./DocumentReaderDialog";

const kinds: { id: AnnotationKind; label: string }[] = [
  { id: "important", label: "关键数据" },
  { id: "gap", label: "论据待核查" },
];

export function DocumentAnalysisPanel({ document, onCompare }: { document: Document; onCompare?: () => void }) {
  const { document_id: documentId, latest_version_id: versionId, status } = document;
  const canAnalyze = status === "parsed" || status === "indexed";
  const [analysis, setAnalysis] = useState<DocumentAnalysis>();
  const [modelBrief, setModelBrief] = useState<ModelPaperBrief>();
  const [briefAttempt, setBriefAttempt] = useState(0);
  const [kind, setKind] = useState<AnnotationKind | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [downloading, setDownloading] = useState(false);
  const [annotating, setAnnotating] = useState(false);
  const [reader, setReader] = useState<{ focus?: Citation } | null>(null);
  const research = document.document_type === "research" || (analysis?.archive.category ?? document.archive?.category) === "research";
  const annotations = analysis?.annotations.filter((mark) => mark.kind === "important" || mark.kind === "gap") ?? [];
  const keyData = annotations.filter((mark) => mark.kind === "important");
  const dataLabel = research ? "实验数据" : "关键数据";
  const canReadPaper = canAnalyze && research && Boolean(analysis);
  const brief = modelBrief?.paper_brief ?? analysis?.paper_brief;

  useEffect(() => {
    if (!canAnalyze) return;
    const request = new AbortController();
    void getDocumentAnalysis(documentId, versionId, request.signal).then(setAnalysis).catch((failure: unknown) => {
      if (!request.signal.aborted) setError(failure instanceof Error ? failure.message : "无法分析文档");
    });
    return () => request.abort();
  }, [documentId, versionId, canAnalyze]);

  useEffect(() => {
    if (!canReadPaper) return;
    const request = new AbortController();
    void getModelPaperBrief(documentId, versionId, request.signal).then((result) => {
      if (!request.signal.aborted) setModelBrief(result);
    }).catch(() => {
      if (!request.signal.aborted) setModelBrief({ paper_brief: null, model_status: "unavailable" });
    });
    return () => request.abort();
  }, [documentId, versionId, canReadPaper, briefAttempt]);

  async function annotate() {
    setAnnotating(true);
    setNotice("");
    try {
      setAnalysis(await runDocumentModelAnalysis(documentId, versionId));
    } catch (failure) {
      setNotice(failure instanceof Error ? failure.message : "AI 数据注解暂未完成");
    } finally {
      setAnnotating(false);
    }
  }

  async function download() {
    setDownloading(true);
    setNotice("");
    try {
      const { file, filename, count } = await getAnnotatedDocument(documentId, versionId);
      saveFile(file, filename);
      const candidateCount = annotations.length;
      setNotice(count < candidateCount ? `已写入 ${count} 处标注，其余候选可在工作台核对。` : `已下载，写入 ${count} 处标注。`);
    } catch (failure) { setNotice(failure instanceof Error ? failure.message : "下载标注副本失败"); }
    finally { setDownloading(false); }
  }

  function downloadReport() {
    if (!analysis) return;
    const sections = brief ? paperFields.map(([key, label]) => ({ label, citation: brief[key] })) : analysis.summary;
    const summary = sections.map(({ label, citation }) => `### ${label}\n\n${citation ? reportEvidence(citation) : "未定位到原文证据。"}`);
    const evidenceGaps = annotations.filter(({ kind: category }) => category === "gap")
      .map(({ label, note, citation }) => `### ${label}\n\n${note}\n\n${reportEvidence(citation)}`);
    const content = ["# 文档分析报告", `文件　${escapeHtml(document.filename)}\n\n版本　${versionId}\n\n归档　${analysis.archive.label}`,
      modelBrief?.paper_brief ? "## AI 论文速读" : brief ? "## 论文速读" : "## 重要内容摘要",
      ...(summary.length ? summary : ["可用于摘录的原文不足。"]),
      ...(research ? ["## 实验数据", ...(keyData.length ? keyData.map(({ note, citation }) =>
        `${escapeHtml(note)}\n\n${reportEvidence(citation)}`) : ["当前范围未定位到可核对的实验数据。"])] : []),
      "## 论据核查线索", ...(evidenceGaps.length ? evidenceGaps : ["当前范围暂无可展示的核查线索。"]),
      ...gaps, ...(analysis.annotation_total > analysis.annotations.length ? [`此次列出优先的 ${analysis.annotations.length} 条候选，共检出 ${analysis.annotation_total} 条。`] : [])];
    saveFile(new Blob([content.join("\n\n")], { type: "text/markdown;charset=utf-8" }), `${document.filename}-分析.md`);
  }

  const filtered = annotations.filter((mark) => !kind || mark.kind === kind);
  const coverage = analysis?.coverage;
  const modelReview = analysis?.model_review;
  const gaps = [
    coverage?.ocr_pages.length ? `OCR 待核对页 ${coverage.ocr_pages.join("、")}` : "",
    coverage?.unreadable_pages.length ? `未读到文本的页 ${coverage.unreadable_pages.join("、")}` : "",
  ].filter(Boolean);

  return <section id="tool-analysis" className="tool-card analysis-panel">
    <div className="section-heading">
      <h2>{research ? "论文速读" : "文档分析"}</h2>
      <div className="check-actions">
        <button type="button" disabled={!canAnalyze} onClick={() => setReader({})}>打开原文</button>
        {research && onCompare && <button type="button" className="secondary-action" disabled={!canAnalyze} onClick={onCompare}>与其他论文对照</button>}
        <button type="button" className="secondary-action" disabled={!analysis} onClick={downloadReport}>{research ? "下载阅读笔记" : "下载分析报告"}</button>
      </div>
    </div>
    {notice && <p className="muted" role="status">{notice}</p>}
    {!canAnalyze ? <p className="muted">{status === "failed" ? "文档解析未完成，请查看处理结果。" : "解析完成后即可查看原文、摘要和标注。"}</p>
      : error ? <p className="muted" role="alert">{error}</p>
      : !analysis ? <p className="muted" role="status">正在分析文档…</p>
      : <>
        {gaps.length > 0 && <p className="analysis-warning">{gaps.join(" · ")}。本次分析基于其余可读取的原文。</p>}
        <div className="analysis-sections">
          <section className="analysis-summary">
            <h3>{modelBrief?.paper_brief ? "AI 提取的论文要点" : brief ? "论文要点" : "重要内容摘要"}</h3>
            {research && (!modelBrief || modelBrief.model_status !== "used") && <p className="muted" role="status">
              {!modelBrief ? "正在用大模型提取原文证据…"
                : modelBrief.model_status === "no_evidence" ? "本次模型输出未定位到可核验的证据，下方为规则摘录。"
                  : modelBrief.model_status === "not_configured" ? "大模型尚未启用，下方为规则摘录。"
                    : "模型暂不可用，下方为规则摘录。"}
            </p>}
            {modelBrief?.model_status === "unavailable" && <button type="button" className="secondary-action" onClick={() => {
              setModelBrief(undefined);
              setBriefAttempt((attempt) => attempt + 1);
            }}>重试 AI 速读</button>}
            {brief ? <dl className="paper-brief">{paperFields.map(([key, label]) => {
              const citation = brief[key];
              return <div key={key}>
                <dt>{label}</dt>
                <dd>{citation ? <>
                  <p>{citation.quote}</p>
                  <button type="button" className="secondary-action" onClick={() => setReader({ focus: citation })}>查看原文 · {citationLocation(citation)}</button>
                </> : <span className="muted">未定位到原文证据</span>}</dd>
              </div>;
            })}</dl> : analysis.summary.length ? <ol className="analysis-items">{analysis.summary.map(({ label, citation }) => (
              <li key={citation.citation_id}>
                <strong>{label}</strong><p>{citation.quote}</p>
                <button type="button" className="secondary-action" onClick={() => setReader({ focus: citation })}>在原文中查看</button>
              </li>
            ))}</ol> : <p className="muted">可用于摘录的原文不足。</p>}
          </section>
          <section className="analysis-marks">
            <div className="analysis-item-heading">
              <h3>{dataLabel}与核查</h3>
            </div>
            <div className="choice-row" aria-label="按标注类型筛选">
              {kinds.map(({ id, label }) => <button key={id} type="button" aria-pressed={kind === id}
                onClick={() => setKind(kind === id ? null : id)}>{id === "important" ? dataLabel : label} {annotations.filter((mark) => mark.kind === id).length}</button>)}
            </div>
            <div className="check-actions annotation-actions">
              <button type="button" className="secondary-action" disabled={annotating || downloading || keyData.length === 0}
                onClick={() => void annotate()}>{annotating ? "AI 注解中…" : modelReview?.has_more ? "继续 AI 注解" : modelReview ? "重新 AI 注解" : "AI 注解数据"}</button>
              <button type="button" className="secondary-action" disabled={downloading || annotating} onClick={() => void download()}>
                {downloading ? "正在生成副本…" : "下载标注副本"}
              </button>
            </div>
            <p className="muted" role="status">{modelReview
              ? `已定位 ${modelReview.accepted} 条 AI 建议。处理范围 ${modelReview.analyzed_chars.toLocaleString()} / ${modelReview.available_chars.toLocaleString()} 字符。${modelReview.discarded ? `已过滤 ${modelReview.discarded} 条不符合标注条件的候选。` : ""}`
              : keyData.length ? `AI 注解会将含${dataLabel}的部分正文发送给配置的模型。` : `当前范围未定位到可核对的${dataLabel}。`}</p>
            {analysis.annotation_total > analysis.annotations.length && <p className="muted">显示优先的 {analysis.annotations.length} 条，共检出 {analysis.annotation_total} 条。</p>}
            {filtered.length ? <ul className="analysis-items">{filtered.map(({ kind: markKind, label, note, citation, origin }, index) => (
              <li key={`${markKind}-${citation.citation_id}-${index}`}>
                <strong>{label}{origin === "llm" ? " · AI 建议" : ""}</strong>
                <p><mark className={`analysis-mark ${markKind}`}>{citation.quote}</mark></p>
                <p className="muted">{note}</p>
                <button type="button" className="secondary-action" onClick={() => setReader({ focus: citation })}>在原文中查看</button>
              </li>
            ))}</ul> : <p className="muted">当前范围暂无可展示的标注。</p>}
          </section>
        </div>
      </>}
    {canAnalyze && reader && <DocumentReaderDialog document={document} annotations={annotations} focus={reader.focus} research={research}
      onClose={() => setReader(null)} />}
  </section>;
}
