"""Day 3 acceptance tests for structured PDF/DOCX parsing."""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import time
from hashlib import sha256
from pathlib import Path
from threading import Event
from typing import Any
from uuid import uuid4

import pymupdf
import pytest
from docx import Document
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.middleware import wrap_http_app
from app.infrastructure.database import SQLiteDatabase
from app.infrastructure.storage import LocalObjectStorage
from app.main import create_app
from app.services import document_ingestion
from app.services.document_analysis import analyze_document, generate_model_annotations, resolve_archive
from app.services.document_ingestion import DocumentIngestionService
from app.services.document_parser import DocumentParseError, parse_document


FIXTURES = Path(__file__).resolve().parent / "fixtures"
PDF_FIXTURE = FIXTURES / "contract_simple.pdf"
DOCX_FIXTURE = FIXTURES / "contract_simple.docx"


@pytest.fixture
def ingestion_root() -> Path:
    root = Path(__file__).resolve().parents[1] / ".test-ingestion" / uuid4().hex
    root.mkdir(parents=True)
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


class RecordingTaskContext:
    """Minimal TaskContext test double used by the synchronous ingestion call."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def update(
        self,
        progress: int,
        node: str,
        message: str,
        event_type: str = "node.completed",
        data: dict[str, Any] | None = None,
    ) -> None:
        self.events.append(
            {
                "progress": progress,
                "node": node,
                "message": message,
                "event_type": event_type,
                "data": data or {},
            }
        )


def _assert_absolute_block_locations(parsed: Any) -> None:
    blocks = [block for page in parsed.pages for block in page.blocks]
    assert blocks, "the parser must return evidence-bearing blocks"

    previous_start = -1
    for block in blocks:
        assert block.block_type in {"heading", "paragraph", "table"}
        assert block.text
        assert 0 <= block.char_start < block.char_end <= len(parsed.text)
        assert parsed.text[block.char_start : block.char_end] == block.text
        assert block.char_start >= previous_start
        assert block.source_ref
        previous_start = block.char_start


def _blank_pdf() -> bytes:
    pdf = pymupdf.open()
    pdf.new_page()
    data = pdf.tobytes()
    pdf.close()
    return data


def _partially_blank_pdf() -> bytes:
    pdf = pymupdf.open()
    first_page = pdf.new_page()
    first_page.insert_text((72, 72), "Selectable contract text")
    pdf.new_page()
    data = pdf.tobytes()
    pdf.close()
    return data


def _blank_docx() -> bytes:
    stream = io.BytesIO()
    Document().save(stream)
    return stream.getvalue()


def _service(tmp_path: Path) -> tuple[DocumentIngestionService, SQLiteDatabase]:
    database = SQLiteDatabase(tmp_path / "docpilot-test.db")
    database.initialize()
    storage_root = tmp_path / "uploads"
    storage_root.mkdir()
    settings = Settings(
        _env_file=None,
        database_url="sqlite:///unused.db",
        upload_dir=storage_root,
    )
    return DocumentIngestionService(database, LocalObjectStorage(storage_root), settings), database


def test_pdf_fixture_preserves_pages_titles_blocks_and_coordinates() -> None:
    parsed = parse_document(PDF_FIXTURE, "application/pdf", PDF_FIXTURE.name)

    assert parsed.parser_name == "pymupdf"
    assert parsed.parser_version
    assert parsed.quality_warnings == []
    assert [page.page for page in parsed.pages] == [1, 2]
    assert "Supplier Agreement" in parsed.pages[0].title_candidates
    assert "2. Liability" in parsed.pages[1].title_candidates

    _assert_absolute_block_locations(parsed)

    pdf_blocks = [block for page in parsed.pages for block in page.blocks]
    assert any(block.block_type == "heading" for block in pdf_blocks)
    assert all(block.bbox is not None and len(block.bbox) == 4 for block in pdf_blocks)
    assert all(
        block.bbox[0] < block.bbox[2] and block.bbox[1] < block.bbox[3]
        for block in pdf_blocks
    )
    assert parsed.pages[1].blocks[0].char_start > len(parsed.pages[0].text)


def test_native_pdf_preserves_cells_in_a_bordered_table() -> None:
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        for x in (70, 170, 270):
            page.draw_line((x, 70), (x, 130))
        for y in (70, 100, 130):
            page.draw_line((70, y), (270, y))
        for position, value in (
            ((80, 90), "Item"), ((180, 90), "Amount"),
            ((80, 120), "Equipment"), ((180, 120), "1000"),
        ):
            page.insert_text(position, value)
        parsed = parse_document(pdf.tobytes(), "application/pdf", "table.pdf")
    table, = (block for block in parsed.pages[0].blocks if block.block_type == "table")
    assert table.table_rows == [["Item", "Amount"], ["Equipment", "1000"]]
    _assert_absolute_block_locations(parsed)


def test_docx_fixture_preserves_body_order_and_structural_block_types() -> None:
    parsed = parse_document(
        DOCX_FIXTURE,
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        DOCX_FIXTURE.name,
    )

    assert parsed.parser_name == "python-docx"
    assert parsed.parser_version
    assert parsed.quality_warnings
    assert len(parsed.pages) == 1
    page = parsed.pages[0]
    assert page.page == 1
    assert page.title_candidates == ["Supplier Agreement", "Commercial Terms"]
    assert [block.block_type for block in page.blocks] == [
        "heading",
        "paragraph",
        "paragraph",
        "heading",
        "table",
        "paragraph",
    ]

    table = next(block for block in page.blocks if block.block_type == "table")
    assert table.table_rows == [
        ["Term", "Value"],
        ["Payment period", "30 days"],
    ]
    assert table.bbox is None
    _assert_absolute_block_locations(parsed)


def test_pdf_keeps_empty_page_number_and_records_quality_warning() -> None:
    parsed = parse_document(_partially_blank_pdf(), "application/pdf", "partial.pdf")

    assert [page.page for page in parsed.pages] == [1, 2]
    assert parsed.pages[1].text == ""
    assert parsed.quality_warnings == ["pages without selectable text: 2"]


@pytest.mark.parametrize(
    ("source", "mime_type", "filename"),
    [
        (b"", "application/pdf", "empty.pdf"),
        (_blank_pdf(), "application/pdf", "blank.pdf"),
        (
            _blank_docx(),
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "blank.docx",
        ),
    ],
    ids=["empty-bytes", "blank-pdf", "blank-docx"],
)
def test_empty_or_textless_documents_raise_parse_error(
    source: bytes,
    mime_type: str,
    filename: str,
) -> None:
    with pytest.raises(DocumentParseError) as error:
        parse_document(source, mime_type, filename)

    assert error.value.code == "PARSE_FAILED"


def test_ingestion_persists_parser_metadata_for_successful_pdf(ingestion_root: Path) -> None:
    service, database = _service(ingestion_root)
    content = PDF_FIXTURE.read_bytes()
    created = service.create_version(
        filename=PDF_FIXTURE.name,
        display_name="Simple supplier agreement",
        document_group_id=None,
        mime_type="application/pdf",
        data=content,
    )

    result = service.parse_version(
        RecordingTaskContext(),
        {"document_id": created["document_id"], "version_id": created["version_id"]},
    )

    document = database.one(
        "SELECT * FROM documents WHERE document_id=?",
        (created["document_id"],),
    )
    version = database.one(
        "SELECT * FROM document_versions WHERE version_id=?",
        (created["version_id"],),
    )
    assert document is not None and version is not None
    assert result["page_count"] == document["page_count"] == version["page_count"] == 2
    assert document["parser_name"] == version["parser_name"] == "pymupdf"
    assert document["parser_version"] == version["parser_version"]
    assert document["parser_version"]
    assert json.loads(document["quality_warnings"]) == []
    assert json.loads(version["quality_warnings"]) == []
    persisted = json.loads(version["parsed_content"])
    assert persisted["page_count"] == 2
    assert persisted["pages"][0]["blocks"][0]["bbox"]
    first_block = persisted["pages"][0]["blocks"][0]
    assert version["extracted_text"][first_block["char_start"] : first_block["char_end"]] == first_block["text"]


def test_ingestion_marks_document_and_version_failed_with_stable_reason(ingestion_root: Path) -> None:
    service, database = _service(ingestion_root)
    created = service.create_version(
        filename="broken.pdf",
        display_name=None,
        document_group_id=None,
        mime_type="application/pdf",
        data=b"%PDF-1.7\nthis is not a valid PDF\n%%EOF",
    )

    with pytest.raises(DocumentParseError):
        service.parse_version(
            RecordingTaskContext(),
            {"document_id": created["document_id"], "version_id": created["version_id"]},
        )

    document = database.one(
        "SELECT * FROM documents WHERE document_id=?",
        (created["document_id"],),
    )
    version = database.one(
        "SELECT * FROM document_versions WHERE version_id=?",
        (created["version_id"],),
    )
    assert document is not None and version is not None
    for record in (document, version):
        assert record["status"] == "failed"
        assert record["failure_code"] == "PARSE_FAILED"
        assert record["failure_message"]


def test_upload_api_runs_parse_task_and_exposes_structured_content(ingestion_root: Path) -> None:
    database_path = (ingestion_root / "api.db").resolve()
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{database_path.as_posix()}",
        upload_dir=ingestion_root / "uploads",
    )
    application = create_app(settings)

    with TestClient(wrap_http_app(application)) as client:
        response = client.post(
            "/api/v1/documents",
            files={
                "file": (
                    PDF_FIXTURE.name,
                    PDF_FIXTURE.read_bytes(),
                    "application/pdf",
                )
            },
        )
        assert response.status_code == 202
        accepted = response.json()

        task = {}
        for _ in range(200):
            task_response = client.get(f"/api/v1/tasks/{accepted['task_id']}")
            assert task_response.status_code == 200
            task = task_response.json()
            if task["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.01)

        assert task["status"] == "succeeded"
        detail_response = client.get(f"/api/v1/documents/{accepted['document_id']}")
        assert detail_response.status_code == 200
        detail = detail_response.json()
        assert detail["status"] == "indexed"
        assert detail["page_count"] == 2
        assert detail["latest_version"]["parsed_content"]["pages"][0]["blocks"]


def test_chunk_publication_rolls_back_as_one_unit(ingestion_root: Path) -> None:
    service, database = _service(ingestion_root)
    created = service.create_version(
        filename=PDF_FIXTURE.name,
        display_name=None,
        document_group_id=None,
        mime_type="application/pdf",
        data=PDF_FIXTURE.read_bytes(),
    )
    database.run(
        "INSERT INTO chunks(chunk_id,document_id,version_id,page,text,char_start,char_end,"
        "content_sha256,section_path,token_estimate,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            "previous_chunk",
            created["document_id"],
            created["version_id"],
            1,
            "old",
            0,
            3,
            "old_hash",
            None,
            1,
            "2026-01-01T00:00:00Z",
        ),
    )
    database.run(
        "CREATE TRIGGER reject_second_page BEFORE INSERT ON chunks "
        "WHEN NEW.page=2 BEGIN SELECT RAISE(ABORT, 'simulated chunk failure'); END"
    )

    with pytest.raises(sqlite3.IntegrityError, match="simulated chunk failure"):
        service.parse_version(
            RecordingTaskContext(),
            {"document_id": created["document_id"], "version_id": created["version_id"]},
        )

    chunks = database.all(
        "SELECT chunk_id,text FROM chunks WHERE version_id=?",
        (created["version_id"],),
    )
    document = database.one(
        "SELECT status FROM documents WHERE document_id=?",
        (created["document_id"],),
    )
    version = database.one(
        "SELECT status,parsed_content FROM document_versions WHERE version_id=?",
        (created["version_id"],),
    )
    assert chunks == [{"chunk_id": "previous_chunk", "text": "old"}]
    assert document is not None and document["status"] == "parsed"
    assert version is not None and version["status"] == "parsed"
    assert json.loads(version["parsed_content"])["page_count"] == 2


def test_document_and_version_status_transition_is_atomic(ingestion_root: Path) -> None:
    service, database = _service(ingestion_root)
    created = service.create_version(
        filename=PDF_FIXTURE.name,
        display_name=None,
        document_group_id=None,
        mime_type="application/pdf",
        data=PDF_FIXTURE.read_bytes(),
    )
    database.run(
        "CREATE TRIGGER reject_document_parsing BEFORE UPDATE OF status ON documents "
        "WHEN NEW.status='parsing' BEGIN SELECT RAISE(ABORT, 'simulated status failure'); END"
    )

    with pytest.raises(sqlite3.IntegrityError, match="simulated status failure"):
        service.documents.mark_parsing(created["document_id"], created["version_id"])

    document = database.one(
        "SELECT status FROM documents WHERE document_id=?",
        (created["document_id"],),
    )
    version = database.one(
        "SELECT status FROM document_versions WHERE version_id=?",
        (created["version_id"],),
    )
    assert document is not None and document["status"] == "uploaded"
    assert version is not None and version["status"] == "uploaded"


_PAPER_SECTIONS = [
    ("Abstract", "This paper evaluates local document processing."),
    ("Methods", "The benchmark protocol follows the procedure in [9]."),
    ("Results", "The measured accuracy was 95.2%."),
    ("Conclusion", "The method significantly improves resilience across settings."),
    ("Author", "Contact researcher@example.org about the <draft>."),
    ("References", "[1] R. Example. Document analysis."),
]


def _paper_fixture(suffix: str) -> bytes:
    if suffix == "pdf":
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            for index, (heading, paragraph) in enumerate(_PAPER_SECTIONS):
                y = 64 + 65 * index
                page.insert_text((60, y), heading, fontsize=14)
                page.insert_text((60, y + 22), paragraph, fontsize=11)
            return pdf.tobytes()
    if suffix == "docx":
        document = Document()
        for heading, paragraph in _PAPER_SECTIONS:
            document.add_heading(heading, level=1)
            row = document.add_paragraph()
            midpoint = len(paragraph) // 2
            row.add_run(paragraph[:midpoint]).bold = True
            row.add_run(paragraph[midpoint:])
        output = io.BytesIO()
        document.save(output)
        return output.getvalue()
    prefix = "## " if suffix == "md" else ""
    separator = "\n\n" if suffix == "md" else "\n"
    return separator.join(f"{prefix}{heading}\n{paragraph}" for heading, paragraph in _PAPER_SECTIONS).encode("utf-8-sig")


@pytest.mark.parametrize(("suffix", "mime"), [
    ("pdf", "application/pdf"),
    ("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ("md", "text/plain; charset=utf-8"),
    ("txt", "application/octet-stream"),
])
def test_multiformat_paper_analysis_and_annotation(ingestion_root, suffix, mime):
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(ingestion_root / 'paper.db').as_posix()}",
                        upload_dir=ingestion_root / "uploads", embedding_provider="disabled", auth_required=False)
    source = _paper_fixture(suffix)
    with TestClient(wrap_http_app(create_app(settings))) as client:
        created = client.post("/api/v1/documents", data={"document_type": "other"},
                              files={"file": (f"example.{suffix}", source, mime)}).raise_for_status().json()
        for _ in range(150):
            task = client.get(f"/api/v1/tasks/{created['task_id']}").raise_for_status().json()
            if task["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.02)
        assert task["status"] == "succeeded", task.get("failure")
        document_path = f"/api/v1/documents/{created['document_id']}"
        version_path = f"{document_path}/versions/{created['version_id']}"
        detail = client.get(document_path).raise_for_status().json()
        assert detail["archive"]["category"] == "research"
        assert detail["archive"]["label"] == "科研论文"
        assert client.get("/api/v1/documents").json()["items"][0]["archive"] == detail["archive"]
        analysis = client.get(version_path + "/analysis").raise_for_status().json()
        assert {"方法", "结果", "结论"} <= {item["label"] for item in analysis["summary"]}
        annotations = analysis["annotations"]
        assert {"important", "gap"} == {item["kind"] for item in annotations}
        assert [(item["label"], item["citation"]["quote"]) for item in annotations if item["kind"] == "important"] == [
            ("实验数据", "95.2%"),
        ]
        assert all("sensitivity" not in item for item in annotations)
        assert any(item["label"] == "引用编号待核对" and item["citation"]["quote"] == "[9]" for item in annotations)
        assert any(item["label"] == "论据位置待核对" for item in annotations)
        full_text = "\n\n".join(page["text"] for page in detail["latest_version"]["parsed_content"]["pages"])
        for item in [*analysis["summary"], *annotations]:
            citation = item["citation"]
            assert citation["version_id"] == created["version_id"]
            assert full_text[citation["char_start"]:citation["char_end"]] == citation["quote"]
        assert client.get(version_path.replace(created["document_id"], "doc_missing") + "/analysis").status_code == 404

        copy = client.get(version_path + "/annotated").raise_for_status()
        assert int(copy.headers["X-DocPilot-Annotations"]) == len(annotations)
        if suffix == "pdf":
            with pymupdf.open(stream=copy.content, filetype="pdf") as pdf:
                page = pdf[0]
                assert {annotation.type[1] for annotation in page.annots()} == {"Highlight", "Text"}
                assert any("实验数据" in annotation.info["content"] for annotation in page.annots())
                colors = [annotation.colors["stroke"] for annotation in page.annots(types=[pymupdf.PDF_ANNOT_HIGHLIGHT])]
                assert len(colors) == 1 and colors[0][2] > colors[0][0] + 0.3
            assert client.get(version_path + "/pdf").content == source
        elif suffix == "docx":
            doc = Document(io.BytesIO(copy.content))
            assert [p.text for p in doc.paragraphs] == [p.text for p in Document(io.BytesIO(source)).paragraphs]
            colored = "".join(run.text for p in doc.paragraphs for run in p.runs if run.font.color.rgb)
            assert colored == "95.2%"
            assert any(run.bold for p in doc.paragraphs for run in p.runs)
            assert len(list(doc.comments)) == 3
            assert any("实验数据" in comment.text for comment in doc.comments)
        else:
            assert "<draft>" not in copy.text and "&lt;draft&gt;" in copy.text
            assert '<mark class="important"' in copy.text and '<mark class="gap"' in copy.text
            assert '<mark class="sensitive"' not in copy.text and "蓝色标记实验数据" in copy.text


def test_upload_with_explicit_research_type_overrides_automatic_archive(ingestion_root):
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(ingestion_root / 'research.db').as_posix()}",
                        upload_dir=ingestion_root / "uploads", embedding_provider="disabled", auth_required=False)
    with TestClient(wrap_http_app(create_app(settings))) as client:
        # These words would normally trigger the policy category.
        created = client.post("/api/v1/documents", data={"document_type": "research"},
                              files={"file": ("article.txt", "本研究讨论管理办法。".encode(), "text/plain")}).raise_for_status().json()
        assert created["document_type"] == "research"
        for _ in range(150):
            task = client.get(f"/api/v1/tasks/{created['task_id']}").raise_for_status().json()
            if task["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.02)
        assert task["status"] == "succeeded", task.get("failure")
        document_path = f"/api/v1/documents/{created['document_id']}"
        detail = client.get(document_path).raise_for_status().json()
        archive = {"category": "research", "label": "科研论文", "basis": "document_type", "tags": []}
        assert detail["archive"] == detail["latest_version"]["parsed_content"]["archive"] == archive
        assert client.get("/api/v1/documents").raise_for_status().json()["items"][0]["archive"] == archive
        analysis_path = f"{document_path}/versions/{created['version_id']}/analysis"
        assert client.get(analysis_path).raise_for_status().json()["archive"] == archive


def test_existing_research_archives_use_the_new_display_label():
    archive = {"category": "research", "label": "论文与研究", "basis": "content", "tags": ["计算机"]}
    assert resolve_archive("draft.txt", "other", {"archive": archive}) == {**archive, "label": "科研论文"}


def test_research_comparison_uses_only_selected_paper_versions(ingestion_root):
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(ingestion_root / 'papers.db').as_posix()}",
                        upload_dir=ingestion_root / "uploads", embedding_provider="disabled", auth_required=False)
    app = create_app(settings)
    paper_a = ("# Abstract\n\nThis study examines retrieval quality.\n\n# Methods\n\nWe use reranking on a news dataset."
               "\n\n# Results\n\nThe Macro-F1 was 89.2%.\n\n# Limitations\n\nResults are limited to English news articles.")
    paper_b = "# Abstract\n\nThis study examines classification quality.\n\n# Methods\n\nWe use classification on a finance dataset.\n\n# Results\n\nThe accuracy was 83.1%."
    with TestClient(wrap_http_app(app)) as client:
        def upload(filename, text, document_type):
            document = client.post("/api/v1/documents", data={"document_type": document_type},
                                   files={"file": (filename, text.encode(), "text/markdown")}).raise_for_status().json()
            for _ in range(150):
                task = client.get(f"/api/v1/tasks/{document['task_id']}").raise_for_status().json()
                if task["status"] in {"succeeded", "failed"}:
                    break
                time.sleep(0.02)
            assert task["status"] == "succeeded", task.get("failure")
            return document

        first = upload("reranking.md", paper_a, "research")
        second = upload("classification.md", paper_b, "other")
        contract = upload("contract.md", "甲方：测试公司。合同付款期限为30天。", "contract")
        endpoint = "/api/v1/research/compare"
        scope = [second["version_id"], first["version_id"]]
        response = client.post(endpoint, json={"question": "reranking", "version_ids": scope}).raise_for_status().json()
        assert [item["version_id"] for item in response["papers"]] == scope
        classification, reranking = response["papers"]
        assert classification["evidence"]["question"] is None
        assert "reranking" in reranking["evidence"]["question"]["quote"]
        assert "news dataset" in reranking["evidence"]["data"]["quote"]
        assert "89.2%" in reranking["evidence"]["result"]["quote"]
        assert classification["evidence"]["limitations"] is None
        assert reranking["evidence"]["objective"]["quote"] == "This study examines retrieval quality."
        assert reranking["evidence"]["limitations"]["quote"] == "Results are limited to English news articles."
        for item in response["papers"]:
            record = app.state.database.one("SELECT extracted_text FROM document_versions WHERE version_id=?", (item["version_id"],))
            for citation in item["evidence"].values():
                if citation is not None:
                    assert citation["version_id"] == item["version_id"]
                    assert record["extracted_text"][citation["char_start"]:citation["char_end"]] == citation["quote"]
        analysis_path = f"/api/v1/documents/{first['document_id']}/versions/{first['version_id']}/analysis"
        brief = client.get(analysis_path).raise_for_status().json()["paper_brief"]
        assert brief == {key: citation for key, citation in reranking["evidence"].items() if key != "question"}

        class PaperModel:
            provider_name = "test-model"
            calls = 0

            def generate(self, prompt, *, response_schema):
                self.calls += 1
                passages = json.loads(prompt.split("\n原文：", 1)[1])
                assert all("finance dataset" not in item["text"] for item in passages)
                source = next(item for item in passages if "89.2%" in item["text"])
                return json.dumps({"spans": [
                    {"field": "result", "citation_id": source["citation_id"], "quote": "Macro-F1 was 89.2%."},
                    {"field": "limitations", "citation_id": source["citation_id"], "quote": "All results were fabricated."},
                ]})

        provider = PaperModel()
        app.state.llm_provider = provider
        model_path = analysis_path.removesuffix("/analysis") + "/paper-brief"
        model_brief = client.post(model_path).raise_for_status().json()
        assert model_brief["model_status"] == "used"
        assert model_brief["paper_brief"]["limitations"] is None
        model_result = model_brief["paper_brief"]["result"]
        assert model_result["quote"] == "Macro-F1 was 89.2%."
        record = app.state.database.one("SELECT extracted_text FROM document_versions WHERE version_id=?", (first["version_id"],))
        assert record["extracted_text"][model_result["char_start"]:model_result["char_end"]] == model_result["quote"]
        assert client.post(model_path).raise_for_status().json() == model_brief and provider.calls == 1
        app.state.database.run("UPDATE document_versions SET status='parsed' WHERE version_id=?", (first["version_id"],))
        assert client.post(endpoint, json={"question": "reranking", "version_ids": scope}).status_code == 409
        matrix = client.post(endpoint, json={"version_ids": scope}).raise_for_status().json()
        assert matrix["question"] is None
        assert matrix["papers"][1]["evidence"] == {"question": None, **brief}
        app.state.database.run("UPDATE document_versions SET status='indexed' WHERE version_id=?", (first["version_id"],))
        assert client.post(endpoint, json={"question": "reranking", "version_ids": [scope[0], scope[0]]}).status_code == 422
        assert client.post(endpoint, json={"question": "reranking", "version_ids": [scope[0], contract["version_id"]]}).status_code == 409
        assert client.post(endpoint, json={"question": "reranking", "version_ids": [scope[0], "missing"]}).status_code == 404
        app.state.database.run("UPDATE documents SET owner_id=? WHERE document_id=?", ("other-owner", first["document_id"]))
        assert client.post(endpoint, json={"question": "reranking", "version_ids": scope}).status_code == 404
        assert client.post(model_path).status_code == 404


@pytest.mark.parametrize("index_fails", [False, True])
def test_paper_analysis_is_available_before_indexing_finishes(ingestion_root, monkeypatch, index_fails):
    allow_parse, allow_index, indexing_started = Event(), Event(), Event()
    parse_document_now = document_ingestion.parse_document
    chunk_pages_now = document_ingestion.chunk_pages

    def parse_when_released(*args, **kwargs):
        assert allow_parse.wait(10), "测试没有放行文档解析"
        return parse_document_now(*args, **kwargs)

    def index_when_released(*args, **kwargs):
        indexing_started.set()
        assert allow_index.wait(10), "测试没有放行文档索引"
        if index_fails:
            raise RuntimeError("simulated index failure")
        return chunk_pages_now(*args, **kwargs)

    monkeypatch.setattr(document_ingestion, "parse_document", parse_when_released)
    monkeypatch.setattr(document_ingestion, "chunk_pages", index_when_released)
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(ingestion_root / 'paper.db').as_posix()}",
                        upload_dir=ingestion_root / "uploads", embedding_provider="disabled", auth_required=False)
    with TestClient(wrap_http_app(create_app(settings))) as client:
        try:
            created = client.post("/api/v1/documents", data={"document_type": "other"},
                                  files={"file": ("paper.docx", _paper_fixture("docx"),
                                                  "application/vnd.openxmlformats-officedocument.wordprocessingml.document")}).raise_for_status().json()
            document_path = f"/api/v1/documents/{created['document_id']}"
            version_path = f"{document_path}/versions/{created['version_id']}"
            task_path = f"/api/v1/tasks/{created['task_id']}"
            for suffix in ("analysis", "annotated"):
                pending = client.get(f"{version_path}/{suffix}")
                assert pending.status_code == 409
                assert pending.json()["error"]["code"] == "DOCUMENT_NOT_PARSED"

            allow_parse.set()
            assert indexing_started.wait(10), "文档解析后未进入索引阶段"
            task = client.get(task_path).raise_for_status().json()
            assert task["status"] == "running" and task["current_node"] == "parsed"
            detail = client.get(document_path).raise_for_status().json()
            assert detail["status"] == "parsed" and detail["latest_version"]["parsed_content"]["pages"]
            original_analysis = client.get(version_path + "/analysis").raise_for_status().json()
            assert {"方法", "结果", "结论"} <= {item["label"] for item in original_analysis["summary"]}
            annotated = client.get(version_path + "/annotated").raise_for_status()
            assert int(annotated.headers["X-DocPilot-Annotations"]) > 0
        finally:
            allow_parse.set()
            allow_index.set()

        for _ in range(150):
            task = client.get(task_path).raise_for_status().json()
            if task["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.02)
        assert task["status"] == ("failed" if index_fails else "succeeded")
        assert client.get(document_path).raise_for_status().json()["status"] == ("parsed" if index_fails else "indexed")
        assert client.get(version_path + "/analysis").raise_for_status().json() == original_analysis


def test_contact_only_document_has_no_data_annotations() -> None:
    text = "📄 示例邮箱 reviewer@example.org，示例号码 13900000000，示例证件号码 99000020000101001X。"
    parsed = parse_document(text.encode(), "text/plain", "example.txt")
    source = {"document_id": "doc_test", "version_id": "ver_test", "filename": "example.txt",
              "document_type": "other", "parsed_content": json.dumps(parsed.to_dict()), "extracted_text": parsed.text}

    class ModelProvider:
        def generate(self, prompt, *, response_schema):
            pytest.fail("没有定量证据时无需调用模型")

    assert analyze_document(source)["annotations"] == []
    assert generate_model_annotations(source, ModelProvider())["analyzed_chars"] == 0


def test_labeled_metrics_are_annotated_without_contact_or_identity_details():
    text = (
        "# 实验结果\n\n"
        "Macro-F1：0.892；AUC：0.931；测试集样本量：240；平均延迟：12.4 ms。\n\n"
        "| 模型编号 | Macro-F1 | AUC |\n| --- | --- | --- |\n| 401 | 0.899 | 0.952 |\n\n"
        "公开作者署名：示例乙。受试者姓名：示例甲；家庭住址：示例市测试路 88 号。内部研究代号：SYNTH-123。"
    )
    parsed = parse_document(text.encode(), "text/markdown", "experiment.md")
    result = analyze_document({"document_id": "doc_test", "version_id": "ver_test", "filename": "experiment.md",
                               "document_type": "other", "parsed_content": json.dumps(parsed.to_dict()),
                               "extracted_text": parsed.text})
    important = {item["citation"]["quote"]: item["note"] for item in result["annotations"] if item["kind"] == "important"}
    assert set(important) == {"0.892", "0.931", "240", "12.4 ms", "0.899", "0.952"}
    assert "Macro-F1" in important["0.899"] and "AUC" in important["0.952"]
    assert len(result["annotations"]) == len(important)
    for item in result["annotations"]:
        citation = item["citation"]
        assert parsed.text[citation["char_start"]:citation["char_end"]] == citation["quote"]


def test_key_data_and_evidence_gaps_have_separate_display_limits():
    text = "\n\n".join(f"第 {index} 次试验的准确率为 95.2%。" for index in range(170))
    text += "\n\n补充资料。\n\n本段为独立的讨论。\n\n结果证明了所有场景均有效。"
    parsed = parse_document(text.encode(), "text/plain", "dense.txt")
    result = analyze_document({"document_id": "doc_test", "version_id": "ver_test", "filename": "dense.txt",
                               "document_type": "other", "parsed_content": json.dumps(parsed.to_dict()),
                               "extracted_text": parsed.text})
    assert result["annotation_total"] == 171
    assert sum(item["kind"] == "important" for item in result["annotations"]) == 160
    assert [item["label"] for item in result["annotations"] if item["kind"] == "gap"] == ["论据位置待核对"]


def test_model_annotations_are_grounded_and_reused_by_document_exports(ingestion_root):
    class ModelProvider:
        provider_name = "test-model"
        calls = 0
        failing = False

        def generate(self, prompt, *, response_schema):
            self.calls += 1
            if self.failing:
                raise RuntimeError("simulated relay failure")
            passages = json.loads(prompt.split("\n文档片段：", 1)[1])

            def annotation(quote, reason, *, source_quote=None):
                passage_id = next(part["passage_id"] for part in passages if (source_quote or quote) in part["text"])
                return {"passage_id": passage_id, "quote": quote, "kind": "important", "reason": reason}

            assert all("Study ALPHA" not in part["text"] for part in passages)
            mislabelled = annotation("reviewer@example.org", "找到了联系邮箱。")
            return json.dumps({"annotations": [
                annotation("95.2%", "这是报告的实验准确率。"),
                annotation("86.5%", "模型编造的准确率。", source_quote="95.2%"),
                annotation("92.1%", "该摘录在同一片段中出现两次。"),
                mislabelled,
                {**mislabelled, "kind": "sensitive", "data_type": "email", "risk": "暴露邮箱。"},
            ]})

    provider = ModelProvider()
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(ingestion_root / 'model.db').as_posix()}",
                        upload_dir=ingestion_root / "uploads", embedding_provider="disabled", auth_required=False)
    app = create_app(settings)
    source = Document()
    source.add_paragraph("The measured accuracy was 95.2%. Contact reviewer@example.org.")
    source.add_paragraph("Study ALPHA is a confidential code restricted to the research team.")
    source.add_paragraph("Accuracy was 92.1% on A and accuracy was 92.1% on B.")
    buffer = io.BytesIO()
    source.save(buffer)
    with TestClient(wrap_http_app(app)) as client:
        created = client.post("/api/v1/documents", data={"document_type": "other"},
                              files={"file": ("model.docx", buffer.getvalue(),
                                              "application/vnd.openxmlformats-officedocument.wordprocessingml.document")}).raise_for_status().json()
        for _ in range(150):
            task = client.get(f"/api/v1/tasks/{created['task_id']}").raise_for_status().json()
            if task["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.02)
        assert task["status"] == "succeeded"
        version_path = f"/api/v1/documents/{created['document_id']}/versions/{created['version_id']}"
        analysis_path = version_path + "/analysis"
        assert client.get(analysis_path).raise_for_status().json()["model_review"] is None
        assert client.post(analysis_path).json()["error"]["code"] == "LLM_NOT_CONFIGURED"
        row = app.state.database.one("SELECT parsed_content, extracted_text FROM document_versions WHERE version_id=?",
                                     (created["version_id"],))
        legacy = {
            "parsed_fingerprint": sha256(row["parsed_content"].encode()).hexdigest(),
            "analyzed_chars": len(row["extracted_text"]), "available_chars": len(row["extracted_text"]), "next_passage": 3,
            "annotations": [
                {"passage_id": 0, "quote": "95.2%", "kind": "important", "reason": "此前核对的准确率。", "data_type": None, "risk": None},
                {"passage_id": 1, "quote": "Study ALPHA", "kind": "sensitive", "reason": "旧标签。", "data_type": "confidential_data", "risk": "旧批注。"},
            ],
        }
        app.state.database.run("INSERT INTO document_model_annotations(version_id,payload) VALUES (?,?)",
                               (created["version_id"], json.dumps(legacy)))
        replay = client.get(analysis_path).raise_for_status().json()
        assert {item["citation"]["quote"] for item in replay["annotations"] if item.get("origin") == "llm"} == {"95.2%"}
        old_copy = client.get(version_path + "/annotated").raise_for_status()
        assert [comment.text for comment in Document(io.BytesIO(old_copy.content)).comments] == ["关键数据 · AI 建议\n此前核对的准确率。"]
        app.state.llm_provider = provider
        assert provider.calls == 0

        analyzed = client.post(analysis_path).raise_for_status().json()
        marks = [item for item in analyzed["annotations"] if item.get("origin") == "llm"]
        assert {item["citation"]["quote"] for item in marks} == {"95.2%"}
        assert [item["citation"]["quote"] for item in analyzed["annotations"]].count("95.2%") == 1
        assert analyzed["model_review"]["accepted"] == 1
        assert analyzed["model_review"]["discarded"] == 4
        assert analyzed["model_review"]["analyzed_chars"] == analyzed["model_review"]["available_chars"]
        assert client.get(analysis_path).raise_for_status().json() == analyzed

        exported = client.get(version_path + "/annotated").raise_for_status()
        assert int(exported.headers["X-DocPilot-Annotations"]) == len(analyzed["annotations"])
        doc = Document(io.BytesIO(exported.content))
        comments = "\n".join(comment.text for comment in doc.comments)
        assert comments == "关键数据 · AI 建议\n这是报告的实验准确率。"
        assert [p.text for p in doc.paragraphs] == [p.text for p in source.paragraphs]
        assert provider.calls == 1

        provider.failing = True
        failed = client.post(analysis_path)
        assert failed.status_code == 502 and failed.json()["error"]["code"] == "MODEL_ANNOTATION_FAILED"
        assert client.get(analysis_path).raise_for_status().json() == analyzed
        app.state.database.run("UPDATE document_versions SET parsed_content=parsed_content || ' ' WHERE version_id=?",
                               (created["version_id"],))
        assert client.get(analysis_path).raise_for_status().json()["model_review"] is None


def test_paper_annotations_keep_only_grounded_experimental_evidence():
    paper = (
        "# 摘要\n前人研究报告准确率为 79.9%。\n\n"
        "## 引言\n研究经费为 20 万元，覆盖率为 65%。\n\n"
        "## 实验设置\n对照组样本量为 240，学习率为 0.01。\n\n"
        "## 主实验结果\n本研究测试集准确率为 95.2%，联系人 author@example.org。\n"
        "实验组和对照组的准确率分别为 91.5% 和 84.2%。\n"
        "准确率提高 3.2 个百分点，p = 0.004，95% 置信区间 [1.2, 3.8]。\n\n"
        "## 消融实验\n\n"
        "| 模型编号 | Macro-F1 | AUC | P 值 | 95% CI | 训练轮数 |\n"
        "| --- | --- | --- | --- | --- | --- |\n| 401 | .899 | 0.952 | 0.01 | [0.92, 0.97] | 30 |\n\n"
        "## 参考文献\n[1] 摘要数据中准确率为 76.1%。"
    )
    parsed = parse_document(paper.encode(), "text/markdown", "study.md")
    source = {"document_id": "doc_test", "version_id": "ver_test", "filename": "study.md", "document_type": "research",
              "parsed_content": json.dumps(parsed.to_dict()), "extracted_text": parsed.text}
    expected = {"240", "95.2%", "91.5%", "84.2%", "3.2 个百分点", "p = 0.004", "95% 置信区间 [1.2, 3.8]",
                ".899", "0.952", "0.01", "[0.92, 0.97]"}
    source["model_annotation_payload"] = json.dumps({
        "parsed_fingerprint": sha256(source["parsed_content"].encode()).hexdigest(),
        "annotations": [], "analyzed_chars": 1, "available_chars": 1, "next_passage": 1,
    })
    analysis = analyze_document(source)
    assert analysis["model_review"] is None
    assert {mark["citation"]["quote"] for mark in analysis["annotations"]} == expected
    for mark in analysis["annotations"]:
        citation = mark["citation"]
        assert mark["kind"] == "important" and mark["label"] == "实验数据"
        assert parsed.text[citation["char_start"]:citation["char_end"]] == citation["quote"]

    class ModelProvider:
        def generate(self, prompt, *, response_schema):
            passages = json.loads(prompt.split("\n文档片段：", 1)[1])
            assert {quote for part in passages for quote in part["candidates"]} == expected
            method = next(part for part in passages if "0.01" in part["text"])
            result = next(part for part in passages if "95.2%" in part["text"])
            important = {"passage_id": result["passage_id"], "quote": "95.2%", "kind": "important", "reason": "测试集准确率。"}
            return json.dumps({"annotations": [
                important,
                {**important, "passage_id": method["passage_id"], "quote": "0.01"},  # The same value is eligible only in the results table.
                {**important, "quote": "99.8%"},
                {**important, "quote": "author@example.org", "kind": "sensitive", "data_type": "email", "risk": "暴露邮箱。"},
            ]})

    payload = generate_model_annotations(source, ModelProvider())
    assert payload["discarded"] == 3
    refreshed = analyze_document({**source, "model_annotation_payload": json.dumps(payload)})
    assert refreshed["model_review"]["accepted"] == 1
    assert [mark["citation"]["quote"] for mark in refreshed["annotations"] if mark.get("origin") == "llm"] == ["95.2%"]
    assert len(refreshed["annotations"]) == len(expected)


def test_paper_without_experimental_results_skips_model_annotation():
    parsed = parse_document("## 引言\n已有研究引用了 65% 的覆盖率。\n\n## 方法\n训练轮数为 40。".encode(), "text/markdown", "study.md")
    source = {"document_id": "doc_test", "version_id": "ver_test", "filename": "study.md", "document_type": "research",
              "parsed_content": json.dumps(parsed.to_dict()), "extracted_text": parsed.text}

    class ModelProvider:
        def generate(self, prompt, *, response_schema):
            pytest.fail("没有可定位的实验数据时无需调用模型")

    assert analyze_document(source)["annotations"] == []
    assert generate_model_annotations(source, ModelProvider())["analyzed_chars"] == 0


def test_model_annotation_continues_and_disambiguates_repeated_values():
    result_text = "验证集准确率为 91.2%，测试集准确率为 91.2%。"
    long_blocks = ["背景与实验方法。" * 205 + "本阶段准确率为 88.0%。"] * 8
    document_text = "\n\n".join(["早期试验准确率为 90.0%。", *long_blocks, "实验结果\n" + result_text])
    parsed = parse_document(document_text.encode(), "text/plain", "paper.txt")
    source = {"document_id": "doc_test", "version_id": "ver_test", "filename": "paper.txt", "document_type": "other",
              "parsed_content": json.dumps(parsed.to_dict()), "extracted_text": parsed.text}

    class ModelProvider:
        provider_name = "test-model"
        batches: list[set[int]] = []

        def generate(self, prompt, *, response_schema):
            passages = json.loads(prompt.split("\n文档片段：", 1)[1])
            self.batches.append({part["passage_id"] for part in passages})
            assert sum(len(part["text"]) for part in passages) <= 12_000
            quote = "91.2%" if len(self.batches) == 2 else "90.0%"
            passage = next(part for part in passages if quote in part["text"])
            if len(self.batches) == 2:
                assert passage["section"] == "实验结果"
            item = {"passage_id": passage["passage_id"], "quote": quote, "kind": "important", "reason": "记录实验准确率。"}
            if len(self.batches) == 2:
                item["context"] = "测试集准确率为 91.2%"
            return "```json\n" + json.dumps({"annotations": [item, {**item, "kind": "invalid"}]}) + "\n```"

    provider = ModelProvider()
    first = generate_model_annotations(source, provider)
    source["model_annotation_payload"] = json.dumps(first)
    review = analyze_document(source)["model_review"]
    assert review["has_more"] and review["accepted"] == review["discarded"] == 1
    assert review["analyzed_chars"] < review["available_chars"]

    second = generate_model_annotations(source, provider)
    assert provider.batches[0].isdisjoint(provider.batches[1])
    source["model_annotation_payload"] = json.dumps(second)
    analysis = analyze_document(source)
    assert not analysis["model_review"]["has_more"]
    assert analysis["model_review"]["analyzed_chars"] == analysis["model_review"]["available_chars"]
    assert analysis["model_review"]["discarded"] == 2
    marks = [item["citation"] for item in analysis["annotations"] if item.get("origin") == "llm"]
    assert {item["quote"] for item in marks} == {"90.0%", "91.2%"}
    assert next(item["char_start"] for item in marks if item["quote"] == "91.2%") == parsed.text.rfind("91.2%")


def test_chinese_paper_analysis_leaves_ocr_evidence_for_review() -> None:
    parsed = parse_document(
        "# 分类研究\n\n## 摘要\n本文分析图像分类的误差。\n\n## 方法\n使用公开数据集[8]。\n\n## 结果\n准确率为95.2%。".encode(),
        "text/markdown", "example.md",
    )
    content = parsed.to_dict()
    content["pages"].append({"page": 2, "text_source": "ocr", "text": "联系 author@example.org"})
    result = analyze_document({"document_id": "doc_test", "version_id": "ver_test", "filename": "example.md",
                               "document_type": "other", "parsed_content": json.dumps(content),
                               "extracted_text": parsed.text + "\n\n联系 author@example.org"})
    assert result["archive"]["category"] == "research"
    assert {"方法", "结果"} <= {item["label"] for item in result["summary"]}
    assert result["coverage"]["ocr_pages"] == [2]
    assert {item["citation"]["quote"] for item in result["annotations"]} == {"95.2%"}
