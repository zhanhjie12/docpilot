# DocPilot 前后端与 Agent 接口约定

本文是前后端共同使用的 MVP 接口合同。后端响应、前端 TypeScript 类型和 Agent 节点
都以这里的字段语义为准。接口版本固定在 `/api/v1`；字段新增必须向后兼容，字段删除
或语义改变需要提高版本号。

当前筛选与审阅接口的字段、规则和结果均为合同语义。制度问答已有独立的受限版本接口；招标要求和跨文档核对仍需分别补充请求 Schema、Citation 和错误约定。

## 1. 通用约定

### 1.1 请求头

```http
Authorization: Bearer <token>       # 本地工作台省略；旧 API 客户端在 AUTH_REQUIRED=true 时必填
X-Request-ID: <uuid>                # 客户端可传，服务端必须回传或生成
Idempotency-Key: <string>           # 上传、筛选、审阅等创建任务时使用
Content-Type: application/json
```

文件上传使用 `multipart/form-data`，不能同时把 JSON 作为请求体发送。

### 1.2 时间、空值和 ID

- 时间使用 UTC ISO 8601，例如 `2026-09-16T08:30:00Z`。
- ID 使用不透明字符串，前端不能依赖 UUID 格式或自行拼接 ID。
- “没有值”和“尚未分析”都使用 `null`，并通过 `status` 或 `missing_fields` 区分。
- 后端不得把金额、日期或风险等级编码成自由文本；前端按类型显示。

### 1.3 统一错误

所有 4xx/5xx 使用同一结构：

```json
{
  "error": {
    "code": "UNSUPPORTED_FILE",
    "message": "仅支持 PDF 或 DOCX",
    "details": {"allowed_types": ["application/pdf", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"]},
    "retryable": false,
    "request_id": "req_123"
  }
}
```

建议错误码：`VALIDATION_ERROR`、`UNSUPPORTED_FILE`、`FILE_TOO_LARGE`、`DOCUMENT_NOT_FOUND`、
`TASK_NOT_FOUND`、`PARSE_FAILED`、`INDEX_FAILED`、`MODEL_OUTPUT_INVALID`、`EVIDENCE_MISSING`、
`REVIEW_CONFLICT`、`IDEMPOTENCY_CONFLICT`、`INTERNAL_ERROR`。

请求参数必须先通过 Schema 校验，校验失败统一返回 `422 VALIDATION_ERROR`。请求模型拒绝
未知字段，避免前端拼写错误被静默忽略。尚未支持的能力应返回稳定错误，不提供貌似成功的假结果。

当前已实现的参数边界：文档筛选的 `document_ids` 必须为 1--20 个不重复的非空 ID，
`query` 不能是空白字符串；问答必须提供 `document_ids` 或 `version_ids`，`question` 不能为空，
`top_k` 必须为正整数；审阅决策的 `decision` 为 `approved` 或 `rejected`，且必须携带不小于 1
的 `expected_version`；版本比较的两个版本 ID 必须不同。`Idempotency-Key` 和 `Last-Event-ID`
会校验为 1--128 个可见 ASCII 字符。上传、筛选和审阅创建接口按身份处理幂等键；任务事件支持按序号恢复读取。

审阅创建时，前端为一次逻辑操作生成一个新的 `Idempotency-Key`，在超时或网络失败重试时
复用该键。相同身份、相同键且文档/版本范围相同时，服务端返回首次创建的 `review_id` 和
`task_id`，不会再次启动 Agent；范围内 ID 的顺序不影响判定。相同键用于不同范围时返回
`409 IDEMPOTENCY_CONFLICT`。创建响应的 `status` 固定为首次受理时的 `queued`，前端随后通过
`GET /tasks/{task_id}` 查询实时状态。

## 2. 核心资源状态

### 2.1 文档状态

```text
uploaded → parsing → parsed → indexed
                     └──────→ failed
```

`failed` 必须包含 `failure_code` 和面向用户的 `failure_message`。重新处理创建新的任务，
但不覆盖原文档版本和历史结果。

### 2.2 任务状态

```text
queued → running → waiting_human → succeeded
                  └──────────────→ failed
                  └──────────────→ cancelled
```

`waiting_human` 表示工作流暂停等待审核，不是失败。

## 3. 文档 API

### 3.1 上传文档

```http
POST /api/v1/documents
Content-Type: multipart/form-data
```

