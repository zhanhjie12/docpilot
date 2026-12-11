# DocPilot 目录与依赖约定

## 当前结构

项目是浏览器 Web 应用。`backend/app/` 中的 `app` 是 Python 包名；FastAPI 提供 HTTP/SSE
接口，页面代码位于 `frontend/`。

通用工作台沿用 `ParsedDocument` 和 Citation。入库流程由 `document_parser.py` 按格式生成带位置的块，`document_analysis.py` 负责分类、摘要及论据核查线索，`document_annotation.py` 用对应版本的原件生成标注副本。专项合同审阅继续通过 `agents/` 编排和验证。

```text
backend/
├── app/
│   ├── api/                    # HTTP 路由与依赖注入
│   ├── agents/
│   │   ├── *_agent.py          # 检索、抽取、风险、验证和报告等节点
│   │   ├── model_assist.py     # 模型候选、提示词和结构校验
│   │   ├── graph.py            # 当前工作流装配入口
│   │   ├── state.py            # 可序列化任务状态
│   │   └── supervisor.py       # 固定计划和范围门禁
│   ├── core/                   # 配置、错误、日志和安全
│   ├── domain/                 # 文档模型和 API Schema
│   ├── infrastructure/
│   │   ├── llm/                # Mock、OpenAI Compatible 和未来 vLLM 适配
│   │   ├── providers.py        # Agent 使用的模型、Embedding 和 Reranker 协议
│   │   ├── database.py         # 当前 SQLite 适配器
│   │   ├── embedding.py        # Embedding 适配器
│   │   ├── storage.py          # 对象存储适配器
│   │   └── tasks.py            # 当前进程内任务执行器
│   ├── playbooks/              # 版本化合同风险规则
│   │   └── rules/              # YAML 等受审查规则文件
│   ├── rag/                    # 切块、检索、重排和 Citation
│   ├── repositories/           # 文档版本、解析结果和索引持久化
│   ├── screening/              # 多文档确定性筛选
│   └── services/               # 入库、通用分析、标注和专项服务
├── tests/
└── pyproject.toml

frontend/src/
├── App.tsx                     # 工作台、文档选择和任务状态
├── types.ts                    # 前端共用的 API 类型
├── features/
│   ├── documents/
│   └── reviews/
└── shared/
```

## 当前处理链路

```text
上传 → 进程内任务 → 解析与分类 → 文档版本和索引
文档分析 → 原文摘录与规则标注 → 原文侧栏或标注副本
合同审阅 → 检索 → 抽取 → 风险规则 → 验证 → 报告或人工复核
```

模型只生成候选字段、解释或建议。代码验证文档范围、引用、数值和规则命中。证据不足时审阅可以暂停，人工补证会创建新的核验任务。任务状态与节点快照保存在 SQLite。

## 依赖方向

```text
api → services → agents → domain / rag / playbooks
                         ↓
                  infrastructure protocols
                         ↑
                  infrastructure adapters
```


1. `api` 处理鉴权、输入校验和响应转换，`services` 编排业务用例。
2. `agents` 通过注入的依赖使用数据库、模型和事件服务。供应商客户端由 `infrastructure/llm` 创建。
3. `playbooks` 使用白名单中的规则操作求值。`verification_agent.py` 检查候选结论和引用的原文。
4. 后续扩展提示词时使用稳定名称和版本。模型输出应通过结构校验，再验证引用和结论。运行时扩展应隔离单次节点尝试，只提交成功状态。

