# DocPilot · 多文档问答与分析 Agent

上传 PDF、DOCX、Markdown 或 TXT，在同一次请求里查原文、对比多份材料、统计表格。DocPilot 会展示执行步骤和引文位置，方便逐项复核。遇到缺失的证据，会保留已核验的结果，并说明哪些问题还没解决。

[运行示例](#运行示例) · [Windows 一键启动](#windows-一键启动) · [工作流程](#工作流程) · [评测结果](#评测结果) · [API](docs/workspace_supervisor.md#api)

## 运行示例

> 查询服务期限，并统计表格「金额」合计

将 [设备维护合同节选](docs/supervisor_demo.md) 上传到工作台，等待索引完成，打开「智能助手」并勾选该文档。保持本地模式，输入上面的问题，即可验证两类结果。

| 用户要查什么 | 助手如何处理 | 可核对的结果 |
| --- | --- | --- |
| 服务期限 | 查找条款，回查原文位置 | 「服务期限：三年。」 |
| 金额合计 | 读取表格的金额列，执行数值求和 | 设备巡检 120 + 配件更换 30 = **150** |

还可以用仓库内的虚构样例测试独立问答、分组统计和跨文档对比。以下示例均可在无模型密钥的环境运行。

| 上传并选中 | 输入 | 预期结果 |
| --- | --- | --- |
| [合同节选](docs/supervisor_demo.md) | 服务期限是多久？ | 三年，附原文位置 |
| [项目开支](docs/assistant_demo.md) | 按类别分组，汇总「金额」 | 设备 1051，人工 800 |
| [论文 A](docs/comparison_demo_A.md) 和 [论文 B](docs/comparison_demo_B.md)，按 A、B 的顺序勾选 | 对比两篇论文的准确率，计算提高多少个百分点 | 86.4% → 91.2%，提高 **4.8 个百分点** |

## Windows 一键启动

以下命令使用 Python 3.12 和 Node.js 24。在 PowerShell 中首次安装依赖后，后续可直接双击 [start-docpilot.cmd](start-docpilot.cmd)。

```powershell
git clone https://github.com/zhanhjie12/docpilot.git
cd docpilot
py -3.12 -m venv backend\.venv
.\backend\.venv\Scripts\python.exe -m pip install -e "./backend[parsing,dev,mcp]"
npm.cmd --prefix frontend ci
.\start-docpilot.cmd
```

启动后打开 [工作台](http://127.0.0.1:5173) 或 [FastAPI 接口文档](http://127.0.0.1:8000/docs)。可加 `--no-browser` 跳过自动打开页面，按 `Ctrl+C` 停止服务。

### 选择模型和检索方式

无 `.env` 时默认使用本地规则和词法检索。规则问答适用于部分结构明确的条款，开放式问题可能只返回待核对片段。按需在项目根目录创建 `.env`，修改后重启服务。

| 目标 | 配置方法 |
| --- | --- |
| 启用在线规划、分项问答和评估 | 设置 `LLM_PROVIDER=openai_compatible`、`LLM_BASE_URL`、`LLM_MODEL` 和 `LLM_API_KEY`。按服务选择 `LLM_WIRE_API=chat_completions` 或 `responses`，再在智能助手中勾选「使用在线模型分流、问答与评估」 |
| 增加本地向量召回 | 在虚拟环境安装 `./backend[embedding-local]`，设置 `EMBEDDING_PROVIDER=local`。默认使用 `BAAI/bge-small-zh-v1.5`，模型准备好后对已有文档重新索引 |
| 增加本地重排 | 安装 `./backend[rerank-local]` 并设置 `RERANK_MODEL`。检索候选将交给 Cross-Encoder 重排 |

**数据边界**　默认匿名访问者共用身份，建议只在本机使用。启用在线模型后，问题、文档名、相关摘录、近期上下文和部分工具结果可能发送给模型服务。即使选择「生成计划后暂停」，分流与规划也可能已发出请求。密钥只保存在本地。详见 [配置示例](.env.example) 和 [后端说明](backend/README.md)。

## 工作流程

```mermaid
flowchart TD
    A["用户请求 + 1 至 6 份已索引文档"] --> S["Supervisor 校验范围并分流"]
    S -->|问答| Q["检索原文 · 核验引文"]
    S -->|分析| P["规划任务 · 校验 DAG"]
    S -->|混合| P
    P -->|混合任务先查原文| Q
    Q -->|混合任务传递核验结果| D["根据已有结果选择工具"]
    P -->|独立分析| D
    D --> T["按依赖并行调用工具"]
    T --> R["评估结果"]
    R -->|需补充且有剩余预算| L["调整未完成的任务"]
    L --> D
    Q -->|独立问答| O["汇总结果、依据和未完成项"]
    R -->|完成或预算耗尽| O
```

- **分流**　[Supervisor](backend/app/agents/workspace_supervisor.py) 在原始分句上决定问答与分析的范围。模型返回分句编号，服务端校验后从原请求还原目标。分流无效时退回本地规则。
- **证据问答**　[问答流程](backend/app/agents/qa.py) 可用 RRF 融合词法和向量检索。在线模式最多拆出 4 个问题，按文档版本和字符区间回查引文，再对缺失项补检一轮。冲突或缺项会影响完成状态。
- **任务调度**　[规划器](backend/app/agents/task_planning.py) 将依赖组织成有向无环图（DAG）。例如，比较两篇论文后才能算差值，独立的表格统计可以先执行。[执行器](backend/app/agents/workbench.py) 每轮并行处理最多 3 个就绪任务。外层上限为 8 项任务、12 次工具调用和 2 次重规划，问答另计检索预算。
- **工具与恢复**　在线模式按 ReAct 流程结合中间结果选择工具，检查结果后决定是否调整计划。[统计工具](backend/app/agents/analysis_tables.py) 用 pandas、DuckDB 和 Decimal 计算。FastAPI 通过 SSE 推送步骤，LangGraph 与 SQLite 保存检查点，支持暂停、恢复和导出报告。

前端使用 React、TypeScript 和 Vite。`POST /api/v1/assistant/runs` 传 `mode: "auto"` 启用统一分流。收到 `completed` 事件后仍需检查 `report.complete`，以区分全部完成与部分完成。详见 [接口与示例](docs/workspace_supervisor.md) 和 [功能清单](docs/technology_and_features.md)。

## 评测结果

对独立证据问答接口做了两次配对测试。加入复合问题拆解、逐项引文核验和缺项补检后，RGB 中文信息整合场景中，作答且引文覆盖全部标准关键词的题数从 **8/30 增至 16/30**。

| RGB 中文抽样场景 | 调整前 | 调整后 |
| --- | ---: | ---: |
| 全部材料相关 | 27/30 | 27/30 |
| 60% 干扰材料 | 28/30 | 28/30 |
| 全干扰，要求拒答 | 30/30 | 30/30 |
| 信息整合 | 8/30 | 16/30 |
| 共 120 组输入 | 93/120 | 101/120 |

全干扰组中有 2 次拒答带核验异常标记。关键词命中不能验证所有语义与统计口径，这组数据仅衡量问答子流程。详见 [样本、计分与复测命令](evals/reports/rgb_qa_paired.md)、[助手决策回归](evals/reports/assistant_decisions_retest.md) 与 [统一分流验证](docs/workspace_supervisor.md#验证)。

### 本地验证

```powershell
.\backend\.venv\Scripts\python.exe -m pytest backend/tests/test_workspace_supervisor.py -q
.\backend\.venv\Scripts\python.exe -m pytest backend/tests -q
npm.cmd --prefix frontend run build
```

## 适用范围

统计依赖已解析的表格，百分点差值要求两份材料中的指标与样本口径可比。扫描件应先做 OCR。阅读合同时请打开原文复核关键条款，尤其留意例外条件、时间范围和单位。

- [多文档对比](docs/document_comparison.md) 包含论文、合同和通用文档的对照方法。
- [问答与 MCP](docs/qa_agent.md) 介绍本地只读工具和引文定位。
- [检索评测](evals/README.md) 介绍数据准备、候选召回与重排实验。