表单字段：`file`（必填）、`display_name`（可选）、`document_group_id`（可选）、`document_type`（可选，默认 `contract`；支持 `contract`、`tender`、`bid`、`policy`、`research`、`other`）。传入 `research` 会直接归入「科研论文」。

`file` 通过 `multipart/form-data` 声明为文件字段；`display_name` 和 `document_group_id`
是普通表单字段。上传支持 PDF、DOCX、UTF-8 Markdown 和 UTF-8 TXT。路由校验文件类型、
大小和内容，计算 SHA-256，写入本地对象存储并异步解析与索引。工作台默认上传为 `other`，自动归档分类与 `document_type` 的专项业务用途分别记录。

成功返回 `202 Accepted`：

```json
{
  "document_id": "doc_001",
  "version_id": "ver_001",
  "task_id": "task_parse_001",
  "status": "uploaded",
  "filename": "supplier-contract-v1.pdf",
  "mime_type": "application/pdf",
  "size_bytes": 182736,
  "content_sha256": "...",
  "created_at": "2026-09-16T08:30:00Z"
}
```

后端必须校验扩展名、真实 MIME、大小、空文件和 SHA-256。相同内容重复上传应返回已有
版本或明确的幂等结果，不能静默创建无限重复版本。

### 3.2 查询文档

```http
GET /api/v1/documents/{document_id}
GET /api/v1/documents?status=parsed&limit=20&cursor=...
GET /api/v1/documents/{document_id}/versions
GET /api/v1/documents/{document_id}/versions/{version_id}/pdf
```

PDF 预览接口按文档 ID、版本 ID 和访问身份读取原件，成功时返回 `application/pdf`。
版本与文档不匹配或不可访问时返回 `404`，DOCX 等非 PDF 版本返回 `415`。
前端使用返回的原件和引用的 `page` 在浏览器里定位原页。

文档详情至少包含：`document_id`、`filename`、`status`、`page_count`、`parser_name`、
`parser_version`、`quality_warnings`、`latest_version_id`、`created_at`、`updated_at`。`archive` 包含分类 `category`、名称 `label`、分类依据 `basis` 和主题 `tags`。

### 3.3 重新索引

```http
POST /api/v1/documents/{document_id}/reindex
```

返回 `{ "task_id": "...", "status": "queued" }`。只能对已成功上传的版本执行，任务必须幂等。

## 4. 任务与事件 API

### 4.1 查询任务

```http
GET /api/v1/tasks/{task_id}
```

```json
{
  "task_id": "task_review_001",
  "task_type": "screen_and_review",
  "status": "running",
  "progress": 45,
  "current_node": "extract",
  "retry_count": 0,
  "failure": null,
  "result_ref": null,
  "created_at": "2026-09-16T08:30:00Z",
  "updated_at": "2026-09-16T08:31:12Z"
}
```

### 4.2 SSE 事件

```http
GET /api/v1/tasks/{task_id}/events
Accept: text/event-stream
```

每条事件的 `data` 是 JSON：

```json
{
  "event_id": "evt_009",
  "task_id": "task_review_001",
  "sequence": 9,
  "type": "node.completed",
  "node": "extract",
  "progress": 45,
  "message": "已完成关键字段抽取",
  "created_at": "2026-09-16T08:31:12Z",
  "data": {"field_count": 8}
}
```

允许的事件类型：`task.queued`、`task.recovered`、`task.started`、`node.started`、`node.completed`、
`node.retrying`、`node.failed`、`human_review.required`、`task.succeeded`、`task.failed`。

前端按 `sequence` 去重；断线后使用 `Last-Event-ID` 或重新查询任务状态恢复，不依赖事件一定不丢失。

## 5. 多文档筛选 API

### 5.1 创建筛选任务

```http
POST /api/v1/documents/screen
```

请求：

```json
{
  "document_ids": ["doc_001", "doc_002"],
  "query": "金额超过100万元、期限超过一年且风险较高",
  "conditions": {
    "amount": {"field": "amount", "operator": "gt", "value": 1000000},
    "duration_days": {"field": "duration_days", "operator": "gt", "value": 365},
    "risk": "high"
  },
  "deep_analysis": true
}
```

当前版本还没有 Query Analyzer。`conditions` 至少要包含一个明确条件；只传 `query`
会返回 `422 SCREENING_CONDITIONS_REQUIRED`，不会把所有文档误判为命中。
`deep_analysis=true` 会在筛选完成后为每份命中文档创建独立 Agent 审阅任务，结果项返回
`review_id` 和 `review_task_id`；未命中文档不启动审阅。

