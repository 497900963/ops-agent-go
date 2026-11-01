"""知识库（RAG）：kb_chunks 向量表 + 多语言 embedding + 检索。

依据：
- docs/垂直Agent开发方案.md §知识库（RAG）
  「向量库 MVP 用 **sqlite-vec**；Embedding：**sentence-transformers 多语言模型**；
   内容：运维 SOP、脚本库、故障排查案例（脱敏）；**分块质量比选哪个向量库更重要**。」
- docs/垂直Agent数据库-SQLite模式.md §表结构
  ``CREATE VIRTUAL TABLE kb_chunks USING vec0(content TEXT, embedding FLOAT[768],
   tenant_id INTEGER, source TEXT);``

**共享，不按租户隔离**（看板卡 t_2c93395a，docs/垂直Agent开发方案.md §知识库）：
所有客户 / 业务分组共用同一套 SOP 与案例——运维的经验本来就该复用；单机版里就是
「这个运维的 SOP 库」，服务器版里就是「这个客户的 SOP 库」。入库统一写共享池
``tenant_id = 0``，检索不带 ``tenant_id`` 条件。``kb_chunks.tenant_id`` 列**保留**
（vec0 虚拟表改结构成本高）但不再参与任何过滤；老库的历史 chunk 由
:func:`migrate_to_shared` 归到共享池。

表结构**逐字照文档**：不额外建 documents/chunks 影子表，chunk 正文与来源都在
kb_chunks 里；``source`` 形如 ``sop/nginx-502.md#L12-L38``，可直接回溯到原文件的行范围。

分工：
- :func:`chunk_text`  —— 分块（按段落聚合，句末标点兜底，块间重叠）；
- :func:`embed_texts` —— sentence-transformers 多语言模型，768 维，L2 归一化；
- :func:`ingest`      —— 目录/文件 → 分块 → 向量化 → 入共享池（同 source 重导自动替换）；
- :func:`search`      —— 全库 top-k 检索（跨租户，不按 tenant_id 过滤）；
- :func:`migrate_to_shared` —— 老库升级：把已有 chunk 的 tenant_id 统一改成共享池。
"""

from __future__ import annotations

import os
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Sequence

from . import vector

__all__ = [
    "EMBEDDING_DIM",
    "SHARED_TENANT_ID",
    "DEFAULT_MODEL",
    "CHUNK_MAX_CHARS",
    "CHUNK_OVERLAP_CHARS",
    "KB_SCHEMA_SQL",
    "KB_INSTALL_HINT",
    "Chunk",
    "IngestReport",
    "KnowledgeBaseUnavailable",
    "EmbeddingUnavailable",
    "ensure_schema",
    "connect",
    "chunk_text",
    "model_name",
    "embed_texts",
    "reset_embedder",
    "ingest",
    "migrate_to_shared",
    "search",
]

#: 向量维度：与文档 DDL 的 ``embedding FLOAT[768]`` 硬绑定
EMBEDDING_DIM = 768

#: 共享池的 tenant_id 值：入库统一写 0，检索不按它过滤（卡 t_2c93395a）。
#: 列本身保留——vec0 虚拟表改结构成本高，留着不碍事，以后要拆租户也不用重建表。
SHARED_TENANT_ID = 0

#: sentence-transformers 多语言模型（768 维，中英混检；可用 OPS_AGENT_EMBED_MODEL 覆盖）
DEFAULT_MODEL = "sentence-transformers/paraphrase-multilingual-mpnet-base-v2"

#: 分块参数：500 字符 ≈ 一段 SOP 小节；80 字符重叠保住跨块的上下文
CHUNK_MAX_CHARS = 500
CHUNK_OVERLAP_CHARS = 80

#: 入库的文本后缀（SOP / 脚本说明 / 脱敏案例）
TEXT_SUFFIXES = frozenset({".md", ".markdown", ".txt", ".rst"})

#: 文档 §表结构 原文 DDL（只把 FLOAT[768] 写成常量，其余一字不改）
KB_SCHEMA_SQL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS kb_chunks USING vec0("
    f"content TEXT, embedding FLOAT[{EMBEDDING_DIM}], tenant_id INTEGER, source TEXT)"
)

