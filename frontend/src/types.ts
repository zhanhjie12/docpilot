// 这些类型镜像后端 API 契约，调整状态或字段时需同步检查接口文档。
export type DocumentStatus = "uploaded" | "parsing" | "parsed" | "indexed" | "failed";
export type DocumentType = "contract" | "tender" | "bid" | "policy" | "research" | "other";
export interface DocumentArchive {
  category: string; label: string; tags: string[]; basis: "content" | "filename" | "document_type" | "unclassified";
}
export type TaskStatus = "queued" | "running" | "waiting_human" | "succeeded" | "failed" | "cancelled";

export interface PaymentTerm {
  trigger: string | null;
  value: number;
  unit: string;
  installment: boolean;
  requires_review: boolean;
  quote: string;
}

export interface ParsedTextPage { page: number; text: string; text_source?: "native" | "ocr"; }

export interface Document {
  document_id: string; filename: string; display_name: string; mime_type: string; status: DocumentStatus;
  document_type: DocumentType;
  archive?: DocumentArchive;
  page_count: number | null; quality_warnings: string[];
  facts: { amount: number | null; duration_days: number | null; payment_days?: number | null; payment_schedule?: PaymentTerm[]; risk: string | null; missing_fields?: string[] };
  latest_version_id: string; created_at: string; updated_at: string;
  latest_version?: { parsed_content?: { pages?: ParsedTextPage[] } } | null;
}
export interface TaskSummary { task_id: string; task_type: string; status: TaskStatus; progress: number; current_node: string | null; retry_count: number; failure: { code: string; message: string } | null; result_ref: string | null; created_at: string; updated_at: string; }
export interface Citation { citation_id: string; document_id: string; version_id: string; page: number | null; section: string | null; quote: string; char_start: number | null; char_end: number | null; }
export type PaperBrief = Record<"objective" | "method" | "data" | "result" | "limitations", Citation | null>;
export interface ModelPaperBrief {
  paper_brief: PaperBrief | null;
  model_status: "used" | "not_configured" | "unavailable" | "no_evidence";
}
export interface PaperComparison {
  question: string | null;
  papers: Array<{
    document_id: string;
    version_id: string;
    title: string;
    evidence: PaperBrief & { question: Citation | null };
  }>;
}
export type AnnotationKind = "important" | "gap";
export interface DocumentAnalysis {
  document_id: string;
  version_id: string;
  archive: DocumentArchive;
  paper_brief?: PaperBrief | null;
  summary: { label: string; citation: Citation }[];
  annotations: {
    kind: AnnotationKind; label: string; note: string; citation: Citation;
    origin?: "llm";
  }[];
  model_review?: { analyzed_chars: number; available_chars: number; accepted: number; discarded?: number; has_more?: boolean } | null;
  annotation_total: number;
  coverage: { page_count: number; ocr_pages: number[]; unreadable_pages: number[] };
}
export interface ScreeningResult { task_id: string; status: TaskStatus; total: number; matched: number; items: Array<{ document_id: string; matched: boolean; matched_conditions: string[]; missing_fields: string[]; facts: Document["facts"]; review_id?: string; review_task_id?: string }>; }
export interface Finding {
  finding_id: string; document_id: string; version_id: string;
  severity: "high" | "medium" | "low"; rule_id?: string; rule_version?: string; playbook_id?: string;
  title: string; explanation: string; recommendation: string;
  citations: Citation[]; review_status: string; review_note?: string | null; version: number;
}
// Agent 快照只用于展示字段、节点错误和可回溯引用；报告仍由服务端核验后导出。
export interface AgentField { name: string; value: unknown; status: "found" | "missing" | "unknown" | "needs_review"; confidence: number; citations: Citation[]; reason?: string | null; document_id?: string | null; version_id?: string | null; }
export interface EvidenceIssue {
  code: string;
  pages?: number[];
  references?: string[];
  field?: string;
}
export interface ReviewSupplement {
  version_id: string;
  page: number;
  quote: string;
  note: string;
  expected_version: number;
}
export interface AgentWorkflow {
  status: TaskStatus;
  current_node: string | null;
  errors: string[];
  extracted_fields: AgentField[];
  evidence?: Citation[];
  node_results: Record<string, { status: string; error?: string | null; output?: { issues?: EvidenceIssue[] } }>;
  report: { fields: AgentField[] } | null;
  previous_task_id?: string | null;
  supplement_note?: string | null;
}
// 人工确认使用风险项自己的版本号，避免覆盖另一位审阅者的决定。
export interface FindingDecision {
  finding_id: string; review_status: "approved" | "rejected";
  review_note: string | null; version: number;
}
export type ReportFormat = "json" | "markdown" | "csv";
export interface ChatSession { session_id: string; document_ids: string[]; version_ids: string[]; }
export interface QuestionTrace {
  outcome: "answered" | "insufficient_evidence";
  steps: { node: "search" | "rewrite" | "neighbors" | "check" | "plan" | "answer" | "recall" | "parts" | "coverage" | "refill"; detail: string; ms: number }[];
  tool_calls: number;
  elapsed_ms: number;
}
export interface ChatAnswer {
  agent_trace?: QuestionTrace;
  answer: string | null; status: "answered" | "insufficient_evidence"; needs_confirmation: boolean;
  evidence_status: "supported" | "related_insufficient" | "not_found"; reason?: string; citations: Citation[];
  answer_source?: "llm" | "rules" | null;
  model_status?: "unavailable" | "unverified";
}
export interface PolicyAnswer extends ChatAnswer { policy_versions: Array<{ version_id: string; policy_family_id: string; issuer: string; org_scope: string; effective_from: string; effective_to: string | null }> }
export interface TenderCheckResult { tender_version_id: string; bid_version_id: string; needs_confirmation: boolean; items: Array<{ requirement_query: string; status: "requirement_unverified" | "bid_evidence_missing" | "needs_review"; tender_citations: Citation[]; bid_citations: Citation[] }> }
export interface TenderRequirementResult { version_id: string; needs_confirmation: boolean; truncated: boolean; items: Array<{ requirement_query: string; citation: Citation; status: "needs_review" }> }

