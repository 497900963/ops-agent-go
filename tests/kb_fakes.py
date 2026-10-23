"""测试替身：确定性 embedding（不下载模型、不跑 torch）。

用关键词计数做向量：``nginx`` / ``mysql`` / ``disk`` / ``ssh`` / ``docker`` 各占一维，
归一化后 L2 距离就等于「关键词分布差异」，检索排序可精确断言。
"""

from __future__ import annotations

import numpy as np

from ops_agent import kb

KEYWORDS = ("nginx", "mysql", "disk", "ssh", "docker")


def fake_embed(texts) -> np.ndarray:
    matrix = np.zeros((len(texts), kb.EMBEDDING_DIM), dtype=np.float32)
    for row, text in enumerate(texts):
        lowered = text.lower()
        for col, keyword in enumerate(KEYWORDS):
            matrix[row, col] = float(lowered.count(keyword))
        norm = float(np.linalg.norm(matrix[row]))
        if norm:
            matrix[row] /= norm
        else:
            # 全零向量与任何向量等距，给个固定基准方向，排序才确定
            matrix[row, len(KEYWORDS)] = 1.0
    return matrix


def install(monkeypatch) -> None:
    """把 ``kb.embed_texts`` 换成替身（search/ingest 都在调用时取模块全局，替换即生效）。"""
    monkeypatch.setattr(kb, "embed_texts", fake_embed)
