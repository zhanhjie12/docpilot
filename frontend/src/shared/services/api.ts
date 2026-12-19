import type { AgentWorkflow, ChatAnswer, ChatSession, Document, DocumentType, Finding, FindingDecision, PolicyAnswer, ReportFormat, ReviewSupplement, ScreeningResult, TaskSummary, TenderCheckResult, TenderRequirementResult } from "../../types";
import type { Citation, ComparisonProfile, DocumentComparison, DocumentAnalysis, DocumentCheck, DocumentCheckAction, DocumentCheckInput, DocumentCheckListItem, DocumentCheckScope, DocumentVersion, ModelPaperBrief, PaperComparison } from "../../types";

// API_BASE 指向 FastAPI 的版本化前缀；API_ROOT 用于访问不带 /api/v1 的就绪探针。
export const API_BASE = (import.meta.env.VITE_API_BASE as string | undefined) ?? "http://localhost:8000/api/v1";
const API_ROOT = API_BASE.replace(/\/api\/v1\/?$/, "");

export class ApiError extends Error {
  code: string;
  requestId?: string;
  constructor(message: string, code = "HTTP_ERROR", requestId?: string) {
    super(message);
    this.code = code;
    this.requestId = requestId;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  // 所有请求统一解析错误信封，页面只需要处理 ApiError.message。
  const response = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers: {
      Accept: "application/json",
      ...(init?.headers ?? {}),
    },
  });
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    const error = body?.error;
    throw new ApiError(error?.message ?? `请求失败（HTTP ${response.status}）`, error?.code, error?.request_id);
  }
  return body as T;
}

// 文档列表用于左侧工作区，并返回可继续分页的游标。
export async function listDocuments(cursor?: string): Promise<{ items: Document[]; next_cursor: string | null }> {
  return request(cursor ? `/documents?cursor=${encodeURIComponent(cursor)}` : "/documents");
}

export async function getDocument(documentId: string): Promise<Document> {
  return request(`/documents/${encodeURIComponent(documentId)}`);
}

function documentVersionPath(documentId: string, versionId: string): string {
  return `/documents/${encodeURIComponent(documentId)}/versions/${encodeURIComponent(versionId)}`;
}

export async function getDocumentAnalysis(documentId: string, versionId: string, signal: AbortSignal): Promise<DocumentAnalysis> {
  return request(`${documentVersionPath(documentId, versionId)}/analysis`, { signal });
}

export async function getModelPaperBrief(documentId: string, versionId: string, signal: AbortSignal): Promise<ModelPaperBrief> {
  return request(`${documentVersionPath(documentId, versionId)}/paper-brief`, { method: "POST", signal });
}

export async function runDocumentModelAnalysis(documentId: string, versionId: string): Promise<DocumentAnalysis> {
  return request(`${documentVersionPath(documentId, versionId)}/analysis`, { method: "POST" });
}

export function compareDocuments(versionIds: string[], profile: ComparisonProfile, question: string,
  useModel: boolean, signal: AbortSignal): Promise<DocumentComparison> {
  return request("/research/compare-agent", {
    method: "POST", headers: { "Content-Type": "application/json" }, signal,
    body: JSON.stringify({ version_ids: versionIds, profile, question: question || undefined, use_model: useModel }),
  });
}

export async function comparePapers(versionIds: string[], question?: string, signal?: AbortSignal): Promise<PaperComparison> {
  return request("/research/compare", {
    method: "POST", headers: { "Content-Type": "application/json" }, signal,
    body: JSON.stringify({ version_ids: versionIds, question }),
  });
}

export async function getAnnotatedDocument(documentId: string, versionId: string, signal?: AbortSignal): Promise<{ file: Blob; filename: string; count: number }> {
  const response = await fetch(`${API_BASE}${documentVersionPath(documentId, versionId)}/annotated`, { signal });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(body?.error?.message ?? "下载标注副本失败", body?.error?.code, body?.error?.request_id);
  }
  const disposition = response.headers.get("content-disposition")?.match(/filename\*=UTF-8''([^;]+)/i);
  return {
    file: await response.blob(), filename: disposition ? decodeURIComponent(disposition[1]) : "docpilot-annotated",
    count: Number(response.headers.get("x-docpilot-annotations") ?? "0"),
  };
}

