// 页面容器负责把上传、任务轮询、筛选、审阅和证据问答串成一条工作流。
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { QuestionSteps } from "./shared/components/QuestionSteps";
import type { AgentWorkflow, ChatAnswer, Citation, Document, DocumentType, Finding, ReportFormat, ScreeningResult, TaskSummary } from "./types";
import { DocumentWorkspace } from "./features/documents/pages/DocumentWorkspace";
import { BusinessAnalysisPanel } from "./features/documents/components/BusinessAnalysisPanel";
import { DocumentCheckPanel } from "./features/documents/components/DocumentCheckPanel";
import { TaskAssistant } from "./features/documents/components/TaskAssistant";
import { PaperComparisonPanel } from "./features/documents/components/PaperComparisonPanel";
import { DocumentAnalysisPanel } from "./features/documents/components/DocumentAnalysisPanel";
import type { UploadedDocument } from "./features/documents/components/DocumentUploader";
import { ReviewWorkspace } from "./features/reviews/pages/ReviewWorkspace";
import {
  askQuestion,
  checkHealth,
  closeUnresolvedReview,
  createChatSession,
  createReview,
  decideFinding,
  getDocument,
  getFindings,
  getReviewReport,
  getReviewWorkflow,
  getScreeningResult,
  getTask,
  listDocuments,
  screenDocuments,
  supplementReview,
  ApiError,
} from "./shared/services/api";
import { EvidencePanel } from "./shared/components/EvidencePanel";
import { WorkflowTimeline } from "./shared/components/WorkflowTimeline";

// 终态任务不再轮询；其余状态仍由后端任务接口推进。
const terminalStatuses = new Set(["succeeded", "failed", "cancelled", "waiting_human"]);
const activeReviewKey = "docpilot.active_review";
type ActiveReviewPointer = { documentId: string; reviewId: string };
const documentStatus: Record<Document["status"], string> = {
  uploaded: "已上传",
  parsing: "解析中",
  parsed: "已解析",
  indexed: "已建立索引",
  failed: "处理失败",
};
const riskLabel: Record<string, string> = { high: "高风险", medium: "中风险", low: "低风险" };
const screeningFieldLabel: Record<string, string> = { amount: "合同金额", duration_days: "合同期限", risk: "风险等级" };
type HealthState = "checking" | "connected" | "disconnected";
type WorkspaceTool = "analysis" | "ask" | "check" | "review" | "screen" | "policy" | "tender" | "paper-compare" | "assistant";
type EvidenceSelection = { items: Citation[]; activeId: string | null; open: boolean };
const workspaceTools: { id: WorkspaceTool; title: string; types?: DocumentType[] }[] = [
  { id: "analysis", title: "文档分析" },
  { id: "assistant", title: "智能助手" },
  { id: "ask", title: "证据问答" },
  { id: "paper-compare", title: "多文档对比" },
  { id: "check", title: "跨文档核对" },
  { id: "review", title: "风险审阅", types: ["contract"] },
  { id: "screen", title: "合同筛选", types: ["contract"] },
  { id: "policy", title: "制度分析", types: ["policy"] },
  { id: "tender", title: "招投标对齐", types: ["tender", "bid"] },
];

function errorMessage(error: unknown, fallback: string) {
  // API 层已经把服务端错误转换为 Error，这里只负责提供安全的兜底文案。
  return error instanceof Error ? error.message : fallback;
}

function readActiveReview(): ActiveReviewPointer | null {
  const raw = window.sessionStorage.getItem(activeReviewKey);
  if (!raw) return null;
  try {
    const pointer = JSON.parse(raw) as Partial<ActiveReviewPointer> & { userId?: string };
    if (
      pointer && (!pointer.userId || pointer.userId === "anonymous")
      && typeof pointer.documentId === "string" && typeof pointer.reviewId === "string"
    ) {
      return { documentId: pointer.documentId, reviewId: pointer.reviewId };
    }
  } catch { /* 仅恢复格式有效的本地审阅位置。 */ }
  return null;
}

