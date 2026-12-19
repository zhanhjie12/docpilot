# DocPilot 证据问答

## 用一份样例检查升级

在 Windows 项目根目录运行 `start-docpilot.cmd`，上传 [虚构采购样例](qa_demo.txt)。等到索引完成后，打开「证据问答」。已经在运行的旧服务需要重启，网页需要刷新。

| 操作 | 可核对的结果 |
| --- | --- |
| 输入「付款条件是什么？」 | 引文包含连续两句，分别说明验收情况和付款时限。 |
| 点击「回看上次回答的原文」 | 再次核对同一版本并返回相同引文。 |
| 输入「迟延付款违约金如何计算？」 | 可找到包含“逾期付款”和每日费率的原句。 |
| 输入「质保金何时退还？」 | 文档没有这一条。展开「查看问答过程」可以看到改写补检和最终拒答。 |

## 问答流程

[聊天接口](../backend/app/api/routes/chat.py)校验用户和会话范围，再把文档、版本和已配置的检索服务传给 [LangGraph](../backend/app/agents/qa.py)。客户端仍使用原有的会话和提问接口。

1. 首次检索沿用项目配置的词法、向量与重排策略。服务端按用户、版本和字符区间回放候选，过滤 OCR 页。
2. 合同金额等受保护问题沿用确定性校验。[跨句匹配](../backend/app/agents/passages.py)支持部分付款条件、服务期、违约金和质保金问法。只合并同版同页连续或重叠的证据，按单元格分隔表格。识别到冲突时保留候选供人工核对。
3. 默认 `mock` 模式支持规则匹配和有限的同义词补检。配置 [OpenAI 兼容模型](../backend/README.md#模型中转站) 后，开放问题可由模型通过结构化 JSON 选择补检、读取邻文、作答或放弃。服务端校验动作和参数，不接受模型指定的文档、文件路径或 SQL。规划失败时尝试核验已有候选。
4. 一次提问最多执行 3 次检索类动作，包括首次检索、一次本地词法改写检索、一次同页邻文查询，最多保留 8 个候选。模型最多参与两次动作选择和一次摘录。开启外部模型会将问题及候选片段发送到已配置的服务，请按文档授权选择运行方式。
5. 模型摘录必须在指定候选中唯一、连续、逐字出现。原文可回放只能证明引文存在，语义适用性仍需核对。服务端成对保存问答，并在 `agent_trace` 中记录动作、耗时和处理结果。工具计数不包含模型调用。旧库首次启动自动为 `chat_messages` 增加同名列。
6. 同一标签页按文档及版本保存会话标识。追问支持回看紧邻的上次成功回答依据。若上一轮拒答、原文变动或范围不符则返回无依据。此功能不提供任意多轮推理或任务中断续跑。

## 可选只读 MCP 工具

在项目根目录使用现有虚拟环境。首次搭建时安装依赖。仅网页问答可省略 `mcp`。

```powershell
.\backend\.venv\Scripts\python.exe -m pip install -e "./backend[dev,parsing,mcp]"
Set-Location backend
.\.venv\Scripts\python.exe -m app.mcp_server --file ..\docs\qa_demo.txt
```

该进程等待 MCP 客户端通过 stdio 连接。客户端配置使用虚拟环境 Python 的绝对路径、以 `backend` 为工作目录，并传入上面的模块和文件参数。使用可信的本地 TXT、Markdown、DOCX 或 PDF，文件上限 25 MB。进程启动时读取一份文档，不访问网页会话数据库。重新选择文件需要重启进程。

| 工具 | 作用 |
| --- | --- |
| `search_document(query, limit)` | 从指定文档的原生文本检索，默认返回 3 条。 |
| `read_neighbors(citation_id)` | 用检索返回的片段 ID 读取同页相邻片段。 |
| `verify_quote(citation_id, quote)` | 在检索片段中唯一定位摘录并核对全文偏移。 |
| `table_statistics(column)` | 对指定数值列计算统计量，留空时处理所有可用数值列。 |

## 本地开发集结果

使用同一份标注及项目原有评分脚本，计入 9 份采购合同、30 个问题。另有 1 份诊断文档未计分。没有调用在线大模型，向量和重排均关闭。这组样本参与了规则调试，标注待人工复核，不能据此推断其他文档的正确率或模型规划效果。见[对照数据和未答题号](qa_agent_metrics.json)。

| 指标 | 升级前 | 升级后 |
| --- | ---: | ---: |
| 有依据题答对 | 7/21 | 16/21 |
| 有依据却拒答 | 14 | 5 |
| 无依据题正确拒答 | 9/9 | 9/9 |
| 引文按坐标回放成功，含拒答候选 | 70/70 | 74/74 |
| 单轮问答 P50 | 31.83 ms | 30.80 ms |
| 单轮问答 P95 | 36.59 ms | 66.65 ms |

剩余 4 道合同金额题未命中标注依据，1 道付款计划题命中但未能确认答案。补检增加了部分请求的耗时，单轮小样本时延也受机器负载影响。

## 复测

从项目根目录运行。最后一条命令依赖本机已有的原始合同、标注及 OCR 数据。评测报告只汇总指标，不附采购原件。

```powershell
.\backend\.venv\Scripts\python.exe -m pytest -q backend/tests
.\backend\.venv\Scripts\python.exe -m pytest -q evals/tests
npm.cmd --prefix frontend run build
.\backend\.venv\Scripts\python.exe evals/scripts/evaluate_zh_contract_e2e.py --device lexical --labels evals/processed/zh_procurement_e2e_v1/annotations.json --ocr-dir backend/data/ocr --output evals/processed/zh_procurement_e2e_v1/qa-local.json
```
