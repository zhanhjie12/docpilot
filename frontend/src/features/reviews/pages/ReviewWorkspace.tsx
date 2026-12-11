import { useState } from "react";
import type { AgentField, AgentWorkflow, Citation, EvidenceIssue, Finding, ParsedTextPage, ReportFormat } from "../../../types";
import { RiskFindingList } from "../components/RiskFindingList";

interface ReviewWorkspaceProps {
  findings: Finding[];
  reviewId: string | null;
  workflow: AgentWorkflow | null;
  decidingId: string | null;
  exporting: boolean;
  closingUnresolved: boolean;
  closedUnresolved: boolean;
  supplementing: boolean;
  ocrPages: ParsedTextPage[];
  onSupplement: (page: number, quote: string, note: string) => void;
  onDecision: (finding: Finding, decision: "approved" | "rejected", note: string) => void;
  onExport: (format: ReportFormat) => void;
  onShowEvidence: (citations: Citation[], selectedId: string) => void;
  onCloseUnresolved: (note: string) => void;
}

const fieldLabel: Record<string, string> = {
  amount: "合同金额", duration_days: "合同期限", payment_days: "付款期限",
  payment_terms: "付款条款", acceptance: "验收条款", liability_cap: "责任上限",
  renewal: "续约条款", confidentiality: "保密条款", dispute_resolution: "争议解决", risk: "风险标记",
};

function fieldText(field: AgentField): string {
  // 未找到原文时显示证据状态，不把 null 或候选值包装成已确认的结论。
  if (field.status !== "found") return field.reason || "当前证据不足，需人工核对";
  if (Array.isArray(field.value)) return field.value.join(" / ");
  if (typeof field.value === "number") return field.value.toLocaleString("zh-CN");
  return String(field.value ?? "待确认");
}

function issueText(issue: EvidenceIssue): string {
  switch (issue.code) {
    case "not_retrieved": return "未检索到可支持判断的条款。";
    case "parse_incomplete": return `解析覆盖不足。第 ${issue.pages?.join("、") ?? ""} 页缺少可用文字。`;
    case "ocr_unconfirmed": return `第 ${issue.pages?.join("、") ?? ""} 页使用了 OCR。请对照原件提交已确认的完整条款。`;
    case "reference_unresolved": return `未找到可唯一定位的引用目标 ${issue.references?.join("、") ?? ""}。`;
    case "evidence_conflict": return `证据冲突。请核对${fieldLabel[issue.field ?? ""] ?? "对应条款"}。`;
    default: return "原文或引用尚未核验，请核对对应版本。";
  }
}

