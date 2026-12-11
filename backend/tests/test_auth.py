"""验证登录入口已下线，以及已有 Bearer 客户端的资源归属。"""

from pathlib import Path
import shutil
import time
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from app.core.config import Settings
from app.core.middleware import wrap_http_app
from app.main import create_app


@pytest.fixture
def auth_client(legacy_identity):
    """为每个认证测试创建隔离的 SQLite 和对象存储目录。"""

    workspace = Path(__file__).resolve().parents[1]
    storage_parent = (workspace / ".test-storage").resolve()
    root = (storage_parent / uuid4().hex).resolve()
    root.mkdir(parents=True)
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{(root / 'auth.db').as_posix()}",
        upload_dir=root / "uploads",
        embedding_provider="disabled",
        auth_required=True,
        jwt_secret="test-secret-with-at-least-32-characters",
        task_workers=1,
    )
    application = create_app(settings)
    try:
        with TestClient(wrap_http_app(application)) as client:
            def headers_for(email):
                return legacy_identity(application.state.database, settings.jwt_secret, email)[1]

            yield client, headers_for
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_retired_login_routes_are_unavailable(auth_client):
    client, _ = auth_client
    assert client.post("/api/v1/auth/register", json={}).status_code == 404
    assert client.post("/api/v1/auth/login", json={}).status_code == 404
    assert client.get("/api/v1/auth/me").status_code == 404


def test_auth_errors_and_required_business_access(auth_client):
    """要求凭证的部署仍拒绝无令牌和无效令牌。"""

    client, headers_for = auth_client
    invalid = client.get("/api/v1/documents", headers={"Authorization": "Bearer invalid"})
    assert invalid.status_code == 401
    assert invalid.json()["error"]["code"] == "INVALID_TOKEN"

    protected = client.get("/api/v1/documents")
    assert protected.status_code == 401
    assert protected.json()["error"]["code"] == "AUTHENTICATION_REQUIRED"
    assert client.get("/api/v1/documents", headers=headers_for("existing@example.invalid")).status_code == 200


def test_documents_are_scoped_to_authenticated_user(auth_client):
    """用户 A 创建的文档不会出现在用户 B 的列表或详情接口中。"""

    client, headers_for = auth_client
    original_pdf = (Path(__file__).parent / "fixtures" / "contract_simple.pdf").read_bytes()
    owner_headers = headers_for("owner-a@example.invalid")
    upload = client.post(
        "/api/v1/documents",
        headers=owner_headers,
        files={"file": ("contract.pdf", original_pdf, "application/pdf")},
    )
    assert upload.status_code == 202
    document_id = upload.json()["document_id"]
    task_id = upload.json()["task_id"]
    for _ in range(100):
        task = client.get(f"/api/v1/tasks/{task_id}", headers=owner_headers).json()
        if task["status"] in {"succeeded", "failed"}:
            break
        time.sleep(0.01)
    assert task["status"] == "succeeded"

    second_headers = headers_for("owner-b@example.invalid")
    assert client.get("/api/v1/documents", headers=second_headers).json()["items"] == []
    hidden = client.get(f"/api/v1/documents/{document_id}", headers=second_headers)
    assert hidden.status_code == 404

    # 预览权限要保护原件本身，不能只在文档列表隐藏链接。
    version_id = upload.json()["version_id"]
    preview_url = f"/api/v1/documents/{document_id}/versions/{version_id}/pdf"
    preview = client.get(preview_url, headers=owner_headers)
    assert preview.status_code == 200
    assert preview.headers["content-type"] == "application/pdf"
    assert "no-store" in preview.headers["cache-control"]
    assert preview.content == original_pdf
    assert client.get(preview_url).status_code == 401
    assert client.get(preview_url, headers=second_headers).status_code == 404
    assert client.get(preview_url.replace(version_id, "ver_missing"), headers=owner_headers).status_code == 404


def test_upload_idempotency_key_is_scoped_to_user(auth_client):
    """同一个客户端幂等键可重放，但不能跨用户复用上传结果。"""

    client, headers_for = auth_client
    fixture = (Path(__file__).parent / "fixtures" / "contract_simple.pdf").read_bytes()
    first_headers = {
        **headers_for("idempotency-a@example.invalid"),
        "Idempotency-Key": "shared-upload-key",
    }
    first_upload = client.post(
        "/api/v1/documents",
        headers=first_headers,
        files={"file": ("contract.pdf", fixture, "application/pdf")},
    )
    replay = client.post(
        "/api/v1/documents",
        headers=first_headers,
        files={"file": ("contract.pdf", fixture, "application/pdf")},
    )
    assert first_upload.status_code == 202
    assert replay.status_code == 202
    assert replay.json() == first_upload.json()

    second_upload = client.post(
        "/api/v1/documents",
        headers={
            **headers_for("idempotency-b@example.invalid"),
            "Idempotency-Key": "shared-upload-key",
        },
        files={"file": ("contract.pdf", fixture, "application/pdf")},
    )
    assert second_upload.status_code == 202
    assert second_upload.json()["document_id"] != first_upload.json()["document_id"]