#: 缺知识库依赖时的统一提示（卡 t_321f4af1：torch/sentence-transformers/numpy 挪进 [kb] extra，
#: 核心安装默认不拉它们）。CLI 与 /opsapi/knowledge* 都拿这一句回给用户。
KB_INSTALL_HINT = "知识库未安装：pip install 'ops-agent[kb]'"

Embedder = Callable[[Sequence[str]], "np.ndarray"]


class KnowledgeBaseUnavailable(RuntimeError):
    """知识库当前不可用。

    两类触发：
    - ``kb_chunks`` 还没建（没跑 ``ops-agent init-db``）；
    - 知识库重依赖没装（torch / sentence-transformers / numpy，卡 t_321f4af1 起挪进
      ``[kb]`` extra）——缺依赖时 :func:`_np` / :func:`embed_texts` 抛这个并带上
      :data:`KB_INSTALL_HINT`，让用户一条命令补上。
    """


class EmbeddingUnavailable(RuntimeError):
    """embedding 模型不可用（模型名写错 / 没下载下来 / 维度不匹配）。"""


def _kb_dependency_error() -> KnowledgeBaseUnavailable:
    """缺知识库重依赖的异常：带可读的安装提示，接口层转 503、CLI 转退出码 2。"""
    return KnowledgeBaseUnavailable(KB_INSTALL_HINT)


def _np():
    """延迟导入 numpy：核心安装不含 ``[kb]`` extra 时也能 ``import ops_agent``。

    只在本模块真正要做向量运算（入库 / 检索 / 编码）时才 import；缺了就抛
    :class:`KnowledgeBaseUnavailable`（带 :data:`KB_INSTALL_HINT`），不在 import 期炸掉整个包。
    """
    try:
        import numpy as np
    except ImportError as exc:  # pragma: no cover - 依赖缺失时的兜底
        raise _kb_dependency_error() from exc
    return np


# --------------------------------------------------------------------- 表 / 连接


def ensure_schema(con) -> None:
    """建 kb_chunks（vec0 虚拟表）。幂等：已存在则什么都不做。

    调用方必须已经在连接上装载了 sqlite-vec（用 :func:`connect` 或 ``vector.connect``）。
    """
    con.execute(KB_SCHEMA_SQL)


def connect(path: str | Path | None = None, *, readonly: bool = False):
    """打开库 + 装载 sqlite-vec；写连接顺手保证 kb_chunks 存在。"""
    con = vector.connect(path, readonly=readonly)
    if not readonly:
        ensure_schema(con)
        con.commit()
    return con


def _table_exists(con) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'kb_chunks'"
    ).fetchone()
    return row is not None


# ------------------------------------------------------------------- embedding


_model_lock = threading.Lock()
_model = None


def model_name() -> str:
    """embedding 模型名：``OPS_AGENT_EMBED_MODEL`` 优先，默认多语言 768 维模型。"""
    return os.environ.get("OPS_AGENT_EMBED_MODEL") or DEFAULT_MODEL


def _embedding_dimension(model) -> int:
    """取模型输出维度（sentence-transformers 6.x 改了方法名，两个都兼容）。"""
    for attr in ("get_embedding_dimension", "get_sentence_embedding_dimension"):
        getter: Callable[[], int] | None = getattr(model, attr, None)
        if callable(getter):
            value = int(getter())
            if value:
                return value
    raise EmbeddingUnavailable(f"模型 {model_name()} 拿不到输出维度")


def _quiet_transformers() -> None:
    """关掉 transformers 的加载进度条/INFO 日志：CLI 输出要干净，能进管道。"""
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
    try:
        from transformers.utils import logging as hf_logging

        hf_logging.set_verbosity_error()
        hf_logging.disable_progress_bar()
    except Exception:  # pragma: no cover - 版本差异，静默即可
        pass


