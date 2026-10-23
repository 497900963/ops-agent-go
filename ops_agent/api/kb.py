"""知识库检索接口：``GET /opsapi/kb/search``。

文档口径：
- docs/垂直Agent开发方案.md §知识库（RAG）：知识库是产品三大件之一（界面 + 知识库 + 排查能力），
  内容为运维 SOP、脚本库、脱敏案例；
- docs/垂直Agent数据库-SQLite模式.md §表结构：kb_chunks(content, embedding FLOAT[768],
  tenant_id, source) —— 检索必须带 ``tenant_id`` 过滤，多租户之间不串数据。

租户来源：**会话**（``auth.current_user``），不接受前端传 tenant_id ——
与 ``/opsapi/auth/me``、``/opsapi/servers`` 同一口径，避免越权读别家知识库。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query

from .. import auth, kb

router = APIRouter(prefix="/kb", tags=["kb"])

#: 单次检索最多返回多少条（再大对 RAG 上下文没意义，还会拖慢响应）
MAX_K = 20


@router.get("/search", summary="知识库检索：top-k chunk + 来源，按会话租户过滤")
def search(
    q: str = Query(..., min_length=1, max_length=2000, description="查询语句（中英文都行）"),
    k: int = Query(5, ge=1, le=MAX_K, description=f"返回条数（1-{MAX_K}）"),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """返回 ``hits``：每条含 chunk 正文、``source``（``<路径>#L起-L止``）、距离与余弦相似度。"""
    tenant_id = user.tenant_id
    if tenant_id is None:
        # 没有租户就无法隔离：宁可拒绝，也不能跨租户兜底检索
        raise HTTPException(status_code=400, detail="当前账号未绑定租户，无法检索知识库（管理员用 create-user --tenant-id 指定）")

    try:
        hits = kb.search(q, tenant_id=int(tenant_id), k=k)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except kb.KnowledgeBaseUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except kb.EmbeddingUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"embedding 不可用：{exc}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {"query": q, "k": k, "tenant_id": int(tenant_id), "hits": hits}