export interface DocumentVersion { version_id: string; version_number: number; status: DocumentStatus; }
export type DocumentCheckMode = "clause_text" | "procurement_total";
export type DocumentCheckStatus = "match" | "difference" | "basis_unconfirmed" | "insufficient_evidence";
export type DocumentCheckAction = "confirmed" | "returned" | "needs_material";
export interface DocumentCheckScope { left_version_id: string; right_version_id: string; }
export interface DocumentCheckEvidence { page: number; quote: string; }
export interface DocumentCheckInput extends DocumentCheckScope {
  mode: DocumentCheckMode;
  item: string;
  left_evidence?: DocumentCheckEvidence;
  right_evidence?: DocumentCheckEvidence;
}
export interface DocumentCheckSide {
  document_id: string; version_id: string; version_number: number; display_name: string; document_type: DocumentType;
  value: string | null; currency: string | null; tax_basis: "inclusive" | "exclusive" | null;
  citation: Citation | null; reason: string | null;
  scope: Record<string, { value: string; citation: Citation }>;
}
export interface DocumentCheckListItem { check_id: string; item: string; status: DocumentCheckStatus; created_at: string; }
export interface DocumentCheck extends DocumentCheckListItem {
  mode: DocumentCheckMode; reason: string; version: number; rule_version: string;
  left: DocumentCheckSide; right: DocumentCheckSide;
  decisions: Array<{ version: number; decision: DocumentCheckAction; note: string; created_at: string }>;
}

export type ComparisonProfile = "auto" | "research" | "contract" | "general";
export interface DocumentComparison {
  profile: Exclude<ComparisonProfile, "auto">;
  question: string;
  elapsed_ms: number;
  model_status: "off" | "not_configured" | "no_evidence" | "unavailable" | "unverified" | "used";
  documents: Array<{
    title: string; index: number; document_id: string; version_id: string;
    warning: string | null; tools: string[]; elapsed_ms: number;
    evidence: Record<string, Citation | null>;
  }>;
  rows: Array<{
    key: string; label: string; kind: "identical" | "different" | "same_amount" | "different_amount" | "insufficient";
    summary: string; missing: number[]; groups: number[][]; highlights: Record<number, string>;
  }>;
  notes: Array<{ dimension: string; summary: string; refs: number[] }>;
}

export interface AssistantTask {
  id: string; objective: string; tool: string; depends_on: string[]; documents: number[];
  attempts: number; status: "pending" | "running" | "retry" | "done" | "blocked"; reason: string;
}
export interface AssistantStep { node: string; detail: string; ms: number; tasks?: AssistantTask[] }
export interface AssistantReport {
  supervisor?: {route: "qa" | "task" | "hybrid" | "blocked"; origin: string; question: string; task: string};
  question_result?: {question: string; supported: boolean; reason: string; model_status?: string | null;
    trace: QuestionTrace; candidates: Array<{document: number; label: string; citation: Citation}>};
  tasks?: AssistantTask[]; complete?: boolean; replans?: number;
  documents: Array<{title: string; version_id: string}>;
  goal: string; summary: string; warnings: string[]; calls: number; rounds: number; tokens: number;
  trace: AssistantStep[];
  evidence: Array<{document: number; label: string; citation: Citation}>;
  rows: Array<{key: string; label: string; summary: string; missing: number[]}>;
  stats: Array<{document: number; table: number; column: string; count: number; empty: number; where: string[];
    group_by?: string; group?: string; operator?: string; threshold?: string; threshold_unit?: string;
    unit: string; mean: string; total: string|null; min: string; max: string; source: string}>;
  changes: Array<{base: number; target: number; metric: string; difference: string; sample: string}>;
}