def _get_model():
    """懒加载 sentence-transformers 模型（进程内单例；首次会下载/读缓存）。"""
    global _model
    if _model is not None:
        return _model
    with _model_lock:
        if _model is not None:
            return _model
        _quiet_transformers()
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:  # pragma: no cover - 依赖缺失时的兜底
            # 卡 t_321f4af1：重依赖挪进 [kb] extra，缺了统一给可读安装提示（不是裸 ImportError）。
            raise _kb_dependency_error() from exc
        name = model_name()
        try:
            loaded = SentenceTransformer(name)
        except Exception as exc:  # 模型名写错 / 无网络且无本地缓存
            raise EmbeddingUnavailable(f"embedding 模型加载失败（{name}）：{exc}") from exc

        dim = _embedding_dimension(loaded)
        if dim != EMBEDDING_DIM:
            raise EmbeddingUnavailable(
                f"模型 {name} 是 {dim} 维，但 kb_chunks 的 embedding 是 FLOAT[{EMBEDDING_DIM}]；"
                "请换 768 维多语言模型（如 intfloat/multilingual-e5-base）"
            )
        _model = loaded
        return _model


def reset_embedder() -> None:
    """测试钩子：丢掉已加载的模型（等价于进程重启）。"""
    global _model
    with _model_lock:
        _model = None


def embed_texts(texts: Sequence[str]) -> np.ndarray:
    """把文本编码成 ``(n, 768)`` 的 float32 矩阵，L2 归一化（点积即余弦相似度）。

    缺 ``[kb]`` extra 时 :func:`_np` / :func:`_get_model` 抛 :class:`KnowledgeBaseUnavailable`
    （带 :data:`KB_INSTALL_HINT`）——核心安装不拉 torch/sentence-transformers，也能 ``import ops_agent``。
    """
    np = _np()
    items = list(texts)
    if not items:
        return np.zeros((0, EMBEDDING_DIM), dtype=np.float32)
    model = _get_model()
    matrix = model.encode(
        items,
        normalize_embeddings=True,
        convert_to_numpy=True,
        show_progress_bar=False,
    )
    matrix = np.asarray(matrix, dtype=np.float32)
    if matrix.ndim != 2 or matrix.shape[1] != EMBEDDING_DIM:  # pragma: no cover - 模型自带维度守卫
        raise EmbeddingUnavailable(f"embedding 维度异常：{matrix.shape}，期望 (n, {EMBEDDING_DIM})")
    return matrix


def embedding_to_blob(row: Sequence[float] | np.ndarray) -> bytes:
    """sqlite-vec 要的是 float32 小端字节串（每维 4 字节，共 3072 字节）。"""
    np = _np()
    arr = np.asarray(row, dtype=np.float32).reshape(-1)
    if arr.size != EMBEDDING_DIM:
        raise ValueError(f"向量维度 {arr.size} != {EMBEDDING_DIM}")
    return arr.tobytes()


# ---------------------------------------------------------------------- 分块


@dataclass(frozen=True)
class Chunk:
    """一个入库单元：正文 + 在原文件里的行范围（source 可溯源）。"""

    text: str
    start_line: int
    end_line: int


@dataclass(frozen=True)
class _Unit:
    text: str
    start_line: int
    end_line: int


_SENTENCE_END = "。！？；!?;…"


def _paragraph_units(lines: list[str]) -> list[_Unit]:
    """按空行切段：连续非空行 = 一段，保留原始行号。"""
    units: list[_Unit] = []
    buf: list[str] = []
    start = 0
    for lineno, line in enumerate(lines, start=1):
        if line.strip():
            if not buf:
                start = lineno
            buf.append(line.rstrip())
        elif buf:
            units.append(_Unit("\n".join(buf), start, lineno - 1))
            buf = []
    if buf:
        units.append(_Unit("\n".join(buf), start, len(lines)))
    return units


def _split_line(line: str, max_chars: int) -> list[str]:
    """把超长行按句末标点切开；单句仍超长时硬切。"""
    if len(line) <= max_chars:
        return [line] if line.strip() else []
    pieces: list[str] = []
    buf = ""
    for char in line:
        buf += char
        if char in _SENTENCE_END and len(buf) >= max_chars // 2:
            pieces.append(buf)
            buf = ""
    if buf:
        pieces.append(buf)

    out: list[str] = []
    for piece in pieces:
        while len(piece) > max_chars:
            out.append(piece[:max_chars])
            piece = piece[max_chars:]
        if piece.strip():
            out.append(piece)
    return [p for p in (s.strip() for s in out) if p]