成功返回 `202 Accepted`：

```json
{
  "task_id": "task_screen_001",
  "status": "queued",
  "query": "金额超过100万元、期限超过一年且风险较高",
  "conditions": {"...": "..."},
  "document_count": 2
}
```

### 5.2 查询筛选结果

```http
GET /api/v1/tasks/{task_id}/screening-result
```

```json
{
  "task_id": "task_screen_001",
  "status": "succeeded",
  "total": 2,
  "matched": 1,
  "items": [
    {
      "document_id": "doc_001",
      "matched": true,
      "matched_conditions": ["amount", "duration_days", "risk"],
      "missing_fields": [],
      "facts": {"amount": 2300000, "duration_days": 730, "risk": "high"},
      "review_id": "review_001",
      "review_task_id": "task_review_001"
    }
  ]
}
```

文档详情和筛选结果均可返回 `facts.payment_schedule`。每项记录原文 `quote`、起算条件
`trigger`、期限数值 `value` 和原始单位 `unit`。分期或尚需确认的条款分别标记
`installment` 或 `requires_review`。只有单一、明确且可直接按日比较的付款期限才填
`facts.payment_days`。合同金额使用明确的总价，金额冲突或无依据时为 null。

## 6. 问答 API

```http
POST /api/v1/chat/sessions
POST /api/v1/chat/{session_id}/ask
GET  /api/v1/chat/{session_id}/messages
```

请求必须指定 `document_ids` 或 `version_ids`，不能默认搜索所有文档：

```json
{
  "question": "付款条件是什么？",
  "document_ids": ["doc_001"],
  "top_k": 5
}
```

回答：

```json
{
  "answer": "根据原文：验收合格后30日内付款。 [cite_001]",
  "status": "answered",
  "evidence_status": "supported",
  "answer_type": "quoted_evidence",
  "needs_confirmation": false,
  "citations": [
    {
      "citation_id": "cite_001",
      "document_id": "doc_001",
      "version_id": "ver_001",
      "page": 12,
      "section": "付款条款",
      "quote": "验收合格后30日内付款。",
      "char_start": 1842,
      "char_end": 1854
    }
  ]
}
```

文档问答先核对检索片段的版本和原文位置，再由已配置的大模型选取能直接回答问题的原文摘录。服务端核对摘录及其引用，`answer_source` 标明答复来自 `llm` 或 `rules`。合同金额、付款期限等问题同时执行已有规则，制度问答采用专项规则。大模型异常或摘录未通过核验时，`model_status` 为 `unavailable` 或 `unverified`，返回规则核验结果。

| evidence_status | status | 结果 |
| --- | --- | --- |
| supported | answered | 返回可核验的原文摘录和支持该摘录的引用 |
| related_insufficient | insufficient_evidence | 找到候选但无法判断。答案为 null，相关引用仍可查看 |
| not_found | insufficient_evidence | 未找到可回放候选。答案为 null，引用为空 |

两种证据不足结果的 `needs_confirmation` 为 true，`reason` 以「无依据」开头。
未明确的数值或条件、缺少直接依据，以及无法核实的冲突都按证据不足处理。

## 7. 本地访问与资源归属

本地工作台使用 `AUTH_REQUIRED=false`，浏览器打开即进入工作台。匿名请求可访问 `owner_id` 为空的文档、任务、审阅和问答会话。

历史 API 客户端仍可通过有效的 Bearer 凭证访问自己名下的资源。启用 `AUTH_REQUIRED=true` 后，业务接口会要求有效凭证。现有资源继续沿用数据库记录的归属。

## 8. 审阅、人工确认与报告 API

```http
POST /api/v1/reviews
GET  /api/v1/reviews/{review_id}
GET  /api/v1/reviews/{review_id}/workflow
GET  /api/v1/reviews/{review_id}/findings
POST /api/v1/reviews/{review_id}/findings/{finding_id}/decision
POST /api/v1/reviews/{review_id}/compare
POST /api/v1/reviews/{review_id}/supplement
GET  /api/v1/reviews/{review_id}/report?format=json|markdown|csv
```

风险项结构：

