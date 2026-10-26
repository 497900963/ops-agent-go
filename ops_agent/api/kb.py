"""知识库检索接口：``GET /opsapi/kb/search``。

文档口径：
- docs/垂直Agent开发方案.md §知识库（RAG）：知识库是产品三大件之一（界面 + 知识库 + 排查能力），
  内容为运维 SOP、脚本库、脱敏案例；**共享，不按租户隔离**（2026-10-26 用户定）——
  所有客户 / 业务分组共用同一套 SOP 与案例，运维的经验本来就该复用；
- docs/垂直Agent数据库-SQLite模式.md §表结构：kb_chunks(content, embedding FLOAT[768],
  tenant_id, source)——``tenant_id`` 列保留但**不再参与过滤**（vec0 虚拟表改结构成本高），
  入库统一写共享池 ``tenant_id = 0``。

鉴权口径：仍需登录（``auth.current_user``），但**不再从会话取租户做过滤**——
单租户实例只有一个客户、多租户实例里运维也要看全客户的 SOP，两个「未绑定租户」
的账号（单机版默认 admin、没建租户就建的号）同样能查。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query

from .. import auth, kb

router = APIRouter(prefix="/kb", tags=["kb"])

#: 单次检索最多返回多少条（再大对 RAG 上下文没意义，还会拖慢响应）
MAX_K = 20


@router.get("/search", summary="知识库检索：top-k chunk + 来源（全库共享，不按租户过滤）")
def search(
    q: str = Query(..., min_length=1, max_length=2000, description="查询语句（中英文都行）"),
    k: int = Query(5, ge=1, le=MAX_K, description=f"返回条数（1-{MAX_K}）"),
    user: auth.SessionUser = Depends(auth.current_user),
) -> dict[str, object]:
    """返回 ``hits``：每条含 chunk 正文、``source``（``<路径>#L起-L止``）、距离与余弦相似度。

    ``shared`` 固定为 ``true``，明示这个接口检索的是共享知识库；单条 hit 里的
    ``tenant_id`` 只是 kb_chunks 列的原值（共享池与迁移后的行都是 0），不代表过滤条件。

    ``user`` 只用来把关「必须登录」（未登录 401）：不再从会话取 tenant_id 做过滤，
    但也不能因此放开匿名访问。
    """
    try:
        hits = kb.search(q, k=k)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except kb.KnowledgeBaseUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except kb.EmbeddingUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"embedding 不可用：{exc}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {"query": q, "k": k, "shared": True, "hits": hits}
