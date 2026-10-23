"""知识库验收：kb_chunks(vec0) + 多语言 embedding + 分块入库 + 按租户检索。

依据：
- docs/垂直Agent数据库-SQLite模式.md §表结构
  ``CREATE VIRTUAL TABLE kb_chunks USING vec0(content TEXT, embedding FLOAT[768],
   tenant_id INTEGER, source TEXT)``
- docs/垂直Agent开发方案.md §知识库（RAG）
  「sqlite-vec」「sentence-transformers 多语言模型」「分块质量比向量库更重要」

测试用确定性替身 embedding（tests/kb_fakes.py），真模型在 tests/test_kb_real_model.py 里
用环境变量开关跑，避免每次跑单测都下载 1GB 权重。
"""

from __future__ import annotations

import re
import sqlite3

import numpy as np
import pytest

import kb_fakes
from ops_agent import db, kb, vector

NGINX_DOC = """# nginx 502 排查

## 现象
nginx 返回 502 Bad Gateway，upstream 无响应，错误日志里有 connect() failed。

## 排查步骤
1. tail -n 200 /var/log/nginx/error.log 看 upstream 报错。
2. ss -lntp 确认后端进程还在监听。
3. 检查 upstream keepalive 与 proxy_read_timeout 配置。

## 处置
重启后端服务，再确认端口监听恢复、502 消失。
"""

MYSQL_DOC = """# mysql 慢查询

## 现象
mysql CPU 打满，接口 RT 上升。

## 步骤
1. SHOW FULL PROCESSLIST 看长事务。
2. 打开 slow_query_log 抓慢 SQL。
3. 对慢 SQL 加索引，回滚未提交事务。
"""

DISK_DOC = """# 磁盘满

## 现象
disk 使用率 100%，写日志报 No space left on device。

## 步骤
1. df -h 定位分区。
2. du -sh /var/log/* 找大文件。
3. 清理过期日志，配置 logrotate。
"""


def _write_docs(root) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "nginx.md").write_text(NGINX_DOC, encoding="utf-8")
    (root / "mysql.md").write_text(MYSQL_DOC, encoding="utf-8")
    (root / "disk.md").write_text(DISK_DOC, encoding="utf-8")


@pytest.fixture()
def kb_db(tmp_path, monkeypatch):
    """独立库 + 两个租户（tenant_id 过滤的验收前提）。"""
    kb_fakes.install(monkeypatch)
    path = db.init_db(tmp_path / "ops-agent.db")
    con = sqlite3.connect(path)
    try:
        con.executemany(
            "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)",
            [(1, "acme", "2026-10-23"), (2, "globex", "2026-10-23")],
        )
        con.commit()
    finally:
        con.close()
    return path


@pytest.fixture()
def docs(tmp_path):
    root = tmp_path / "docs"
    _write_docs(root)
    return root


# ------------------------------------------------------- 表结构：vec0 + 文档列名


def test_kb_chunks_is_vec0_with_doc_columns(kb_db):
    con = vector.connect(kb_db, readonly=True)
    try:
        ddl = con.execute("SELECT sql FROM sqlite_master WHERE name = 'kb_chunks'").fetchone()[0]
        columns = [row["name"] for row in con.execute("PRAGMA table_info(kb_chunks)")]
    finally:
        con.close()

    assert ddl.startswith("CREATE VIRTUAL TABLE kb_chunks USING vec0(")
    assert "FLOAT[768]" in ddl
    assert columns == ["rowid", "content", "embedding", "tenant_id", "source"]


def test_embedding_column_enforces_768_dims(kb_db):
    con = vector.connect(kb_db)
    try:
        with pytest.raises(sqlite3.OperationalError) as excinfo:
            con.execute(
                "INSERT INTO kb_chunks(content, embedding, tenant_id, source) VALUES (?, ?, ?, ?)",
                ("x", np.zeros(4, dtype=np.float32).tobytes(), 1, "a.md#L1-L1"),
            )
        assert "768" in str(excinfo.value)
    finally:
        con.close()


def test_init_db_is_idempotent_for_kb_chunks(kb_db):
    db.init_db(kb_db)
    db.init_db(kb_db)
    con = vector.connect(kb_db, readonly=True)
    try:
        assert con.execute("SELECT count(*) FROM kb_chunks").fetchone()[0] == 0
    finally:
        con.close()


def test_embedding_dim_constant_matches_doc():
    assert kb.EMBEDDING_DIM == 768
    assert "FLOAT[768]" in kb.KB_SCHEMA_SQL


# ------------------------------------------------------------------- 分块


def test_chunk_short_doc_is_single_chunk_with_full_line_range():
    chunks = kb.chunk_text("# 标题\n\n一句话。\n")
    assert len(chunks) == 1
    assert chunks[0].start_line == 1
    assert chunks[0].end_line == 3
    assert "一句话。" in chunks[0].text


