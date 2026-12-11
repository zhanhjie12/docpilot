"""测试旧资源归属时使用独立数据库中的身份夹具。"""

from uuid import uuid4

import pytest

from app.core.security import create_access_token
from app.infrastructure.database import SQLiteDatabase, utc_now


@pytest.fixture
def legacy_identity():
    def provision(db: SQLiteDatabase, secret: str, email: str) -> tuple[str, dict[str, str]]:
        user_id = f"user_{uuid4().hex}"
        now = utc_now()
        db.run(
            "INSERT INTO users(user_id,email,password_hash,display_name,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (user_id, email, "test-only", "测试账号", now, now),
        )
        token = create_access_token(user_id=user_id, email=email, role="user", secret=secret, expires_in_seconds=300)
        return user_id, {"Authorization": f"Bearer {token}"}

    return provision