export interface UploadResult extends Document { task_id: string | null; }

export async function checkHealth(): Promise<boolean> {
  try {
    // /ready checks storage, database, task manager, and enabled embedding resources.
    const response = await fetch(`${API_ROOT}/ready`, { headers: { Accept: "application/json" } });
    if (!response.ok) return false;
    const body = await response.json().catch(() => null);
    return body?.status === "ready";
  } catch {
    // A network error is represented as "not ready" so the header does not claim a false connection.
    return false;
  }
}

export async function uploadDocument(file: File, displayName?: string, documentType: DocumentType = "contract"): Promise<UploadResult> {
  // 文件使用 multipart 上传；幂等键避免用户重复点击产生重复任务。
  const form = new FormData(); form.append("file", file); form.append("document_type", documentType); if (displayName) form.append("display_name", displayName);
  return request("/documents", { method: "POST", body: form, headers: { "Idempotency-Key": crypto.randomUUID() } });
}

// 任务状态由页面定时轮询，直到进入终态。
export async function getTask(taskId: string): Promise<TaskSummary> { return request(`/tasks/${encodeURIComponent(taskId)}`); }

export async function screenDocuments(documentIds: string[], query: string, amount?: number, deepAnalysis = false): Promise<{ task_id: string }> {
  // amount 为空时不发送条件，避免把未填写的输入转换成错误的 0。
  const conditions = amount && amount > 0 ? { amount: { field: "amount", operator: "gt", value: amount } } : undefined;
  return request("/documents/screen", { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": crypto.randomUUID() }, body: JSON.stringify({ document_ids: documentIds, query, conditions, deep_analysis: deepAnalysis }) });
}

// 只有筛选任务成功后才读取结果，后端会校验任务类型和状态。
export async function getScreeningResult(taskId: string): Promise<ScreeningResult> { return request(`/tasks/${encodeURIComponent(taskId)}/screening-result`); }
// 创建审阅任务并返回 review_id/task_id，详情结果在任务完成后获取。
export async function createReview(documentIds: string[]): Promise<{ review_id: string; task_id: string }> { return request("/reviews", { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": crypto.randomUUID() }, body: JSON.stringify({ document_ids: documentIds }) }); }
// 风险发现和问答会话都以当前文档 ID 作为边界。
export async function getFindings(reviewId: string): Promise<{ items: Finding[] }> { return request(`/reviews/${encodeURIComponent(reviewId)}/findings`); }
// 返回已持久化的 Agent 节点快照，页面刷新后也能展示字段与待确认原因。
export async function getReviewWorkflow(reviewId: string): Promise<{ state: AgentWorkflow | null; status: string; task_id: string | null; version: number }> { return request(`/reviews/${encodeURIComponent(reviewId)}/workflow`); }
export async function supplementReview(reviewId: string, evidence: ReviewSupplement): Promise<{ task_id: string; version: number }> {
  return request(`/reviews/${encodeURIComponent(reviewId)}/supplement`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(evidence),
  });
}
export async function closeUnresolvedReview(reviewId: string, note: string): Promise<{ status: "closed_unresolved"; version: number }> {
  const review = await request<{ version: number }>(`/reviews/${encodeURIComponent(reviewId)}`);
  return request(`/reviews/${encodeURIComponent(reviewId)}/close-unresolved`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ note, expected_version: review.version }),
  });
}
// 人工确认必须携带当前风险项版本；后端冲突响应由统一错误处理传给页面。
export async function decideFinding(reviewId: string, finding: Finding, decision: "approved" | "rejected", note: string): Promise<FindingDecision> {
  return request(`/reviews/${encodeURIComponent(reviewId)}/findings/${encodeURIComponent(finding.finding_id)}/decision`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ decision, note: note.trim() || null, expected_version: finding.version }),
  });
}