```json
{
  "finding_id": "finding_001",
  "document_id": "doc_001",
  "version_id": "ver_001",
  "severity": "high",
  "rule_id": "liability_cap",
  "rule_version": "2026-09-01",
  "title": "责任上限缺失",
  "rule_hit": true,
  "explanation": "条款未发现明确的责任上限。",
  "recommendation": "要求补充责任上限并由法务确认例外情形。",
  "citations": [{"citation_id": "cite_001", "document_id": "doc_001", "version_id": "ver_001", "page": 2, "section": "责任条款", "quote": "原文片段", "char_start": 30, "char_end": 34}],
  "review_status": "needs_review",
  "review_note": null
}
```

人工决策请求：

```json
{
  "decision": "approved",
  "note": "接受该风险，采购负责人已确认。",
  "expected_version": 2
}
```

`expected_version` 不一致时返回 `409 REVIEW_CONFLICT`，前端必须重新拉取后再提交。

审阅创建后返回 `review_id` 和 `task_id`。任务经过 retrieve → extract → risk → verify → report；
`GET /workflow` 返回节点状态、核验结果和结构化引用，`GET /findings` 仅返回验证通过的风险项。
有待人工处理的风险时，任务状态为 `waiting_human`；所有风险项完成决定后为 `succeeded`。
报告支持 JSON、Markdown 和 CSV。版本比较只允许审阅范围内、当前身份拥有的版本。
当前 Agent 使用确定性抽取与规则，第三方 LLM 解释器尚未接入。

Review、Task 与初始 `task.queued` 事件在同一数据库事务中创建；事务提交后才投递后台 runner。
应用启动时会重新投递仍为 `queued` 的持久任务并写入 `task.recovered` 事件。`running` 任务不自动
重跑，因为它可能已经调用模型或写入部分结果；恢复运行中任务需要后续的 checkpoint 与租约机制。

### 8.1 补充原文并重新核验

提交 `expected_version`（取自审阅或 workflow）、`version_id`、`page`、`quote` 和 `note`。
接口只接受当前审阅范围内能在指定页唯一回放的原文。服务端会补足摘录所在的完整条款，
OCR 页需要用户对照原件提交完整条款。无法核对摘录时返回 `422 EVIDENCE_UNVERIFIED`。
证据不足且没有已发布报告的审阅可以提交补证。成功后原审阅 ID 继续使用，
旧任务保留节点快照和补证交接事件，响应中的新 `task_id` 用于轮询重新核验。
重复提交旧版本返回 `409 REVIEW_CONFLICT`。报告仅包含核验后认可的补证。

检索节点按意图保留多个候选，再补取同一章节的相邻分块和明确引用的编号。
节点 `output.issues` 区分 `not_retrieved`、`parse_incomplete`、`ocr_unconfirmed`、
`reference_unresolved`、`evidence_conflict` 和 `evidence_unverified`。
`retrieval_coverage` 表示各意图的取证情况。文本条款可能返回多段原文，
每段都要能通过引用回放。

## 9. Agent 节点接口

Agent 节点不直接接收 HTTP Request，也不返回自然语言自由格式。节点读取并更新
`backend/app/agents/state.py` 中的 `TaskState`：

```python
state.task_id               # 任务 ID
state.task_type             # review / qa / compare / screen_and_review
state.user_id               # 文档归属
state.document_ids          # 显式文档范围
state.version_ids           # 显式版本范围
state.evidence              # 结构化 Citation，不保存完整合同
state.extracted_fields      # 每个文档版本的字段和状态
state.risks                 # 待人工确认的规则命中
state.node_results          # 各节点执行结果
```

统一节点结果：

```json
{
  "node": "verify",
  "status": "succeeded|waiting_human|failed",
  "output": {},
  "error": null,
  "attempts": 1
}
```

节点职责：

| 节点 | 输入 | 输出 |
|---|---|---|
| Parser | 已解析文档结构 | 页面和质量告警；当前上传链负责实际解析 |
| Classifier | 文档结构 | 后续增加文档类型和置信度 |
| Extractor | 相关 Chunk | 十类合同字段、字段状态和 Citation |
| Query Analyzer | 用户筛选语句 | 后续增加；当前必须传结构化 `conditions` |
| Filter | 字段和条件 | 命中文档、缺失字段 |
| Retriever | 文档范围和问题 | Chunk、分数、Citation 原料 |
| Risk/Review | 条款、规则和证据 | `RiskFinding` |
| Comparator | 两个已索引版本 | Diff、变更条目和双侧 Citation |
| Verification | 结构化结论和 Citation | 已验证或待确认结果 |
| Report | 已验证结果 | JSON/Markdown/CSV 报告 |

