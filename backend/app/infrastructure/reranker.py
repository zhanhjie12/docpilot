"""用本地 Cross Encoder 为查询与候选片段逐对打分。"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from app.core.config import BACKEND_ROOT, Settings


class LocalCrossEncoderReranker:
    """按需加载本地权重，并在请求与后台任务之间复用同一个模型。"""

    def __init__(self, model_name: str, *, device: str = "cpu") -> None:
        self.model_name = model_name
        self.device = device
        self._model: Any | None = None
        self._lock = threading.Lock()

    def rank(self, query: str, passages: Sequence[str]) -> list[float]:
        """限制每批推理的大小，逐对返回单一相关性分数。"""
        if not passages:
            return []
        with self._lock:
            if self._model is None:
                from sentence_transformers import CrossEncoder

                # 请求期间只读已下载的权重，避免冷启动触发网络下载。
                self._model = CrossEncoder(
                    self.model_name,
                    device=self.device,
                    max_length=512,
                    trust_remote_code=False,
                    local_files_only=True,
                    model_kwargs={"use_safetensors": True},
                )
            scores = self._model.predict(
                [(query, passage) for passage in passages],
                batch_size=8,
                show_progress_bar=False,
                convert_to_numpy=True,
            )
        if scores.ndim != 1:
            raise ValueError("Reranker model must return one score per pair")
        return scores.tolist()


def create_reranker(settings: Settings) -> LocalCrossEncoderReranker | None:
    """空模型名关闭重排。显式相对路径以 backend 目录为基准。"""
    model_name = settings.rerank_model.strip()
    if not model_name:
        return None
    model_path = Path(model_name)
    if not model_path.is_absolute() and model_name.startswith(("./", ".\\", "../", "..\\")):
        model_name = str((BACKEND_ROOT / model_path).resolve())
    return LocalCrossEncoderReranker(model_name, device=settings.rerank_device)