// 报告接口返回 JSON 或纯文本；下载时保留原始字节，避免再次序列化破坏格式。
export async function getReviewReport(reviewId: string, format: ReportFormat): Promise<Blob> {
  const response = await fetch(`${API_BASE}/reviews/${encodeURIComponent(reviewId)}/report?format=${format}`, {
    headers: {
      Accept: format === "json" ? "application/json" : "text/plain",
    },
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(body?.error?.message ?? `报告下载失败（HTTP ${response.status}）`, body?.error?.code, body?.error?.request_id);
  }
  return response.blob();
}
// 读取引用指定的 PDF 版本，由后端校验资源归属。
export async function getDocumentPdf(documentId: string, versionId: string, signal: AbortSignal): Promise<Blob> {
  const path = `/documents/${encodeURIComponent(documentId)}/versions/${encodeURIComponent(versionId)}/pdf`;
  const response = await fetch(`${API_BASE}${path}`, {
    signal,
    headers: {
      Accept: "application/pdf",
    },
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(body?.error?.message ?? `无法读取 PDF 原件（HTTP ${response.status}）`, body?.error?.code, body?.error?.request_id);
  }
  const pdf = await response.blob();
  if (pdf.type !== "application/pdf" || !pdf.size) {
    throw new ApiError("服务未返回可以预览的 PDF 原件");
  }
  return pdf;
}

export async function createChatSession(documentId: string): Promise<ChatSession> { return request("/chat/sessions", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ document_ids: [documentId] }) }); }
// 问题提交后由后端检索证据，返回值包含 answer 和 citations。
export async function askQuestion(sessionId: string, documentId: string, question: string): Promise<ChatAnswer> { return request(`/chat/${encodeURIComponent(sessionId)}/ask`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ document_ids: [documentId], question, top_k: 5 }) }); }

export async function setPolicyMetadata(versionId: string, metadata: { policy_family_id: string; issuer: string; org_scope: string; effective_from: string; effective_to: string | null; status: "active" | "draft" | "retired" }): Promise<void> {
  await request(`/policies/versions/${encodeURIComponent(versionId)}/metadata`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(metadata) });
}

export async function askPolicy(documentId: string, orgScope: string, asOfDate: string, question: string): Promise<PolicyAnswer> {
  return request("/policies/ask", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ document_ids: [documentId], org_scope: orgScope, as_of_date: asOfDate, question }) });
}

export async function checkTender(tenderVersionId: string, bidVersionId: string, requirementQueries: string[]): Promise<TenderCheckResult> {
  return request("/tenders/check", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ tender_version_id: tenderVersionId, bid_version_id: bidVersionId, requirement_queries: requirementQueries }) });
}

export async function listTenderRequirements(versionId: string): Promise<TenderRequirementResult> {
  return request(`/tenders/versions/${encodeURIComponent(versionId)}/requirements`);
}

export async function listDocumentVersions(documentId: string): Promise<{ items: DocumentVersion[] }> {
  return request(`/documents/${encodeURIComponent(documentId)}/versions`);
}

export async function findDocumentCheckCandidates(scope: DocumentCheckScope, query: string): Promise<Record<"left" | "right", Citation[]>> {
  return request("/document-checks/candidates", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...scope, query }) });
}

export async function createDocumentCheck(input: DocumentCheckInput): Promise<DocumentCheck> {
  return request("/document-checks", {
    method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": crypto.randomUUID() }, body: JSON.stringify(input),
  });
}

export async function listDocumentChecks(documentId: string): Promise<{ items: DocumentCheckListItem[] }> {
  return request(`/document-checks?document_id=${encodeURIComponent(documentId)}`);
}

export async function getDocumentCheck(checkId: string): Promise<DocumentCheck> {
  return request(`/document-checks/${encodeURIComponent(checkId)}`);
}

export async function decideDocumentCheck(check: DocumentCheck, decision: DocumentCheckAction, note: string): Promise<DocumentCheck> {
  return request(`/document-checks/${encodeURIComponent(check.check_id)}/decision`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ decision, note, expected_version: check.version }),
  });
}

export async function exportDocumentCheck(checkId: string): Promise<Blob> {
  const result = await request<DocumentCheck>(`/document-checks/${encodeURIComponent(checkId)}/report`);
  return new Blob([JSON.stringify(result, null, 2)], { type: "application/json" });
}
