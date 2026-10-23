"""真模型验收（默认跳过）：sentence-transformers 多语言 + 768 维 + 中英混检。

单测默认用 tests/kb_fakes.py 的替身 embedding（快、离线）；这一条只在显式开启时跑，
用来证明「文档说的那个模型」真的能装上、真的是 768 维、真的跨语言可检：

    OPS_AGENT_TEST_REAL_MODEL=1 pytest tests/test_kb_real_model.py -s
"""

from __future__ import annotations

import os
import sqlite3

import pytest

from ops_agent import db, kb

pytestmark = pytest.mark.skipif(
    os.environ.get("OPS_AGENT_TEST_REAL_MODEL") != "1",
    reason="真模型要下载/加载 ~1GB 权重；设 OPS_AGENT_TEST_REAL_MODEL=1 才跑",
)


def test_real_multilingual_model_is_768_dims_and_retrieves_across_languages(tmp_path):
    kb.reset_embedder()
    model = kb._get_model()  # noqa: SLF001 - 验收就是要看真实模型
    assert kb._embedding_dimension(model) == kb.EMBEDDING_DIM == 768  # noqa: SLF001

    path = db.init_db(tmp_path / "ops-agent.db")
    con = sqlite3.connect(path)
    try:
        con.execute("INSERT INTO tenants (id, name) VALUES (1, 'acme')")
        con.commit()
    finally:
        con.close()

    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "nginx.md").write_text(
        "# nginx 502\n\n## 现象\nnginx 返回 502 Bad Gateway，upstream 无响应。\n\n"
        "## 排查\n看 error.log 里的 upstream 报错，确认后端进程在监听。\n",
        encoding="utf-8",
    )
    (docs / "mysql.md").write_text(
        "# mysql 慢查询\n\n## 现象\nmysql CPU 打满，接口 RT 上升。\n",
        encoding="utf-8",
    )

    report = kb.ingest([docs], tenant_id=1, db=path, root=docs)
    assert report.files == 2 and report.chunks >= 2

    # 英文查询命中中文文档：多语言模型的核心价值
    hits = kb.search("how to debug nginx 502 bad gateway", tenant_id=1, k=2, db=path)
    assert hits and hits[0]["source"].startswith("nginx.md#")
    assert hits[0]["similarity"] > 0.4
    print(f"\n真模型 top1：{hits[0]['source']} similarity={hits[0]['similarity']}")
    kb.reset_embedder()