节点不得保存完整思维链。当前任务事件记录节点、进度、重试和脱敏摘要；模型版本、Token 和费用统计需在模型接入后增加。

## 10. 前端 TypeScript 映射

前端类型应与后端 Schema 一一对应，禁止使用 `any`：

```ts
export type TaskStatus =
  | "queued" | "running" | "waiting_human"
  | "succeeded" | "failed" | "cancelled";

export interface TaskSummary {
  task_id: string;
  task_type: string;
  status: TaskStatus;
  progress: number;
  current_node: string | null;
  retry_count: number;
  failure: { code: string; message: string } | null;
  result_ref: string | null;
  created_at: string;
  updated_at: string;
}

export interface Citation {
  citation_id: string;
  document_id: string;
  version_id: string;
  page: number | null;
  section: string | null;
  quote: string;
  char_start: number | null;
  char_end: number | null;
}
```

`shared/services/api.ts` 统一处理 Base URL、超时、错误解析、上传、轮询和 SSE；页面组件只调用
类型化方法，不直接拼接 URL 或解析后端原始错误。

## 11. 实现顺序和兼容规则

1. 先实现文档上传、任务查询和 Citation 类型。
2. 再实现筛选请求、筛选结果和审阅风险项。
3. 最后实现问答流式事件和人工审核冲突处理。
4. 后端先返回完整字段，前端未知字段必须忽略，不能因新增字段崩溃。
5. 对于尚未实现的接口，可以返回统一的 `501 NOT_IMPLEMENTED`，不要返回结构不稳定的临时 JSON。

## 12. 当前实现状态

### 制度版本确认与问答（独立场景）

```http
PUT /api/v1/policies/versions/{version_id}/metadata
POST /api/v1/policies/ask
```

`PUT` 请求包含 `policy_family_id`、`issuer`、`org_scope`、`effective_from`、可空的
`effective_to` 和 `status`（`draft|active|retired`）。日期为 ISO 日期；`effective_to`
为排他上界。该操作必须属于当前用户已上传的 `policy` 文档版本。

`POST` 请求包含显式 `document_ids`、`org_scope`、`as_of_date`、`question` 和可选
`top_k`。服务端先验证归属及文档类型，再筛选已索引、已确认生效的版本。没有适用版本时
返回 `insufficient_evidence`；同一制度系列同时适用多个版本时返回
`409 POLICY_VERSION_CONFLICT`。成功结果包含 `answer`、`citations` 和
`policy_versions`，问答状态与文档问答一致。

### 招标要求与投标证据对齐

```http
POST /api/v1/tenders/check
GET /api/v1/tenders/versions/{version_id}/requirements
```

请求体包含 `tender_version_id`、`bid_version_id`、1–20 条
`requirement_queries`，以及可选的 `top_k`（1–5）。两个版本必须分别属于当前用户的
已索引 `tender` 与 `bid` 文档。每条结果独立返回 `tender_citations`、
`bid_citations` 和 `status`：`requirement_unverified`、`bid_evidence_missing` 或
`needs_review`。这些状态表示证据检索情况；接口始终返回
`needs_confirmation: true`，不直接断言投标合规。

`GET` 要求已索引且属于当前用户的招标版本，从原文中提取最多 50 条带引用的要求句。
每条仍是 `needs_review` 候选；系统不会把关键词匹配当成正式招标要求。

### 证据不足的人工结案

```http
POST /api/v1/reviews/{review_id}/close-unresolved
```

请求体为 `note` 和 `expected_version`。仅当审阅处于 `needs_review` 且没有待处理
风险项时可使用。服务端以版本号乐观锁在同一事务写入人工备注，将审阅置为
`closed_unresolved`、任务置为 `cancelled`，不把证据不足伪装成审阅成功。

## 13. 跨文档核对 API

```http
POST /api/v1/document-checks/candidates
POST /api/v1/document-checks
GET /api/v1/document-checks?document_id=doc_123
GET /api/v1/document-checks/{check_id}
POST /api/v1/document-checks/{check_id}/decision
GET /api/v1/document-checks/{check_id}/report
```

