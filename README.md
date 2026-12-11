# DocPilot：通用文档分析与标注工作台

> 上传论文或其他文档，按内容自动归档，查看带原文引用的摘要和待核查问题，并下载标注副本。

## 项目目标

默认入口面向论文与其他通用文档。支持 PDF、DOCX、UTF-8 Markdown 和 TXT，按文档内容自动分组，展示研究背景、方法、结果和结论等可定位原文。系统用本地规则标记关键数据和待核查的引用或论据。PDF 和 DOCX 下载同格式标注副本，Markdown 和 TXT 下载 HTML 原文标注视图。摘要与论据核查线索也可以单独下载为 Markdown 报告。

解析完成后即可查看摘要、打开原文和下载标注副本。点摘要或标注项里的「在原文中查看」直接定位到正文。PDF 可以切换到标注后的原页版式。证据问答在索引完成后启用。

启用大模型后，打开「论文速读」会从已解析的章节中提取研究目的、方法、样本、结果和局限，按文档版本缓存通过核验的原文引文。提交「证据问答」会让模型从检索并回查过的文档片段中选择答案证据，两处结果均可回到原文核对。

配置大模型后，可以在「文档分析」点击「AI 注解数据」。模型接收含已定位数据的正文片段，解释指标、统计口径或业务含义。与候选位置精确一致的建议按文档版本保存，供页面和标注副本复用。

上传时选择业务用途，可使用合同审阅、招投标对齐和制度分析等专项模块。论文论据提示依赖原文结构和局部线索，适合用来定位人工复核的位置。 [产品需求](docs/product_requirements.md)

项目形态是浏览器 Web 应用：`frontend/` 提供网页界面，`backend/app/` 提供 FastAPI
接口；其中 `app` 是 Python 包名，不是移动端应用。

```text
上传 PDF / DOCX / Markdown / TXT
  -> 统一文档结构、来源坐标和自动归档
  -> 建立索引
  -> 提取摘要并标记关键数据与待核查问题
  -> 对照指定版本原文，生成标注副本
```


## RAG 检索与可复现评测

| 环节 | 实现 |
| --- | --- |
| 文档入库 | [分块](backend/app/rag/chunker.py)优先沿自然边界切分，保留重叠、文档版本、页码和全局字符坐标。 |
| 召回与重排 | [检索入口](backend/app/rag/search.py)按文档范围加载候选，融合中文词法与向量召回，可选 Cross-Encoder 重排。向量和重排异常有独立降级路径。 |
| 证据问答 | [问答服务](backend/app/services/evidence_answer.py)限定模型从检索候选选取引文，逐字校验并在证据不足时返回无依据。 |

在仓库根目录运行离线词法基线，无需 LLM API 密钥或预下载的向量模型。

~~~powershell
python -m pip install -e "./backend[dev]"
python evals/scripts/run_zh_retrieval_smoke.py --lexical-only --output data/generated/lexical-smoke.json
~~~

已缓存中文 Embedding 模型时，去掉 --lexical-only 可比较词法、向量与 RRF。用 --min-vector-score 比较召回阈值，用 --rerank-model 加入本地 Cross-Encoder 对照。报告含数据哈希、指标、每题候选和 Top 5 漏召标签。小型合成条款集用来检查检索行为，真实合同的引用覆盖和问答质量另行记录。见[评测说明](evals/README.md)。

## Windows 一键启动

双击 [`start-docpilot.cmd`](start-docpilot.cmd)，也可以在项目根目录运行 `./start-docpilot.cmd`。前后端就绪后会打开工作台 `http://127.0.0.1:5173`，接口文档位于 `http://127.0.0.1:8000/docs`。在启动窗口按 `Ctrl+C` 停止服务，若出现批处理确认提示，输入 `Y`。只启动服务时可传 `--no-browser`。

第一次启动前，在项目根目录安装依赖。以下命令使用 Python 3.12 和 Node.js 24。

```powershell
py -3.12 -m venv backend\.venv
.\backend\.venv\Scripts\python.exe -m pip install -e "./backend[parsing]"
npm.cmd --prefix frontend ci
```

后端读取现有 `.env`，按其中的配置选择数据库和模型。若配置了本地 Embedding 或 Rerank，按 [后端说明](backend/README.md) 安装对应的可选依赖。

## 目录说明