def _split_unit(unit: _Unit, max_chars: int) -> list[_Unit]:
    """段落超长时拆成句子级单元（行号取句子所在行）。"""
    if len(unit.text) <= max_chars:
        return [unit]
    pieces: list[_Unit] = []
    for offset, line in enumerate(unit.text.split("\n")):
        lineno = unit.start_line + offset
        for sentence in _split_line(line, max_chars):
            pieces.append(_Unit(sentence, lineno, lineno))

    # 句子再合并回接近 max_chars 的块，避免碎成一堆短句
    merged: list[_Unit] = []
    for piece in pieces:
        if merged and len(merged[-1].text) + 1 + len(piece.text) <= max_chars:
            prev = merged[-1]
            merged[-1] = _Unit(f"{prev.text}\n{piece.text}", prev.start_line, piece.end_line)
        else:
            merged.append(piece)
    return merged


def chunk_text(
    text: str,
    *,
    max_chars: int = CHUNK_MAX_CHARS,
    overlap_chars: int = CHUNK_OVERLAP_CHARS,
) -> list[Chunk]:
    """把一篇文档切成带行范围的 chunk。

    策略（文档：「分块质量比选哪个向量库更重要」）：
    1. 先按空行切段（SOP 小节 / 脚本注释块天然以空行分隔）；
    2. 超长段落按句末标点拆句，再合并到接近 ``max_chars``；
    3. 贪心装块，块间保留 ``overlap_chars`` 以内的尾部段落做重叠，跨块上下文不断。
    """
    if max_chars <= 0:
        raise ValueError("max_chars 必须为正")
    if overlap_chars < 0 or overlap_chars >= max_chars:
        raise ValueError("overlap_chars 必须 >= 0 且 < max_chars")
    if not text or not text.strip():
        return []

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    units: list[_Unit] = []
    for para in _paragraph_units(lines):
        units.extend(_split_unit(para, max_chars))

    chunks: list[Chunk] = []
    current: list[_Unit] = []
    size = 0

    for unit in units:
        add = len(unit.text) + (1 if current else 0)
        if current and size + add > max_chars:
            chunks.append(
                Chunk(
                    text="\n".join(u.text for u in current),
                    start_line=current[0].start_line,
                    end_line=current[-1].end_line,
                )
            )
            # 重叠：从尾部倒着留整段，但必须保证下一段还能放进来（否则会原地打转）
            carry: list[_Unit] = []
            carry_size = 0
            for prev in reversed(current):
                extra = len(prev.text) + (1 if carry else 0)
                if carry_size + extra > overlap_chars:
                    break
                carry.insert(0, prev)
                carry_size += extra
            while carry and carry_size + len(unit.text) + 1 > max_chars:
                carry_size -= len(carry[0].text) + (1 if len(carry) > 1 else 0)
                carry.pop(0)
            current = carry
            size = carry_size
            add = len(unit.text) + (1 if current else 0)
        current.append(unit)
        size += add

    if current:
        chunks.append(
            Chunk(
                text="\n".join(u.text for u in current),
                start_line=current[0].start_line,
                end_line=current[-1].end_line,
            )
        )
    return chunks


# ---------------------------------------------------------------------- 入库


@dataclass
class IngestReport:
    """入库结果（CLI 打印 / 调用方判断用）。"""

    files: int = 0
    chunks: int = 0
    replaced: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)


def _iter_files(paths: Iterable[str | Path], suffixes: frozenset[str] = TEXT_SUFFIXES):
    for raw in paths:
        p = Path(raw).expanduser()
        if p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and child.suffix.lower() in suffixes:
                    yield child
        elif p.is_file():
            yield p
        else:
            raise FileNotFoundError(f"路径不存在：{p}")


def _source_path(file: Path, root: Path) -> str:
    """source 前缀：相对 root 的路径（跨目录可溯源）；不在 root 下就退回文件名。"""
    try:
        return file.resolve().relative_to(root).as_posix()
    except ValueError:
        return file.name