export function ReviewWorkspace({ findings, reviewId, workflow, decidingId, exporting, closingUnresolved, closedUnresolved, supplementing, ocrPages, onSupplement, onDecision, onExport, onShowEvidence, onCloseUnresolved }: ReviewWorkspaceProps) {
  const [reviewAction, setReviewAction] = useState<"supplement" | "close" | null>(null);
  const [resolutionNote, setResolutionNote] = useState("");
  const [page, setPage] = useState("");
  const [quote, setQuote] = useState("");
  const [supplementNote, setSupplementNote] = useState("");
  // 报告只在已创建审阅后开放；风险列表可继续显示等待人工审核的结果。
  const fields = workflow?.report?.fields ?? workflow?.extracted_fields ?? [];
  const node = workflow?.current_node ? workflow.node_results[workflow.current_node] : null;
  const issues = node?.output?.issues ?? [];
  const canSupplement = reviewId && workflow?.status === "waiting_human" && findings.length === 0 && !closedUnresolved;
  const pageNumber = Number(page);
  const supplementReady = Number.isInteger(pageNumber) && pageNumber > 0 && quote.trim() && supplementNote.trim();
  return <section className="review-panel">
    {workflow && <div className="agent-fields">
      <div className="section-heading"><div><span className="eyebrow">Agent 分析</span><h2>{workflow.report ? "已核验字段" : "待核验字段"}</h2></div></div>
      {issues.length > 0
        ? <ul className="agent-warning">{issues.map((issue, index) => <li key={index}>{issueText(issue)}</li>)}</ul>
        : node?.error && <p className="agent-warning">{node.error}</p>}
      {workflow.supplement_note && <p>最近一轮补证说明　{workflow.supplement_note}</p>}
      {fields.length > 0 && <details className="inline-details"><summary>查看字段与引用 · {fields.length} 项</summary><div className="agent-field-list">{fields.map((field, index) => <div className="agent-field" key={`${field.document_id}-${field.version_id}-${field.name}-${index}`}>
        <strong>{fieldLabel[field.name] ?? field.name}</strong>
        <span>{fieldText(field)}</span>
        {field.citations.length > 0 && <button type="button" onClick={() => onShowEvidence(field.citations, field.citations[0].citation_id)}>查看原文</button>}
      </div>)}</div></details>}
    </div>}
    <div className="section-heading"><div><span className="eyebrow">规则审阅</span><h2>风险发现</h2></div><span className="count-pill">{findings.length}</span></div>
    {reviewId && <div className="report-actions" aria-label="导出审阅报告">
      <span>导出报告</span>
      <button type="button" disabled={exporting} onClick={() => onExport("json")}>JSON</button>
      <button type="button" disabled={exporting} onClick={() => onExport("markdown")}>Markdown</button>
      <button type="button" disabled={exporting} onClick={() => onExport("csv")}>CSV</button>
    </div>}
    {reviewId && findings.length === 0
      ? <div className="empty-state">{workflow?.status === "waiting_human" ? "证据不足或字段冲突，请人工核对上方字段及原文。" : "本次审阅没有发现已核验的高风险项。"}</div>
      : <RiskFindingList findings={findings} decidingId={decidingId} onDecision={onDecision} onShowEvidence={onShowEvidence} />}
    {closedUnresolved && <p className="agent-warning">本次审阅已由人工标记为无法判断并结案。</p>}
    {canSupplement && <>
      {(workflow?.evidence?.length ?? 0) > 0 && <button type="button" onClick={() => {
        const candidates = workflow?.evidence ?? [];
        if (candidates[0]) onShowEvidence(candidates, candidates[0].citation_id);
      }}>查看本轮原文候选</button>}
      {ocrPages.length > 0 && <details className="review-ocr">
        <summary>查看 OCR 候选文本</summary>
        {ocrPages.map((item) => <section key={item.page}>
          <h4>第 {item.page} 页 · 待核对</h4>
          <pre>{item.text}</pre>
        </section>)}
      </details>}
      <div className="choice-row review-choices" aria-label="人工复核方式">
        <button type="button" className="secondary-action" aria-pressed={reviewAction === "supplement"} disabled={supplementing || closingUnresolved}
          onClick={() => setReviewAction("supplement")}>补充原文证据</button>
        <button type="button" className="secondary-action" aria-pressed={reviewAction === "close"} disabled={supplementing || closingUnresolved}
          onClick={() => setReviewAction("close")}>无法判断结案</button>
      </div>
      {reviewAction === "supplement" && <form className="review-supplement" onSubmit={(event) => {
        event.preventDefault();
        if (supplementReady && !supplementing && !closingUnresolved) onSupplement(pageNumber, quote.trim(), supplementNote.trim());
      }}>
        <label>原文页码<input type="number" min="1" step="1" value={page} onChange={(event) => setPage(event.target.value)} /></label>
        <label>该页连续原文<textarea maxLength={1200} value={quote} onChange={(event) => setQuote(event.target.value)} /></label>
        <label>补证说明<input maxLength={1000} value={supplementNote} onChange={(event) => setSupplementNote(event.target.value)} /></label>
        <button className="primary-action" type="submit" disabled={supplementing || closingUnresolved || !supplementReady}>{supplementing ? "正在提交补证" : "补证并重新核验"}</button>
      </form>}
      {reviewAction === "close" && <div className="form-row"><input aria-label="无法判断结案备注" placeholder="说明线下确认原因或后续处理人" value={resolutionNote} onChange={(event) => setResolutionNote(event.target.value)} /><button type="button" disabled={supplementing || closingUnresolved || !resolutionNote.trim()} onClick={() => onCloseUnresolved(resolutionNote.trim())}>标记无法判断并结案</button></div>}
    </>}
  </section>;
}