- 两侧都使用调用者可访问且已索引的不同版本。`candidates` 接收 `left_version_id`、`right_version_id`、`query`，返回 `left` 和 `right` 两侧可回放引用。
- 创建请求接收两个版本 ID、`mode`、`item`，支持 `Idempotency-Key`。`clause_text` 适用于全部文档类型，可指定两侧 `{ "page": 1, "quote": "…" }`。服务端验证新旧版本、页码、字符范围和摘录，比较空白归一后的文字。该结果描述摘录字面差异，业务含义由人工确认。
- `procurement_total` 以合同为左侧，以带明确中标或成交金额的材料为右侧。要求项目编号、标包、供应商及含税口径可核对。在这些条件成立时，按人民币总价比较。未确认 OCR 或无法回放的原文不产生自动结论。
- 自动结果为 `match`、`difference`、`basis_unconfirmed` 或 `insufficient_evidence`，含 `reason`、`rule_version` 和双侧版本及引用快照。提供了错误的页码或摘录时返回 `422 CHECK_EVIDENCE_UNVERIFIED`。
- `decision` 接收 `decision`（`confirmed` / `returned` / `needs_material`）、`note`、`expected_version`。历次意见追加保存，版本冲突返回 `409 CHECK_VERSION_CONFLICT`。
- 列表按文档显示最近 20 条核对，详情和 JSON 报告都包含最初的自动结论和历次人工意见。补充材料或换版后可创建新一轮核对。

## 14. 文档分析与标注 API

```http
GET /api/v1/documents/{document_id}/versions/{version_id}/analysis
POST /api/v1/documents/{document_id}/versions/{version_id}/analysis
POST /api/v1/documents/{document_id}/versions/{version_id}/paper-brief
GET /api/v1/documents/{document_id}/versions/{version_id}/annotated
```

- 接口以已完成解析的文档版本为范围，`parsed` 或 `indexed` 时可用。无法访问的版本返回 `404 VERSION_NOT_FOUND`，解析未完成时返回 `409 DOCUMENT_NOT_PARSED`。工作台在索引完成后启用证据问答。
- `analysis` 返回 `archive`、带原文引用的 `summary`、`annotations`、`annotation_total` 和 `coverage`。标注类型为关键数据 `important` 和待核查的问题 `gap`。`coverage` 列出 OCR 和未读到正文的页。引用号误配和缺少局部论据是提示人工核查的线索。
- `POST analysis` 单次使用已配置模型处理最多 120 个含定量数据候选的原文片段、12,000 字符。重复调用会接着处理同一版本尚未覆盖的片段。仅保存与已定位候选的原文范围一致的建议，模型注解带 `origin: "llm"`。没有候选时返回 `409 MODEL_ANNOTATION_NO_TEXT`。
- `POST analysis` 返回与 `GET analysis` 相同的结构。`model_review` 报告累计已处理字符数 `analyzed_chars`、可处理正文字符数 `available_chars`、通过位置核验的建议数 `accepted`、过滤的候选数 `discarded`，以及是否还有正文待处理 `has_more`。模型不可用时返回错误，已保存的结果仍可查询。
- 关键数据规则可匹配有指标名称的正文数值和已定位结果表中的数值。关键数据和论据核查各有独立的展示上限，`annotation_total` 表示截取前的候选数。
- 科研论文的 `important` 标注显示为「实验数据」，覆盖可定位的主实验、对照与消融结果，以及影响解读的实验样本量、统计检验或置信区间。
- 科研论文返回 `paper_brief`，按 `objective`、`method`、`data`、`result` 和 `limitations` 提供研究目的、方法、数据与样本、主要结果和作者自述局限。字段值为可回放的原文引用，证据缺失时对应字段为 `null`。
- 打开论文速读时调用 `POST paper-brief`，由大模型从不同章节的原文中选择以上五类证据，最多使用 12,000 字。`model_status: "used"` 返回核验通过的 `paper_brief`，缓存按论文版本、解析内容和模型配置复用。`not_configured`、`unavailable` 或 `no_evidence` 时 `paper_brief` 为 `null`，页面展示 `GET analysis` 的规则摘录。
- `GET analysis` 和 `GET annotated` 复用同一版本中与当前数据候选精确匹配的已保存建议。PDF、DOCX 和 HTML 副本可包含模型注解。
- `annotated` 返回标注副本。PDF 和 Word 用蓝色标记关键数据，并附可定位的批注。Markdown/TXT 提供关键数据和论据核查的 HTML 视图。`X-DocPilot-Annotations` 是实际写入的标注数，源位置无法可靠映射的候选在分析结果中查看。