```text
docpilot/
├── backend/                 # Python + FastAPI 后端与 Agent 核心
├── frontend/                # React + TypeScript 前端骨架
├── infra/                   # Docker、反向代理与部署配置说明
├── docs/                    # 架构、开发链路与接口约定
├── evals/                   # 离线评测集、评测脚本与指标说明
└── data/samples/            # 脱敏或公开的样例文档；不得放真实敏感文件
```

后端与前端的详细目录边界、依赖方向和本次结构审查见
[`docs/architecture.md`](docs/architecture.md)。
产品范围、功能需求和评测基线见 [`docs/product_requirements.md`](docs/product_requirements.md)。
前后端与 Agent 的字段、状态和事件约定见 [`docs/api_contract.md`](docs/api_contract.md)。

## 推荐开发链路

1. **先完成单文档闭环**：`上传 -> PDF/DOCX 文本提取 -> SQLite 记录 -> 文档状态查询`。此阶段不接入 LLM。
2. **建立可追溯 RAG**：保留 `document_id`、文件名、页码、标题、字符区间、表格坐标等 Metadata；先做检索，再让 LLM 回答。
3. **加入结构化抽取**：用 Pydantic Schema 约束合同主体、金额、日期、付款节点、条款、待办等输出，失败时有限次重试和降级。
4. **实现确定性规则审阅**：把公司制度或审阅 Playbook 写成版本化规则；先由规则筛查，再让模型解释风险，避免所有判断都依赖提示词。
5. **再加 Agent 工作流**：先实现明确的状态机，再引入 Supervisor 路由 Parser、Retriever、Extractor、Comparison、Risk、Verifier 等专家。
6. **补前端、评测与部署**：展示解析进度、检索证据和任务轨迹；用固定评测集验证引用正确率、抽取准确率与耗时。

## MVP 边界

本地工作台使用 `AUTH_REQUIRED=false`，可访问匿名文档。通用摘要是可回放的原文摘录，OCR 页在当前分析中列为待核对。论文外部文献验证、Excel、组织级角色和实时协作留待后续版本。

## 项目亮点应如何落地

- **证据优先**：任何风险或回答都必须返回 `Citation`，无证据则明确拒答或标记待人工确认。
- **结构化而非纯聊天**：所有抽取、审阅和待办都有 Schema，可导出 JSON/CSV/Markdown。
- **跨文档能力**：当前比较合同 v1/v2；后续核对招标要求与投标响应、合同与制度的对应关系，并保留双侧原文证据。
- **可观测 Agent**：记录每个阶段的输入摘要、输出、耗时、模型、Token、错误和重试，不记录敏感原文。
- **人工兜底**：风险结论区分模型建议与已确认结果，支持审核后导出报告。

详细的阶段计划见 [docs/development_chain.md](docs/development_chain.md)。

基于当前项目状态的 10 个开发日高价值迭代计划见 [development_plan_10_days.md](development_plan_10_days.md)。

合同专项 Agent 的执行逻辑位于 `agents/graph.py`，模型辅助位于 `agents/model_assist.py`，规则位于 `playbooks/`。通用分析和标注位于 `services/`。
## 当前实现

`POST /api/v1/reviews` 已接入固定的 Agent 工作流：按审阅意图检索、十类合同字段抽取、
版本化 Playbook 风险规则、数据库原文引用核验和报告编排。任务及节点状态可通过
`/api/v1/tasks/{task_id}` 和 `/api/v1/reviews/{review_id}/workflow` 查看；风险项可人工批准或驳回。
批量筛选设置 `deep_analysis=true` 时，只为命中文档创建独立审阅任务。前端可打开审阅、
查看原文、处理风险并下载 JSON、Markdown 或 CSV 报告。
证据不足且没有风险项时，可填写人工备注，将审阅以“无法判断”结案；任务不会被记为审阅成功。
招标文件可提取带原文引用的要求候选，编辑后与投标文件逐项对齐候选证据。

`LLM_PROVIDER=openai_compatible` 可接第三方兼容中转站，支持 Chat Completions 与 Responses 两种协议。审阅模型只选择原文字段和证据，风险说明由规则提供。问答通过本地规则核对原文，依据不足时明确返回「无依据」。离线默认使用 `mock`，配置见 [后端说明](backend/README.md#模型中转站)。自然语言筛选解析、企业真实 Playbook 阈值校准和真实中文质量验收尚未完成。只传筛选 `query` 会返回明确错误，避免误判所有合同命中。
启动方法见 [backend/README.md](backend/README.md) 和 [frontend/README.md](frontend/README.md)。