export default function App() {
  const [documents, setDocuments] = useState<Document[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [task, setTask] = useState<TaskSummary | null>(null);
  const [findings, setFindings] = useState<Finding[]>([]);
  const [reviewId, setReviewId] = useState<string | null>(null);
  const [workflow, setWorkflow] = useState<AgentWorkflow | null>(null);
  const [reviewVersion, setReviewVersion] = useState<number | null>(null);
  const [supplementing, setSupplementing] = useState(false);
  const [decidingId, setDecidingId] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);
  const [closingUnresolved, setClosingUnresolved] = useState(false);
  const [closedUnresolved, setClosedUnresolved] = useState(false);
  const [screening, setScreening] = useState<ScreeningResult | null>(null);
  const [screenDocumentIds, setScreenDocumentIds] = useState<string[]>([]);
  const [evidence, setEvidence] = useState<EvidenceSelection | null>(null);
  const [activeTool, setActiveTool] = useState<WorkspaceTool>("analysis");
  const [amount, setAmount] = useState("");
  const [deepAnalysis, setDeepAnalysis] = useState(false);
  const [question, setQuestion] = useState("");
  const [answer, setAnswer] = useState<ChatAnswer | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [health, setHealth] = useState<HealthState>("checking");
  const toolNavRef = useRef<HTMLElement>(null);
  // 切换文档时让上一份文档的异步响应失效。
  const viewEpoch = useRef(0);

  const selected = useMemo(
    () => documents.find((item) => item.document_id === selectedId) ?? null,
    [documents, selectedId],
  );
  const taskRunning = Boolean(task && !terminalStatuses.has(task.status));
  const parsePublished = task?.task_type === "parse_and_index" &&
    (task.current_node === "parsed" || task.current_node === "embed" || task.current_node === "index");
  const paymentSchedule = selected?.facts.payment_schedule ?? [];
  const paymentQuotes = [...new Set(paymentSchedule.map((term) => term.quote))];
  const ocrPages = selected?.latest_version?.parsed_content?.pages?.filter((page) => page.text_source === "ocr") ?? [];
  const currentScreenDocumentIds = screenDocumentIds.length ? screenDocumentIds : selected ? [selected.document_id] : [];
  const isResearch = selected?.document_type === "research" || selected?.archive?.category === "research";
  const tools = workspaceTools.filter((tool) => selected && (!tool.types || tool.types.includes(selected.document_type)));
  const visibleTool = tools.some((tool) => tool.id === activeTool) ? activeTool : "analysis";

  const refresh = useCallback(async (preferredId?: string) => {
    // 刷新列表时优先保留当前文档，避免异步任务完成后切换到另一项。
    const epoch = viewEpoch.current;
    try {
      const result = await listDocuments();
      if (preferredId && !result.items.some((item) => item.document_id === preferredId)) {
        const preferred = await getDocument(preferredId).catch(() => null);
        if (preferred) result.items.push(preferred);
      }
      if (epoch !== viewEpoch.current) return;
      setDocuments(result.items);
      setNextCursor(result.next_cursor);
      setSelectedId((current) => {
        const target = preferredId ?? current;
        if (target && result.items.some((item) => item.document_id === target)) return target;
        return result.items[0]?.document_id ?? null;
      });
      return result.items;
    } catch (loadError) {
      if (epoch !== viewEpoch.current) return;
      setError(errorMessage(loadError, "无法加载文档列表"));
    }
  }, []);

  async function loadMoreDocuments() {
    if (!nextCursor || loadingMore) return;
    const epoch = viewEpoch.current;
    setLoadingMore(true);
    try {
      const result = await listDocuments(nextCursor);
      if (epoch !== viewEpoch.current) return;
      setDocuments((current) => {
        const existing = new Set(current.map((item) => item.document_id));
        return [...current, ...result.items.filter((item) => !existing.has(item.document_id))];
      });
      setNextCursor(result.next_cursor);
    } catch (failure) {
      if (epoch === viewEpoch.current) setError(errorMessage(failure, "无法加载后续文档"));
    } finally { setLoadingMore(false); }
  }

  function clearDocumentResults() {
    // 切换文档必须清空旧结果，避免上一份合同的证据泄漏到当前详情页。
    viewEpoch.current += 1;
    setAnswer(null);
    setEvidence(null);
    setFindings([]);
    setReviewId(null);
    setWorkflow(null);
    setReviewVersion(null);
    setSupplementing(false);
    setDecidingId(null);
    setExporting(false);
    setClosingUnresolved(false);
    setClosedUnresolved(false);
    setScreening(null);
    setTask(null);
    setActiveTool("analysis");
    setQuestion("");
    setBusy(false);
    setError("");
  }

  function selectDocument(documentId: string) {
    if (documentId === selectedId) return;
    window.sessionStorage.removeItem(activeReviewKey);
    clearDocumentResults();
    setSelectedId(documentId);
    setScreenDocumentIds([documentId]);
  }

  async function handleUploaded(result: UploadedDocument) {
    // 重复上传可能没有 taskId，此时服务端已有索引，直接刷新文档即可。
    clearDocumentResults();
    window.sessionStorage.removeItem(activeReviewKey);
    setSelectedId(result.documentId);
    setScreenDocumentIds([result.documentId]);
    const epoch = viewEpoch.current;
    await refresh(result.documentId);
    if (!result.taskId) return;
    try {
      const uploadedTask = await getTask(result.taskId);
      if (epoch === viewEpoch.current) setTask(uploadedTask);
    } catch (taskError) {
      if (epoch === viewEpoch.current) setError(`上传成功，但读取处理任务失败：${errorMessage(taskError, "未知错误")}`);
    }
  }

  // 首次就绪及后端重新连通时加载文档，恢复审阅前重新核实服务端任务。
  useEffect(() => {
    let disposed = false;
    let wasConnected = false;
    const probe = async () => {
      const connected = await checkHealth();
      if (disposed) return;
      setHealth(connected ? "connected" : "disconnected");
      const load = connected && !wasConnected;
      wasConnected = connected;
      if (!load) return;
      const pointer = readActiveReview();
      const epoch = viewEpoch.current;
      const items = await refresh(pointer?.documentId);
      if (disposed || epoch !== viewEpoch.current || !pointer || !items?.some((item) => item.document_id === pointer.documentId)) return;
      try {
        // 补证会创建新任务，恢复时从审阅记录读取当前任务。
        const snapshot = await getReviewWorkflow(pointer.reviewId);
        if (disposed || epoch !== viewEpoch.current || !snapshot.task_id) return;
        const nextTask = await getTask(snapshot.task_id);
        if (disposed || epoch !== viewEpoch.current) return;
        setScreenDocumentIds([pointer.documentId]);
        setReviewId(pointer.reviewId);
        setTask(nextTask);
        setActiveTool("review");
      } catch (error) {
        if (!disposed && epoch === viewEpoch.current && error instanceof ApiError
          && (error.code === "TASK_NOT_FOUND" || error.code === "REVIEW_NOT_FOUND")) {
          window.sessionStorage.removeItem(activeReviewKey);
        }
      }
    };
    void probe();
    const timer = window.setInterval(() => { void probe(); }, 15_000);
    return () => { disposed = true; window.clearInterval(timer); };
  }, [refresh]);

  // 轮询当前任务；清理旧计时器可以避免切换文档后写错任务状态。
  useEffect(() => {
    if (!task || terminalStatuses.has(task.status)) return;
    const taskId = task.task_id;
    const epoch = viewEpoch.current;
    let disposed = false;
    const timer = window.setInterval(async () => {
      try {
        const next = await getTask(taskId);
        if (!disposed && epoch === viewEpoch.current) setTask((current) => current?.task_id === taskId ? next : current);
      } catch (pollError) {
        if (!disposed && epoch === viewEpoch.current) setError(`任务状态更新失败：${errorMessage(pollError, "请检查后端服务")}`);
      }
    }, 700);
    return () => { disposed = true; window.clearInterval(timer); };
  }, [task?.task_id, task?.status]);

  // 原文保存后刷新当前文档，筛选和审阅等终态任务再读取结果。
  useEffect(() => {
    if (!task) return;
    let disposed = false;
    const epoch = viewEpoch.current;
    const finished = terminalStatuses.has(task.status);
    if (task.status === "failed") {
      const detail = task.failure ? `${task.failure.message}（${task.failure.code}）` : "后台任务执行失败";
      setError(detail);
    }
    const loadResult = async () => {
      try {
        if (task.task_type === "parse_and_index" && selectedId) {
          const updated = await getDocument(selectedId);
          if (!disposed && epoch === viewEpoch.current) {
            setDocuments((items) => items.map((item) => item.document_id === updated.document_id ? updated : item));
          }
        } else if (task.task_type === "screen") {
          const result = await getScreeningResult(task.task_id);
          if (!disposed && epoch === viewEpoch.current) setScreening(result);
        } else if (task.task_type === "review" && (reviewId || task.result_ref)) {
          const currentReviewId = reviewId || task.result_ref;
          const [result, snapshot] = await Promise.all([getFindings(currentReviewId!), getReviewWorkflow(currentReviewId!)]);
          if (snapshot.task_id && snapshot.task_id !== task.task_id) {
            const nextTask = await getTask(snapshot.task_id);
            if (!disposed && epoch === viewEpoch.current) setTask(nextTask);
            return;
          }
          if (!disposed && epoch === viewEpoch.current) {
            setReviewId(currentReviewId);
            setFindings(result.items);
            setWorkflow(snapshot.state);
            setReviewVersion(snapshot.version);
            setClosedUnresolved(snapshot.status === "closed_unresolved");
          }
        }
      } catch (resultError) {
        if (!disposed && epoch === viewEpoch.current) setError(`读取任务结果失败：${errorMessage(resultError, "未知错误")}`);
      }
    };
    if (task.task_type === "parse_and_index" ? parsePublished || finished : finished && task.status !== "failed") {
      void loadResult();
    }
    return () => { disposed = true; };
  }, [task?.status, task?.task_id, task?.task_type, task?.result_ref, parsePublished, reviewId, selectedId]);

  async function runScreen() {
    // 筛选先创建异步任务，进度由上面的统一任务轮询逻辑更新。
    if (!selected || taskRunning || busy) return;
    const threshold = Number(amount);
    if (!Number.isFinite(threshold) || threshold <= 0) {
      setError("请先填写大于 0 的合同金额。当前筛选仅支持明确的金额条件。");
      return;
    }
    const epoch = viewEpoch.current;
    setBusy(true); setError("");
    try {
      const result = await screenDocuments(currentScreenDocumentIds, `合同金额大于 ${threshold} 元`, threshold, deepAnalysis);
      const nextTask = await getTask(result.task_id);
      if (epoch === viewEpoch.current) { setScreening(null); setTask(nextTask); }
    } catch (screenError) {
      if (epoch === viewEpoch.current) setError(errorMessage(screenError, "合同筛选失败"));
    } finally { if (epoch === viewEpoch.current) setBusy(false); }
  }

  async function openScreenReview(item: ScreeningResult["items"][number]) {
    // 打开筛选任务自动创建的独立审阅，复用现有任务轮询和风险展示流程。
    if (!item.review_id || !item.review_task_id) return;
    clearDocumentResults();
    window.sessionStorage.setItem(activeReviewKey, JSON.stringify({ documentId: item.document_id, reviewId: item.review_id }));
    setSelectedId(item.document_id);
    setScreenDocumentIds([item.document_id]);
    setActiveTool("review");
    const epoch = viewEpoch.current;
    try {
      const nextTask = await getTask(item.review_task_id);
      if (epoch === viewEpoch.current) {
        setReviewId(item.review_id);
        setTask(nextTask);
      }
    } catch (loadError) {
      if (epoch === viewEpoch.current) setError(errorMessage(loadError, "无法打开审阅任务"));
    }
  }

  async function runReview() {
    // 审阅与筛选共享任务生命周期，成功后再读取风险发现。
    if (!selected || taskRunning || busy) return;
    const epoch = viewEpoch.current;
    setBusy(true); setError("");
    try {
      const result = await createReview([selected.document_id]);
      if (epoch !== viewEpoch.current) return;
      window.sessionStorage.setItem(activeReviewKey, JSON.stringify({ documentId: selected.document_id, reviewId: result.review_id }));
      const nextTask = await getTask(result.task_id);
      if (epoch === viewEpoch.current) {
        setReviewId(result.review_id);
        setFindings([]);
        setWorkflow(null);
        setTask(nextTask);
      }
    } catch (reviewError) {
      if (epoch === viewEpoch.current) setError(errorMessage(reviewError, "合同审阅失败"));
    } finally { if (epoch === viewEpoch.current) setBusy(false); }
  }

  async function decide(finding: Finding, decision: "approved" | "rejected", note: string) {
    if (!reviewId || decidingId) return;
    const epoch = viewEpoch.current;
    setDecidingId(finding.finding_id);
    setError("");
    try {
      const updated = await decideFinding(reviewId, finding, decision, note);
      if (epoch !== viewEpoch.current) return;
      setFindings((items) => items.map((item) => item.finding_id === updated.finding_id
        ? { ...item, review_status: updated.review_status, review_note: updated.review_note, version: updated.version }
        : item));
    } catch (decisionError) {
      if (epoch !== viewEpoch.current) return;
      if (decisionError instanceof ApiError && decisionError.code === "REVIEW_CONFLICT") {
        // 并发修改时重新读取风险项，用户可在看到新版本后再提交。
        const latest = await getFindings(reviewId).catch(() => null);
        if (latest && epoch === viewEpoch.current) setFindings(latest.items);
      }
      setError(errorMessage(decisionError, "人工确认失败"));
    } finally { if (epoch === viewEpoch.current) setDecidingId(null); }
  }

  async function closeUnresolved(note: string) {
    if (!reviewId || closingUnresolved) return;
    const epoch = viewEpoch.current;
    setClosingUnresolved(true); setError("");
    try {
      await closeUnresolvedReview(reviewId, note);
      if (epoch === viewEpoch.current) {
        setClosedUnresolved(true);
        setTask((current) => current && current.result_ref === reviewId
          ? { ...current, status: "cancelled", current_node: "human_resolution" } : current);
      }
    } catch (closeError) {
      if (epoch === viewEpoch.current) setError(errorMessage(closeError, "结案失败"));
    } finally { if (epoch === viewEpoch.current) setClosingUnresolved(false); }
  }

  async function addReviewEvidence(page: number, quote: string, note: string) {
    if (!selected || !reviewId || reviewVersion === null || supplementing || closingUnresolved) return;
    const epoch = viewEpoch.current;
    setSupplementing(true);
    setError("");
    try {
      const result = await supplementReview(reviewId, {
        version_id: selected.latest_version_id, page, quote, note, expected_version: reviewVersion,
      });
      if (epoch !== viewEpoch.current) return;
      const nextTask = await getTask(result.task_id);
      if (epoch !== viewEpoch.current) return;
      setWorkflow(null);
      setFindings([]);
      setReviewVersion(result.version);
      setTask(nextTask);
    } catch (supplementError) {
      if (epoch === viewEpoch.current) setError(errorMessage(supplementError, "补证复核失败"));
    } finally { if (epoch === viewEpoch.current) setSupplementing(false); }
  }

  async function exportReport(format: ReportFormat) {
    if (!reviewId || exporting) return;
    const epoch = viewEpoch.current;
    setExporting(true);
    setError("");
    try {
      const report = await getReviewReport(reviewId, format);
      if (epoch !== viewEpoch.current) return;
      const extension = format === "markdown" ? "md" : format;
      const url = URL.createObjectURL(report);
      const link = document.createElement("a");
      link.href = url;
      link.download = `docpilot-${reviewId}.${extension}`;
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1_000);
    } catch (reportError) {
      if (epoch === viewEpoch.current) setError(errorMessage(reportError, "报告导出失败"));
    } finally { if (epoch === viewEpoch.current) setExporting(false); }
  }

  function switchTool(tool: WorkspaceTool) {
    setActiveTool(tool);
    // 从面板内跳转时，把工具选择区带回视口。
    const nav = toolNavRef.current;
    if (nav && nav.getBoundingClientRect().top < 100) {
      window.requestAnimationFrame(() => nav.scrollIntoView({ block: "start" }));
    }
  }

  function showEvidence(items: Citation[], activeId = items[0]?.citation_id ?? null) {
    // 打开抽屉时保留整组引用，并定位本次点击的证据。
    if (items.length) setEvidence({ items, activeId, open: true });
  }

  async function ask(prompt = question) {
    // 问答接口返回可追溯引用，页面同时保存答案和引用列表。
    if (!selected || selected.status !== "indexed" || busy || !prompt.trim()) return;
    const epoch = viewEpoch.current;
    setBusy(true); setError("");
    try {
      // Cache only a session handle. A new version never inherits an older answer.
      const key = `docpilot.chat.${selected.document_id}.${selected.latest_version_id}`;
      let id: string | null = null;
      try { id = sessionStorage.getItem(key); } catch { /* Storage may be unavailable. */ }
      const submit = async (sessionId: string | null) => {
        const current = sessionId || (await createChatSession(selected.document_id)).session_id;
        try { sessionStorage.setItem(key, current); } catch { /* Keep single-turn chat working. */ }
        return askQuestion(current, selected.document_id, prompt.trim());
      };
      const result = await submit(id).catch((err: unknown) => {
        if (id && err instanceof ApiError && err.code === "SESSION_NOT_FOUND") return submit(null);
        throw err;
      });
      if (epoch === viewEpoch.current) {
        setAnswer(result);
        setEvidence((current) => current?.open ? current : (result.citations.length ? {
          items: result.citations, activeId: result.citations[0].citation_id, open: false,
        } : null));
      }
    } catch (questionError) {
      if (epoch === viewEpoch.current) setError(errorMessage(questionError, "问题提交失败"));
    } finally { if (epoch === viewEpoch.current) setBusy(false); }
  }

  const actionDisabled = busy || taskRunning || selected?.status !== "indexed";

  return <div className="app-shell">
    <header className="topbar">
      <div className="brand">
        <span className="brand-mark" aria-hidden="true">D</span>
        <div><span className="brand-name">DocPilot</span><h1>文档工作台</h1></div>
      </div>
      <div className="topbar-actions">
        {health !== "connected" && <div className={`health ${health}`} aria-live="polite">
          {health === "disconnected" ? "后端未就绪" : "正在检查后端"}
        </div>}
        {evidence && <button type="button" className="evidence-toggle" aria-haspopup="dialog"
          onClick={() => setEvidence({ ...evidence, open: true })}>原文证据 <span>{evidence.items.length}</span></button>}
      </div>
    </header>
    <main className="page">
      {error && <div className="error-banner" role="alert"><span>{error}</span><button onClick={() => setError("")} aria-label="关闭错误提示">×</button></div>}
      <div className="main-grid">
        <DocumentWorkspace documents={documents} selectedId={selectedId} onSelect={selectDocument} onUploaded={handleUploaded}
          uploadDisabled={taskRunning} nextCursor={nextCursor} loadingMore={loadingMore} onLoadMore={() => void loadMoreDocuments()} />
        <div className="detail-column">
          {selected ? <>
            <section className="detail-card">
              <div className="detail-header">
                <div><span className="eyebrow">{selected.archive?.label ?? "当前文档"}</span><h2>{selected.display_name}</h2>{selected.display_name !== selected.filename && <p>{selected.filename}</p>}</div>
                <span className={`large-status ${selected.status}`}>{documentStatus[selected.status]}</span>
              </div>
              {!!selected.archive?.tags.length && <div className="archive-tags">{selected.archive.tags.map((tag) => <span key={tag}>{tag}</span>)}</div>}
              {selected.document_type === "contract" && (visibleTool === "review" || visibleTool === "screen") && <>
                <div className="fact-grid">
                  <div><small>合同金额</small><strong>{selected.facts.amount?.toLocaleString("zh-CN") ?? "无依据"}</strong></div>
                  <div><small>合同期限</small><strong>{selected.facts.duration_days != null ? `${selected.facts.duration_days} 天` : "无依据"}</strong></div>
                  <div><small>付款期限</small><strong>{
                    selected.facts.payment_days != null
                      ? `${selected.facts.payment_days} ${paymentSchedule[0]?.unit ?? "天"}`
                      : paymentQuotes.length ? "见付款原文" : "无依据"
                  }</strong></div>
                  <div><small>风险等级</small><strong>{selected.facts.risk ? (riskLabel[selected.facts.risk] ?? selected.facts.risk) : "无依据"}</strong></div>
                </div>
                {paymentQuotes.length > 0 && <details className="payment-details">
                  <summary>付款条款原文</summary>
                  <ul>{paymentQuotes.map((quote) => <li key={quote}>{quote}</li>)}</ul>
                </details>}
              </>}
            </section>
            <nav className="tool-nav" aria-label="文档工具" ref={toolNavRef}>
              {tools.map(({ id, title }) => <button key={id} type="button" className="tool-tab" aria-pressed={visibleTool === id}
                onClick={() => switchTool(id)}>{isResearch && id === "analysis" ? "论文速读" : title}</button>)}
            </nav>
            <WorkflowTimeline task={task} />
            <div className="tool-content">
              {visibleTool === "analysis" && <DocumentAnalysisPanel key={`${selected.document_id}:${selected.latest_version_id}:${selected.status === "indexed" ? "parsed" : selected.status}`}
                document={selected} onCompare={isResearch ? () => switchTool("paper-compare") : undefined} />}
              {selected.document_type === "contract" && <>
              <section id="tool-screen" className="tool-card" hidden={visibleTool !== "screen"}>
                <div className="section-heading"><h2>按合同金额筛选</h2></div>
                <form className="form-row" onSubmit={(event) => { event.preventDefault(); void runScreen(); }}>
                  <input aria-label="最低合同金额（元）" type="number" min="0" step="any" placeholder="金额大于（元）" value={amount} onChange={(event) => setAmount(event.target.value)} />
                  <button type="submit" disabled={actionDisabled || !amount.trim()}>开始筛选</button>
                </form>
                <label className="deep-analysis-option"><input type="checkbox" checked={deepAnalysis} onChange={(event) => setDeepAnalysis(event.target.checked)} />自动审阅命中的合同</label>
                <details className="screen-scope"><summary>筛选文档（已选 {currentScreenDocumentIds.length} 份，最多 20 份）</summary>
                  <div className="screen-scope-list">{documents.filter((item) => item.document_type === "contract" && item.status === "indexed").map((item) => <label key={item.document_id}>
                    <input type="checkbox" checked={currentScreenDocumentIds.includes(item.document_id)} onChange={() => {
                      // 没有显式选择时从当前文档开始，再应用本次勾选变化。
                      const current = currentScreenDocumentIds;
                      const next = current.includes(item.document_id) ? current.filter((id) => id !== item.document_id) : [...current, item.document_id];
                      if (next.length > 0 && next.length <= 20) setScreenDocumentIds(next);
                    }} />{item.display_name}
                  </label>)}</div>
                </details>
                {screening && <div className="screen-result"><div className="result-strip">共 {screening.total} 份文档，{screening.matched} 份符合条件</div>
                  {screening.items.map((item) => <div className="screen-result-item" key={item.document_id}>
                    <strong>{documents.find((documentItem) => documentItem.document_id === item.document_id)?.display_name ?? item.document_id}</strong>
                    <span>{item.missing_fields.length ? "无依据 · 无法判断" : item.matched ? "符合条件" : "未符合条件"}</span>
                    <small>{item.missing_fields.length ? `缺少字段：${item.missing_fields.map((field) => screeningFieldLabel[field] ?? field).join("、")}` : item.matched_conditions.length ? `命中条件：${item.matched_conditions.map((field) => screeningFieldLabel[field] ?? field).join("、")}` : "没有满足筛选条件"}</small>
                    {item.review_task_id && <button type="button" onClick={() => void openScreenReview(item)}>打开审阅</button>}
                  </div>)}
                </div>}
              </section>
              <section id="tool-review" className="tool-card" hidden={visibleTool !== "review"}>
                <div className="section-heading"><h2>按规则检查合同风险</h2><button onClick={runReview} disabled={actionDisabled || supplementing}>开始审阅</button></div>
                {reviewId && <ReviewWorkspace key={task?.task_type === "review" ? task.task_id : reviewId} findings={findings} reviewId={reviewId} workflow={workflow} decidingId={decidingId} exporting={exporting} closingUnresolved={closingUnresolved} closedUnresolved={closedUnresolved} supplementing={supplementing} ocrPages={ocrPages} onSupplement={(page, quote, note) => void addReviewEvidence(page, quote, note)} onDecision={(finding, decision, note) => void decide(finding, decision, note)} onExport={(format) => void exportReport(format)} onShowEvidence={showEvidence} onCloseUnresolved={(note) => void closeUnresolved(note)} />}
              </section></>}
              <section id="tool-ask" className="tool-card" hidden={visibleTool !== "ask"}>
                <div className="section-heading"><h2>询问当前文档</h2></div>
                {selected.status === "parsed" && <p className="muted">索引完成后即可提问。原文和分析已可查看。</p>}
                <form className="form-row" onSubmit={(event) => { event.preventDefault(); void ask(); }}>
                  <input aria-label="文档问题" placeholder="例如：付款条件是什么？" value={question} onChange={(event) => setQuestion(event.target.value)} />
                  <button type="submit" disabled={busy || selected.status !== "indexed" || !question.trim()}>{busy ? "正在分析…" : "提问"}</button>
                </form>
                <button className="secondary-action qa-recall" type="button" disabled={busy || selected.status !== "indexed"}
                  onClick={() => void ask("上一条的依据是什么？")}>回看上次回答的原文</button>
                {answer && <div className="answer">
                  {answer.answer_source === "llm" && <strong>AI 证据回答</strong>}
                  <p role="status">{answer.answer ?? answer.reason ?? "无依据。当前证据不足以回答这个问题。"}</p>
                  {answer.model_status === "unavailable" && <small>模型暂不可用，已返回规则核验结果。</small>}
                  {answer.model_status === "unverified" && <small>模型摘录未通过原文核验，已返回规则核验结果。</small>}
                  {answer.agent_trace && <QuestionSteps trace={answer.agent_trace} />}
                  {answer.citations.length > 0 && <button type="button" className="secondary-action" aria-haspopup="dialog"
                    onClick={() => showEvidence(answer.citations)}>查看 {answer.citations.length} 条原文证据</button>}
                </div>}
              </section>
              <div id="tool-check" hidden={visibleTool !== "check"}>
                <DocumentCheckPanel key={selected.document_id} documents={documents} selected={selected} onShowEvidence={showEvidence} />
              </div>
              {visibleTool === "assistant" && <TaskAssistant key={selected.latest_version_id}
                documents={documents} current={selected} />}
              {visibleTool === "paper-compare" && <PaperComparisonPanel key={selected.document_id}
                documents={documents} currentId={selected.document_id} />}
              {(selected.document_type === "policy" || selected.document_type === "tender" || selected.document_type === "bid") &&
                <div id={selected.document_type === "policy" ? "tool-policy" : "tool-tender"} hidden={visibleTool !== "policy" && visibleTool !== "tender"}>
                  <BusinessAnalysisPanel key={selected.document_id} documents={documents} selected={selected} onShowEvidence={showEvidence} />
                </div>}
            </div>
          </> : <section className="empty-detail">
            <div className="empty-icon" aria-hidden="true" />
            <h2>先添加一份文档</h2>
            <p>上传文档后，可阅读原文、分析要点并核对问答证据。</p>
          </section>}
        </div>
      </div>
    </main>
    {evidence?.open && <EvidencePanel citations={evidence.items} selectedCitationId={evidence.activeId} documents={documents}
      onClose={() => setEvidence((current) => current && { ...current, open: false })} />}
  </div>;
}
