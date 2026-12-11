# DocPilot backend

The backend is a FastAPI service with a local SQLite database, local object
storage and an in-process task executor. It implements these local flows:

- PDF/DOCX upload, SHA-256 deduplication and version metadata
- background parsing, page-aware clause chunking, text extraction and deterministic fact extraction
- task polling and SSE events
- multi-document numeric/risk screening
- evidence-only keyword Q&A with citations
- bounded Agent reviews with verified citations, optimistic human decisions,
  two-sided version comparison and JSON/Markdown/CSV export

## Start

From this directory:

```powershell
python -m pip install -e ".[parsing,dev]"
python -m uvicorn app.main:app --reload
```

The service listens on `http://localhost:8000`; OpenAPI is at `/docs`. Runtime
files are stored under `backend/data` by default. Configure `DATABASE_URL`,
`UPLOAD_DIR`, `CORS_ORIGINS` and `MAX_UPLOAD_BYTES` through the project `.env`.

## Rerank

本地 Cross Encoder 对召回候选逐一评分，只调整候选顺序。问答、合同审阅（含筛选
触发的审阅）、制度问答和招投标证据对齐共用此配置。首次检索时加载权重，推理在
本机完成，模型缺失或评分失败时回退到原排序。已有文档无需重新索引。

在 `backend/` 内安装可选依赖并下载中英多语 MiniLM 模型，权重约 471 MB：

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[parsing,rerank-local]"
.\.venv\Scripts\hf.exe download cross-encoder/mmarco-mMiniLMv2-L12-H384-v1 config.json model.safetensors tokenizer.json tokenizer_config.json special_tokens_map.json sentencepiece.bpe.model --local-dir data/models/mmarco-reranker
```

在项目根目录的 `.env` 中设置下面的值并重启后端。模型路径以 `backend/` 为基准，
`RERANK_CANDIDATES` 限制每次查询实际评分的候选数，留空 `RERANK_MODEL` 可关闭。

```dotenv
RERANK_MODEL=./data/models/mmarco-reranker
RERANK_DEVICE=cpu
RERANK_CANDIDATES=20
```

在项目根目录运行同批自编问题的对照评测，需要预先缓存中文 Embedding 模型：

```powershell
.\backend\.venv\Scripts\python.exe .\evals\scripts\run_zh_retrieval_smoke.py --rerank-model ./backend/data/models/mmarco-reranker --output ./backend/data/zh_rerank_smoke.json
```

## Local workspace access

Keep `AUTH_REQUIRED=false` for the local web workbench. Anonymous requests
can access resources with no owner. Existing API clients with a valid Bearer
token can access resources belonging to their account. `AUTH_REQUIRED=true`
requires a valid token on every business endpoint.

The bounded Agent engine under `app/agents/` runs from `POST /api/v1/reviews`.
It records a workflow snapshot at `GET /api/v1/reviews/{review_id}/workflow`,
checks citations against indexed text, and pauses at `waiting_human` when a
decision or evidence check needs a person. Screening requests with
`deep_analysis=true` create a review for each matching document. The current
rules are deterministic. An optional model can propose field candidates and
draft explanations. Natural-language condition parsing is future work.

## 模型中转站

项目根目录 `.env` 用于保管本机配置。启用模型时设置
`LLM_PROVIDER=openai_compatible`、`LLM_BASE_URL`（通常以 `/v1` 结尾）、
`LLM_API_KEY` 和 `LLM_MODEL`。若网关提供 `/v1/responses`，设置
`LLM_WIRE_API=responses`。原有 Chat Completions 网关使用默认的 `chat_completions`。
更新后重启后端。密钥只保存在本机 `.env` 或部署环境变量。

启用后，审阅的模型辅助会将有限的候选片段发给中转站，用于选取原文字段和证据。
Responses 请求设为 `store=false`，中转站实际的数据处理方式以其服务约定为准。
风险说明由已命中的规则提供。文档与制度问答在本地核对原文并按规则摘录，证据不足时
返回「无依据」。离线使用时设置 `LLM_PROVIDER=mock`。

## Agent package boundaries

- `app/agents/graph.py` runs the review graph and `app/infrastructure/tasks.py` manages task state and recovery.
- `app/agents/model_assist.py` builds prompts and validates structured model candidates.
- `app/agents/verification_agent.py` verifies source citations and supported claims.
- `app/infrastructure/llm/` owns vendor adapters and `app/playbooks/` owns versioned review rules.

## 扫描页 OCR 和人工补证

把 Tesseract 的 `chi_sim.traineddata` 和 `eng.traineddata` 放在 `backend/data/ocr`。
在项目根目录 `.env` 配置 `OCR_TESSDATA_DIR=data/ocr` 和
`OCR_LANGUAGES=chi_sim+eng` 后重启后端。已上传的扫描件可以用文档重新索引接口重新解析。
识别文本在审阅页面显示为候选。请对照 PDF 原件，提交对应页的完整原文后再运行核验。
图片表格和跨页、无边框表格的行列关系目前需要人工核对。
[Tesseract 语言文件](https://github.com/tesseract-ocr/tessdata_fast/tree/4.1.0)

## Embeddings

Embeddings are disabled by default when no project `.env` is present. This
project uses the lightweight Chinese BGE Small adapter:

    python -m pip install -e ".[embedding-local]"

Set these values in the project .env:

    EMBEDDING_PROVIDER=local
    EMBEDDING_MODEL=BAAI/bge-small-zh-v1.5
    EMBEDDING_DEVICE=cpu
    EMBEDDING_BATCH_SIZE=16
    EMBEDDING_MIN_SCORE=0.25

The model is loaded lazily during the first indexing task. Existing documents
must be reindexed through POST /api/v1/documents/{document_id}/reindex.
Chunk vectors are stored in SQLite with their provider, model and dimension;
changing the model therefore requires another reindex.

Run a real local-model smoke test with:

    python -m scripts.smoke_embedding

It verifies 512-dimensional normalized vectors, semantic ordering, repeated
and cross-batch inputs, SQLite vector persistence, and semantic top-1 search.
The first run needs access to Hugging Face to download the model weights.

To test the complete parser and RAG path with the bundled PDF fixture, run:

    python -m scripts.smoke_rag_embedding

This checks parsing, chunk creation, real embeddings, SQLite persistence and
retrieval of the payment clause with its vector score.

For a relay that implements POST /v1/embeddings, install
.[embedding-api], set EMBEDDING_PROVIDER=openai_compatible, and provide
EMBEDDING_BASE_URL, EMBEDDING_API_KEY, and EMBEDDING_MODEL.
Embedding-specific URL and key values fall back to their LLM_* equivalents.