def test_chunk_long_doc_covers_every_line_without_gaps():
    paragraphs = [f"## 小节 {i}\n" + ("排查步骤说明。" * 20) for i in range(12)]
    text = "\n\n".join(paragraphs)
    chunks = kb.chunk_text(text, max_chars=300, overlap_chars=60)

    assert len(chunks) > 1
    assert all(len(chunk.text) <= 300 for chunk in chunks)

    covered: set[int] = set()
    for chunk in chunks:
        covered.update(range(chunk.start_line, chunk.end_line + 1))
    non_blank = {i for i, line in enumerate(text.split("\n"), start=1) if line.strip()}
    assert non_blank <= covered  # 没有一行正文被漏掉


def test_chunk_short_paragraphs_overlap_between_chunks():
    paragraphs = [f"## 小节 {i}\n" + "排查步骤。" * 5 for i in range(12)]
    text = "\n\n".join(paragraphs)
    chunks = kb.chunk_text(text, max_chars=100, overlap_chars=60)

    assert len(chunks) > 1
    assert all(len(chunk.text) <= 100 for chunk in chunks)
    for previous, current in zip(chunks, chunks[1:]):
        assert current.start_line <= previous.end_line  # 相邻块共享尾部段落（上下文不断）


def test_chunk_splits_single_huge_paragraph_by_sentence():
    text = "。".join(f"第{i}步检查服务状态" for i in range(80)) + "。"
    chunks = kb.chunk_text(text, max_chars=200, overlap_chars=40)
    assert len(chunks) > 1
    assert all(len(chunk.text) <= 200 for chunk in chunks)
    # 全部内容都进了库（没被截断丢字）
    joined = "".join(chunk.text for chunk in chunks)
    assert "第0步" in joined and "第79步" in joined


def test_chunk_empty_text_yields_nothing():
    assert kb.chunk_text("") == []
    assert kb.chunk_text("   \n\n  ") == []


@pytest.mark.parametrize("kwargs", [{"max_chars": 0}, {"max_chars": 100, "overlap_chars": 100}])
def test_chunk_rejects_bad_params(kwargs):
    with pytest.raises(ValueError):
        kb.chunk_text("abc", **kwargs)


# --------------------------------------------------------------- 入库 / 溯源


def test_ingest_writes_chunks_with_traceable_source(kb_db, docs):
    report = kb.ingest([docs], tenant_id=1, db=kb_db, root=docs)
    assert report.files == 3
    assert report.chunks >= 3

    con = vector.connect(kb_db, readonly=True)
    try:
        rows = con.execute("SELECT source, content, tenant_id FROM kb_chunks").fetchall()
    finally:
        con.close()

    assert len(rows) == report.chunks
    assert {row["tenant_id"] for row in rows} == {1}
    assert len({row["source"] for row in rows}) == len(rows)  # source 唯一，可精确定位

    for row in rows:
        relative, _, line_range = row["source"].partition("#")
        assert relative in {"nginx.md", "mysql.md", "disk.md"}
        match = re.fullmatch(r"L(\d+)-L(\d+)", line_range)
        assert match, row["source"]
        start, end = int(match.group(1)), int(match.group(2))
        assert 1 <= start <= end
        file_lines = set((docs / relative).read_text(encoding="utf-8").splitlines())
        # chunk 的每一行都能在源文件里找到 → source 真的能回溯
        assert set(row["content"].splitlines()) <= file_lines


def test_ingest_replaces_old_chunks_of_the_same_source(kb_db, docs):
    first = kb.ingest([docs / "nginx.md"], tenant_id=1, db=kb_db, root=docs)
    assert first.chunks > 0

    (docs / "nginx.md").write_text("# nginx 502\n\n一句话版本。\n", encoding="utf-8")
    second = kb.ingest([docs / "nginx.md"], tenant_id=1, db=kb_db, root=docs)
    assert second.replaced == first.chunks

    con = vector.connect(kb_db, readonly=True)
    try:
        sources = [row[0] for row in con.execute("SELECT source FROM kb_chunks")]
    finally:
        con.close()
    assert len(sources) == second.chunks  # 旧块删干净了，没有重复


def test_ingest_rerun_keeps_siblings_when_names_have_like_wildcards(kb_db, tmp_path):
    """``_``/``%`` 是 LIKE 通配符：重导 ``a_b.md`` 不能把 ``a.b.md`` / ``a-b.md`` 的块删掉。

    source 的「同前缀」必须是精确字符串匹配；否则一次目录重导会静默丢掉同目录
    兄弟文件的 chunk（``nginx_502.md`` 的删除条件会命中 ``nginx-502.md`` 的行）。
    """
    root = tmp_path / "docs"
    root.mkdir()
    names = {
        "nginx_502.md": "# nginx_502\n\n下划线版：upstream 超时，看 error.log。\n",
        "nginx-502.md": "# nginx-502\n\n连字符版：connection refused，看后端监听。\n",
        "nginx.502.md": "# nginx.502\n\n点号版：502 消失，回滚配置。\n",
        "case_001.md": "# case_001\n\n脱敏案例 A：ssh 登录被拒。\n",
        "case.001.md": "# case.001\n\n脱敏案例 B：docker 磁盘满。\n",
    }
    for name, body in names.items():
        (root / name).write_text(body, encoding="utf-8")

    first = kb.ingest([root], tenant_id=1, db=kb_db, root=root)
    assert first.replaced == 0  # 空库：不该有「替换旧块」

    second = kb.ingest([root], tenant_id=1, db=kb_db, root=root)
    assert second.chunks == first.chunks == len(names)
    assert second.replaced == first.chunks

    con = vector.connect(kb_db, readonly=True)
    try:
        sources = sorted(row[0] for row in con.execute("SELECT source FROM kb_chunks"))
    finally:
        con.close()
    assert len(sources) == second.chunks
    assert {source.partition("#")[0] for source in sources} == set(names)  # 每个文件都在