## 15. 多文献对照 API

```http
POST /api/v1/research/compare
```

请求包含 `version_ids`（2 至 6 篇不同科研论文的已解析版本）和可选的 `question`（1 至 500 字符的研究问题）。只传版本时直接对照论文速读的五项证据，`question` 和 `evidence.question` 返回 `null`。填写问题时，所选版本需要已索引，`evidence.question` 返回每篇论文与问题相关的原文。`papers` 按传入顺序返回文档 ID、版本 ID、标题和 `evidence`，证据格的值为原文引用或 `null`。不存在或无法访问的版本返回 `404`，论文类型或处理状态不符合条件时返回 `409`。

## 16. 多文档对比 Agent

```http
POST /api/v1/research/compare-agent
```

```json
{"version_ids":["ver_a","ver_b"],"profile":"auto","question":"研究使用了哪些数据集？","use_model":false}
```

`version_ids` 必填，选择 2 至 6 份不同文档的具体版本。`profile` 可选 `auto`、`research`、`contract` 或 `general`。有 `question` 时，该问题须为 1 至 500 字符的非空文本，所选版本须已索引。省略问题时只需已解析。`use_model` 默认关闭，开启后允许将问题和匹配的摘录交给配置的大模型归纳。

`documents` 按请求顺序返回文档、版本、逐维度 `evidence`、处理步骤、耗时和警告。`rows` 返回各维度的原文分组、缺项、摘要与可选的数值摘录。`notes` 中每条模型解读的 `refs` 至少指向同一维度的两份文档。所有数组索引从 0 开始。模型不可用时仍返回原文矩阵和 `model_status`。无法访问的版本返回 404，状态未就绪返回 409，参数或版本组合无效返回 422。

The local backend implements the document, task, screening, chat, review, policy and tender
paths described above. These paths return persisted results when the service
starts with its lifespan (`uvicorn app.main:app`).

The bounded Agent workflow is connected to the existing review HTTP API.
`POST /reviews` creates a task, `/reviews/{review_id}/workflow` returns the
persisted node snapshot, and `/reviews/{review_id}/findings` returns verified
risks. Screening can create child review tasks for matched documents. Optional
model assistance appears only as `model_assistance` drafts in the verified
report; it does not change a Playbook hit or severity. Natural-language
condition parsing and real Chinese business-quality acceptance remain later work.

## 17. 文档任务助手

```http
POST /api/v1/assistant/runs
GET /api/v1/assistant/runs/{key}
POST /api/v1/assistant/runs/{key}/resume
GET /api/v1/assistant/runs/{key}/report.xlsx
```

提交 1 至 6 份不同已索引文档的 `version_ids` 和最长 500 字符的 `goal`。`online`、`pause_after_plan` 默认为 false。`previous` 为同一用户、相同版本序列的已完成任务标识。创建与继续以 SSE 返回 started、progress 和 completed、paused 或 failed。查询返回任务状态、暂停或失败前保存的步骤以及已完成的结果。版本失效或范围变化需重新创建任务。未完成任务无法导出 Excel。

执行过程包含 plan、decision、execute、reflect、replan、verify。每条 trace 可包含 tasks 快照，其中 documents 是从 1 开始的勾选序号，depends_on 是前置任务 ID 数组，status 可取 pending、running、retry、done、blocked。报告的 evidence.document、changes.base 及 changes.target 仍使用从 0 开始的文档下标。

completed 事件表示流程结束。report.complete 为 false 时仍可导出部分结果，请检查 tasks 和 warnings。report.replans 记录重规划次数，rounds 为模型请求次数，calls 为工具请求次数。启用 online 后先调用模型生成计划，pause_after_plan 在计划生成后暂停，尚未执行工具。

## 18. 智能助手

第 17 节接口传入 `mode: "auto"` 启用 [Supervisor](workspace_supervisor.md#api)。省略 `mode` 或传入 `"task"` 时继续运行原任务流程。在线模式的分流和规划都可能发起模型请求。暂停时还没有执行检索或统计。

- `report.supervisor.route` 记录 `qa`、`task`、`hybrid` 或 `blocked`，分别表示证据问答、任务分析、混合请求或范围受限。
- `report.question_result` 包含问答步骤和候选片段。`report.evidence` 保存可复核的依据。
- `completed` 表示流程已结束。`report.complete` 为假时，请一并检查 `warnings` 和各子任务，避免将部分结果视为完整结论。