def _like_escape(text: str) -> str:
    """转义 LIKE 的通配符：文件名里的 `_` / `%` 必须当普通字符。

    不转义时 ``a_b.md#%`` 会匹配到 ``a.b.md#…`` / ``a-b.md#…``，重导一个文件会把同目录
    兄弟文件的 chunk 一起删掉（静默丢数据）。
    """
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _batched(items: list, size: int) -> Iterable[list]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def ingest(
    paths: Iterable[str | Path],
    *,
    tenant_id: int = SHARED_TENANT_ID,
    db: str | Path | None = None,
    root: str | Path | None = None,
    max_chars: int = CHUNK_MAX_CHARS,
    overlap_chars: int = CHUNK_OVERLAP_CHARS,
    embed: Embedder | None = None,
    batch_size: int = 32,
) -> IngestReport:
    """文档导入：目录/文件 → 分块 → embedding → 写 kb_chunks **共享池**。

    - 知识库是共享资源（卡 t_2c93395a）：``tenant_id`` 参数**被忽略**，行一律写
      ``tenant_id = 0``；不校验租户是否存在，也不按租户分池——传了别的值也不会报错；
    - ``source`` 写成 ``<相对路径>#L<起>-L<止>``，一条结果能点回原文件的具体行；
    - 同一 ``source`` 前缀重导时先删旧行再插新行（改文档不会留下过期 chunk）；前缀按
      **精确字符串**匹配（LIKE 通配符已转义），``a_b.md`` 不会误删 ``a.b.md`` / ``a-b.md``；
      删除条件也不带 ``tenant_id``，老库里按租户存的同名块会被一次重导清干净；
    - 全程单库单事务/文件：半途失败不会留下「只导了一半」的文件。
    """
    # 缺 [kb] extra 时先炸（带可读提示），再碰库——核心安装没有 numpy 也能跑其它功能。
    np = _np()
    # tenant_id 故意不取值：知识库是共享资源，保留参数只为兼容老调用方（排查引擎等）。
    from .db import init_db  # 延迟导入：db 依赖 kb.ensure_schema，顶层会成环

    target = init_db(db) if db is not None else init_db()
    embed = embed or embed_texts
    root_path = Path(root).expanduser().resolve() if root is not None else Path.cwd()

    report = IngestReport()
    con = connect(target)
    con.execute("PRAGMA foreign_keys=ON")
    try:
        for file in _iter_files(list(paths)):
            rel = _source_path(file, root_path)
            try:
                raw = file.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                report.skipped.append((rel, f"读不了：{exc}"))
                continue

            chunks = chunk_text(raw, max_chars=max_chars, overlap_chars=overlap_chars)
            if not chunks:
                report.skipped.append((rel, "没有可入库的文本"))
                continue

            vectors = np.asarray(embed([c.text for c in chunks]), dtype=np.float32)
            if vectors.shape != (len(chunks), EMBEDDING_DIM):
                raise ValueError(
                    f"embedding 返回 {vectors.shape}，期望 ({len(chunks)}, {EMBEDDING_DIM})"
                )

            try:
                deleted = con.execute(
                    "DELETE FROM kb_chunks WHERE rowid IN "
                    "(SELECT rowid FROM kb_chunks WHERE source LIKE ? ESCAPE '\\')",
                    (f"{_like_escape(rel)}#%",),
                ).rowcount
                for batch_start in range(0, len(chunks), batch_size):
                    con.executemany(
                        "INSERT INTO kb_chunks(content, embedding, tenant_id, source) "
                        "VALUES (?, ?, ?, ?)",
                        [
                            (
                                chunk.text,
                                embedding_to_blob(vectors[i]),
                                SHARED_TENANT_ID,
                                f"{rel}#L{chunk.start_line}-L{chunk.end_line}",
                            )
                            for i, chunk in enumerate(
                                chunks[batch_start : batch_start + batch_size], start=batch_start
                            )
                        ],
                    )
                con.commit()
            except Exception:
                con.rollback()
                raise

            report.files += 1
            report.chunks += len(chunks)
            report.replaced += max(0, deleted)
    finally:
        con.close()
    return report