def test_ingest_same_file_for_another_tenant_keeps_both(kb_db, docs):
    kb.ingest([docs / "nginx.md"], tenant_id=1, db=kb_db, root=docs)
    kb.ingest([docs / "nginx.md"], tenant_id=2, db=kb_db, root=docs)

    con = vector.connect(kb_db, readonly=True)
    try:
        counts = dict(con.execute("SELECT tenant_id, count(*) FROM kb_chunks GROUP BY tenant_id"))
    finally:
        con.close()
    assert set(counts) == {1, 2}
    assert counts[1] == counts[2]


def test_ingest_requires_existing_tenant(kb_db, docs):
    with pytest.raises(ValueError, match="tenant_id"):
        kb.ingest([docs], tenant_id=99, db=kb_db, root=docs)


def test_ingest_missing_path_is_reported(kb_db, tmp_path):
    with pytest.raises(FileNotFoundError):
        kb.ingest([tmp_path / "nope"], tenant_id=1, db=kb_db, root=tmp_path)


def test_ingest_skips_files_without_text(kb_db, tmp_path):
    empty = tmp_path / "empty.md"
    empty.write_text("\n\n", encoding="utf-8")
    report = kb.ingest([empty], tenant_id=1, db=kb_db, root=tmp_path)
    assert report.files == 0
    assert report.skipped and report.skipped[0][0] == "empty.md"


# ------------------------------------------------------------------- 检索


def test_search_returns_top_k_with_source_and_similarity(kb_db, docs):
    kb.ingest([docs], tenant_id=1, db=kb_db, root=docs)

    hits = kb.search("mysql 慢查询", tenant_id=1, k=2, db=kb_db)
    assert 1 <= len(hits) <= 2
    top = hits[0]
    assert top["source"].startswith("mysql.md#")
    assert "mysql" in top["content"].lower()
    assert set(top) == {"rowid", "content", "source", "tenant_id", "distance", "similarity"}
    assert top["tenant_id"] == 1
    assert -1.0 <= top["similarity"] <= 1.0
    assert top["distance"] == pytest.approx(0.0, abs=1e-6)  # 替身 embedding：完全命中


def test_search_is_filtered_by_tenant_id(kb_db, docs):
    kb.ingest([docs], tenant_id=1, db=kb_db, root=docs)

    assert kb.search("nginx", tenant_id=2, k=5, db=kb_db) == []  # 别家租户看不到
    assert kb.search("nginx", tenant_id=1, k=5, db=kb_db) != []


def test_search_never_crosses_tenants_even_with_same_content(kb_db, docs):
    kb.ingest([docs], tenant_id=1, db=kb_db, root=docs)
    kb.ingest([docs], tenant_id=2, db=kb_db, root=docs)

    for tenant_id in (1, 2):
        hits = kb.search("disk 磁盘满", tenant_id=tenant_id, k=10, db=kb_db)
        assert hits
        assert {hit["tenant_id"] for hit in hits} == {tenant_id}


def test_search_k_limits_result_count(kb_db, docs):
    kb.ingest([docs], tenant_id=1, db=kb_db, root=docs)
    assert len(kb.search("nginx mysql disk", tenant_id=1, k=1, db=kb_db)) == 1


def test_search_rejects_empty_query_and_bad_k(kb_db):
    with pytest.raises(ValueError):
        kb.search("   ", tenant_id=1, k=5, db=kb_db)
    with pytest.raises(ValueError):
        kb.search("nginx", tenant_id=1, k=0, db=kb_db)


def test_search_without_kb_table_reports_unavailable(tmp_path, monkeypatch):
    kb_fakes.install(monkeypatch)
    path = tmp_path / "bare.db"
    con = sqlite3.connect(path)  # 只有空库，没有 kb_chunks
    con.close()
    with pytest.raises(kb.KnowledgeBaseUnavailable):
        kb.search("nginx", tenant_id=1, k=5, db=path)


# ------------------------------------------------------------------- CLI 入口


def test_cli_exposes_kb_commands():
    from ops_agent.cli import build_parser

    parser = build_parser()
    actions = {a.dest: a for a in parser._actions if a.dest == "command"}  # noqa: SLF001
    choices = set(actions["command"].choices)
    assert {"kb-ingest", "kb-search"} <= choices


def test_cli_kb_ingest_rejects_unknown_tenant(kb_db, docs, capsys):
    from ops_agent.cli import kb_ingest_command

    code = kb_ingest_command([str(docs)], tenant_id=99, db=str(kb_db), root=str(docs))
    assert code == 2
    assert "tenant_id" in capsys.readouterr().err