def migrate_to_shared(db: str | Path | None = None) -> int:
    """老库升级：把 ``kb_chunks`` 里所有非共享租户的 chunk 归到共享池（``tenant_id = 0``）。

    依据 docs/垂直Agent开发方案.md §知识库：知识库改为共享后，历史 chunk 仍留在
    各自的 ``tenant_id`` 上，检索一旦去掉租户过滤就必须先把它们挪出来，否则
    「迁移前 A 租户的 chunk」在共享池里根本查不到。

    - vec0 虚拟表不支持 ``UPDATE``，只能「读出来 → 按条件删 → 原样回写」；
      embedding 是 3072 字节的 float32 blob，逐字节搬运，不重新向量化；
    - 两条写语句要么一起提交、要么一起回滚：中途失败不会留下「删了没写回去」的半库；
    - 幂等：没有非共享行时是空操作（只多一次 count 查询），重复执行不丢数据；
    - 库不存在直接抛 :class:`FileNotFoundError`，和检索口径一致，不顺手建空库。
    """
    con = connect(db)
    try:
        if not _table_exists(con):
            return 0
        rows = con.execute(
            "SELECT rowid, content, embedding, source FROM kb_chunks WHERE tenant_id != ? "
            "ORDER BY rowid",
            (SHARED_TENANT_ID,),
        ).fetchall()
        if not rows:
            return 0
        try:
            con.execute("DELETE FROM kb_chunks WHERE tenant_id != ?", (SHARED_TENANT_ID,))
            con.executemany(
                "INSERT INTO kb_chunks(content, embedding, tenant_id, source) "
                "VALUES (?, ?, ?, ?)",
                [
                    (row["content"], bytes(row["embedding"]), SHARED_TENANT_ID, row["source"])
                    for row in rows
                ],
            )
            con.commit()
        except Exception:
            con.rollback()
            raise
        return len(rows)
    finally:
        con.close()


# ---------------------------------------------------------------------- 检索


def _similarity(distance: float) -> float:
    """L2 距离 → 余弦相似度（向量已 L2 归一化：|a-b|² = 2 - 2cos）。"""
    value = 1.0 - (float(distance) ** 2) / 2.0
    return round(max(-1.0, min(1.0, value)), 6)


def search(
    query: str,
    *,
    tenant_id: int = SHARED_TENANT_ID,
    k: int = 5,
    db: str | Path | None = None,
    embed: Embedder | None = None,
) -> list[dict]:
    """top-k 检索：**全库召回**（跨租户），返回 chunk 正文与来源。

    知识库是共享资源（卡 t_2c93395a）：SQL 里没有 ``tenant_id`` 条件，``tenant_id``
    入参**被忽略**——排查引擎等老调用方还按租户传值，忽略而不是报错，避免一次改动
    把别的模块改崩。

    返回项：``rowid`` / ``content`` / ``source`` / ``tenant_id`` / ``distance`` / ``similarity``。
    ``source`` 形如 ``sop/nginx-502.md#L12-L38``，即「文件 + 行范围」；``tenant_id``
    是列的原值（共享池与迁移后的行都是 0，未迁移的老行仍是原来的租户 id），
    只作元数据回显，不代表过滤结果。
    """
    # 缺 [kb] extra 时先炸（带可读提示）——接口层转 503、CLI 转退出码 2，不白屏。
    np = _np()
    # tenant_id 故意不取值：知识库是共享资源，保留参数只为兼容老调用方（排查引擎等）。
    text = (query or "").strip()
    if not text:
        raise ValueError("query 不能为空")
    if int(k) <= 0:
        raise ValueError("k 必须为正整数")
    embed = embed or embed_texts

    con = connect(db, readonly=True)
    try:
        if not _table_exists(con):
            raise KnowledgeBaseUnavailable("kb_chunks 不存在：先执行 ops-agent init-db")
        blob = embedding_to_blob(np.asarray(embed([text]), dtype=np.float32)[0])
        try:
            rows = con.execute(
                "SELECT rowid, content, source, tenant_id, distance FROM kb_chunks "
                "WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                (blob, int(k)),
            ).fetchall()
        except sqlite3.Error as exc:
            raise KnowledgeBaseUnavailable(f"kb_chunks 检索失败：{exc}") from exc
    finally:
        con.close()

    return [
        {
            "rowid": int(row["rowid"]),
            "content": row["content"],
            "source": row["source"],
            "tenant_id": int(row["tenant_id"]),
            "distance": float(row["distance"]),
            "similarity": _similarity(row["distance"]),
        }
        for row in rows
    ]
