"""服务 / 业务应用资产（services / service_links）数据层（看板卡 t_d2700c9e / t_8aee534e）。

前端 `/apps` 页的数据源，接口挂在 ``/opsapi/services*``；字段口径以
``web/lib/api.ts:587-660`` 为准（返回结构必须对得上，前端不改）。

依据：
- 卡面 DDL：``services(id, tenant_id, name, kind, env, owner, health_url,
  log_paths(JSON 数组文本), notes, created_at, updated_at, archived_at)``；
  ``service_links(id, tenant_id, service_id, kind, server_id, container,
  target_service_id, target_name, target_host, target_port, log_path, note)``。

硬边界：
1. **每个函数都必须传 ``tenant_id``**，且所有 SQL 都带 ``WHERE tenant_id = ?``——
   租户隔离在数据层就成立，不依赖上层记得加条件（跨租户的 id 一律当「不存在」→ 404）。
2. **服务是租户作用域实体**：Postgres 下两张表都挂 ``tenant_id = current_tenant_id()``
   RLS，连接由接口层 :func:`ops_agent.api.tenant_scope.scope_connection` 设租户上下文。
3. **同租户下「未归档的 name」唯一**（部分唯一索引）：重名 → :class:`ServiceNameConflict`
   （对外 409）；归档后原名字可复用。
4. **软删**：``archived_at`` 置非 NULL 即归档，默认列表 / 详情不返回；
   ``?include_archived=1`` 才看得到（可见性由接口层定）。
5. **跨租户引用**：``service_links`` 指向别的租户的 server / service → 404
   （:class:`LinkTargetNotFound`，不泄露存在性）。
6. **本层不写审计**：与 ``ops_agent.environments`` 同分工（服务是业务资产登记，
   不是高危管理动作；审计由接口层按需追加）。

SQL 集中在 :class:`ops_agent.store.ServiceRepository`（两条后端各一份实现），
本模块只做组合与领域判断（存在性 / 查重 / 跨租户校验 / 字段组装），不拼 SQL。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from . import store

__all__ = [
    "TABLE",
    "LINKS_TABLE",
    "NAME_MAX_LENGTH",
    "KINDS",
    "ENVS",
    "ServiceNotFound",
    "ServiceNameConflict",
    "LinkTargetNotFound",
    "connect",
    "normalize_name",
    "list_services",
    "get_service",
    "create_service",
    "update_service",
    "archive_service",
    "add_link",
    "remove_link",
    "link_targets_owned",
]

TABLE = "services"
LINKS_TABLE = "service_links"

#: 显示名长度上限（库里没有长度约束，接口层挡住超长字符串）
NAME_MAX_LENGTH = 128

#: ``kind`` 建议值（前端 datalist 只给建议，不锁死值域——这里是校验时的白名单口径：
#: 非空即可，不强制落在建议值里）
KINDS: tuple[str, ...] = ("api", "web", "worker", "gateway", "cron")

#: ``env`` 建议值（同上，非空即可）
ENVS: tuple[str, ...] = ("prod", "staging", "dev")


class ServiceNotFound(LookupError):
    """服务不存在，或不属于当前租户，或已归档（对外都是 404，不泄露存在性）。"""


class ServiceNameConflict(LookupError):
    """同租户下「未归档的 name」已被占用（对外 409）。"""


class LinkTargetNotFound(LookupError):
    """link 目标（server / service）不属于当前租户（对外 404，不泄露存在性）。"""


def connect(path: str | None = None) -> store.StoreConnection:
    """租户作用域的读写连接（SQLite / Postgres 通用）。

    服务是租户作用域表：Postgres 下 RLS 谓词是 ``tenant_id = current_tenant_id()``，
    连接拿到后由接口层 :func:`~ops_agent.api.tenant_scope.scope_connection` 设租户上下文。
    SQLite 没有 RLS，``connect_writable`` 即租户隔离（应用层 WHERE）。

    库不存在时抛 ``FileNotFoundError``，由接口层转 503。
    """
    return store.get_store(path=path).connect_writable()


def normalize_name(value: object) -> str:
    """服务名口径：去首尾空白后必须非空。接口层校验与数据层查重共用这一份。"""
    if not isinstance(value, str):
        raise ValueError("name 必须是字符串")
    text = value.strip()
    if not text:
        raise ValueError("name 不能为空（去空白后仍为空）")
    return text


def normalize_kind(value: object) -> str:
    """``kind`` 口径：非空字符串（不强制落在建议值里，前端 datalist 只给提示）。"""
    if not isinstance(value, str):
        raise ValueError("kind 必须是字符串")
    text = value.strip()
    if not text:
        raise ValueError("kind 不能为空（去空白后仍为空）")
    return text


def normalize_env(value: object) -> str:
    """``env`` 口径：非空字符串。"""
    if not isinstance(value, str):
        raise ValueError("env 必须是字符串")
    text = value.strip()
    if not text:
        raise ValueError("env 不能为空（去空白后仍为空）")
    return text


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


# ------------------------------------------------------------------------ 字段组装
#
# 前端字段口径（web/lib/api.ts）：
# - ServiceRow：id / name / kind / env / health_url / health_status / dep_counts /
#   updated_at；
# - ServiceDetail = ServiceRow + created_at / log_paths / servers / services / middleware。
# ``health_status`` 依赖 t_10b04ab7 的探测接口（未落地），这里恒为 None（前端据此隐藏
# 探活按钮）。``dep_counts`` 是依赖数（servers / services / middleware），列表页一次聚合取出。


def _list_row(service: dict[str, Any], counts: dict[str, int]) -> dict[str, Any]:
    """列表行：ServiceRow 形状（前端直接消费）。"""
    return {
        "id": int(service["id"]),
        "name": service["name"],
        "kind": service["kind"],
        "env": service["env"],
        "health_url": service.get("health_url"),
        "health_status": None,
        "dep_counts": {
            "servers": int(counts.get("servers", 0)),
            "services": int(counts.get("services", 0)),
            "middleware": int(counts.get("middleware", 0)),
        },
        "updated_at": service.get("updated_at"),
    }


def _detail(
    service: dict[str, Any],
    details: dict[str, list[dict[str, Any]]],
    counts: dict[str, int],
) -> dict[str, Any]:
    """详情：ServiceDetail 形状（列表行 + 依赖明细）。"""
    row = _list_row(service, counts)
    row["created_at"] = service.get("created_at")
    row["log_paths"] = list(service.get("log_paths") or [])
    row["servers"] = [
        {
            "server_id": int(s["server_id"]),
            "server_name": s.get("server_name"),
            "host": s.get("host"),
            "port": int(s.get("port") or 0),
            "container_name": s.get("container_name"),
        }
        for s in details.get("servers", [])
    ]
    row["services"] = [
        {
            "id": int(s["id"]),
            "name": s.get("name"),
            "kind": s.get("kind"),
        }
        for s in details.get("services", [])
    ]
    row["middleware"] = [
        {
            "id": m.get("id"),
            "name": m.get("name"),
            "host": m.get("host"),
            "port": int(m.get("port") or 0),
        }
        for m in details.get("middleware", [])
    ]
    return row


# ------------------------------------------------------------------------ 读


def list_services(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    kind: str | None = None,
    env: str | None = None,
    q: str | None = None,
    limit: int = 100,
    offset: int = 0,
    include_archived: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """本租户的服务列表（默认不含已归档）。

    返回 ``(rows, total)``：``rows`` 是 ServiceRow 形状的列表（已带 ``dep_counts``），
    ``total`` 是与同一组过滤对应的总行数（翻页用）。
    """
    repo = store.get_store().services
    total = repo.count(
        con,
        tenant_id=tenant_id,
        kind=kind,
        env=env,
        q=q,
        include_archived=include_archived,
    )
    services = repo.list_page(
        con,
        tenant_id=tenant_id,
        kind=kind,
        env=env,
        q=q,
        limit=limit,
        offset=offset,
        include_archived=include_archived,
    )
    if not services:
        return [], total
    counts = repo.link_counts(
        con,
        tenant_id=tenant_id,
        service_ids=[int(s["id"]) for s in services],
    )
    return [_list_row(s, counts.get(int(s["id"]), {})) for s in services], total


def get_service(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    service_id: int,
    include_archived: bool = False,
) -> dict[str, Any] | None:
    """按 id 取一个本租户服务（带依赖明细）；跨租户 / 不存在 / 已归档都返回 None。"""
    repo = store.get_store().services
    service = repo.get(
        con,
        tenant_id=tenant_id,
        service_id=service_id,
        include_archived=include_archived,
    )
    if service is None:
        return None
    counts = repo.link_counts(con, tenant_id=tenant_id, service_ids=[int(service["id"])])
    details = repo.link_details(con, tenant_id=tenant_id, service_id=int(service["id"]))
    return _detail(service, details, counts.get(int(service["id"]), {}))


# ------------------------------------------------------------------------ 写


def link_targets_owned(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    server_ids: list[int],
    service_ids: list[int],
) -> None:
    """校验 link 目标都属于本租户；任一跨租户 → :class:`LinkTargetNotFound`（404）。

    只对**非空**集合校验（空集合不用查）。重复 id 不重复查（set 去重）。
    """
    repo = store.get_store().services
    if server_ids:
        owned = repo.own_servers(con, tenant_id=tenant_id, server_ids=server_ids)
        missing = [i for i in set(int(x) for x in server_ids) if i not in owned]
        if missing:
            raise LinkTargetNotFound(f"服务器不存在或不属于当前租户：id={sorted(missing)}")
    if service_ids:
        owned = repo.own_services(con, tenant_id=tenant_id, service_ids=service_ids)
        missing = [i for i in set(int(x) for x in service_ids) if i not in owned]
        if missing:
            raise LinkTargetNotFound(f"服务不存在或不属于当前租户：id={sorted(missing)}")


def _to_link_rows(
    servers: list[dict[str, Any]],
    service_ids: list[int],
    middleware: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """把前端输入转成 ``service_links`` 行的字段子集（不含 id / tenant_id / service_id）。"""
    rows: list[dict[str, Any]] = []
    for s in servers:
        rows.append(
            {
                "kind": "server",
                "server_id": int(s["server_id"]),
                "container": s.get("container_name"),
            }
        )
    for sid in service_ids:
        rows.append({"kind": "service", "target_service_id": int(sid)})
    for m in middleware:
        rows.append(
            {
                "kind": "middleware",
                "target_name": m.get("name"),
                "target_host": m.get("host"),
                "target_port": m.get("port"),
            }
        )
    return rows


def create_service(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    name: str,
    kind: str,
    env: str,
    health_url: str | None = None,
    log_paths: list[str] | None = None,
    owner: str | None = None,
    notes: str | None = None,
    servers: list[dict[str, Any]] | None = None,
    service_ids: list[int] | None = None,
    middleware: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """新建服务（含依赖），返回 ServiceDetail 形状。

    唯一性由库级部分唯一索引兜底（撞唯一抛
    :class:`~ops_agent.store.ConstraintViolation`，接口层转 409）；
    跨租户 link 目标 → :class:`LinkTargetNotFound`（404）。
    """
    servers = servers or []
    service_ids = service_ids or []
    middleware = middleware or []
    repo = store.get_store().services
    # 跨租户校验在插入前（事务内），失败不落任何行
    link_targets_owned(
        con,
        tenant_id=tenant_id,
        server_ids=[int(s["server_id"]) for s in servers],
        service_ids=[int(i) for i in service_ids],
    )

    now = _now()
    service = repo.insert(
        con,
        tenant_id=int(tenant_id),
        name=normalize_name(name),
        kind=normalize_kind(kind),
        env=normalize_env(env),
        owner=owner,
        health_url=health_url,
        log_paths=list(log_paths or []),
        notes=notes,
        created_at=now,
        updated_at=now,
    )
    link_rows = _to_link_rows(servers, service_ids, middleware)
    if link_rows:
        repo.replace_links(
            con,
            tenant_id=int(tenant_id),
            service_id=int(service["id"]),
            links=link_rows,
        )
    created = get_service(con, tenant_id=int(tenant_id), service_id=int(service["id"]))
    if created is None:  # pragma: no cover - 插入后立刻读不到只可能是库被换掉
        raise RuntimeError("服务写入后读取失败")
    return created


def update_service(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    service_id: int,
    changes: dict[str, Any],
) -> dict[str, Any]:
    """局部更新**未归档**服务（含依赖），返回 ServiceDetail 形状。

    ``changes`` 只含要改的字段（``name`` / ``kind`` / ``env`` / ``owner`` /
    ``health_url`` / ``log_paths`` / ``notes``），以及可选的 ``servers`` /
    ``service_ids`` / ``middleware``（三个里出现任一即整批替换依赖）。
    不存在 / 已归档 → :class:`ServiceNotFound`（404）；跨租户 link 目标 →
    :class:`LinkTargetNotFound`（404）；重名 → 库级 :class:`ConstraintViolation`（409）。
    """
    repo = store.get_store().services
    existing = repo.get(con, tenant_id=int(tenant_id), service_id=int(service_id))
    if existing is None:
        raise ServiceNotFound(f"服务不存在：id={service_id}")

    update: dict[str, Any] = {}
    for key in ("name", "kind", "env", "owner", "health_url", "log_paths", "notes"):
        if key in changes:
            update[key] = changes[key]
    if "name" in update:
        update["name"] = normalize_name(update["name"])
    if "kind" in update:
        update["kind"] = normalize_kind(update["kind"])
    if "env" in update:
        update["env"] = normalize_env(update["env"])
    update["updated_at"] = _now()

    has_links = any(k in changes for k in ("servers", "service_ids", "middleware"))
    if has_links:
        servers = changes.get("servers") or []
        service_ids = changes.get("service_ids") or []
        middleware = changes.get("middleware") or []
        link_targets_owned(
            con, tenant_id=int(tenant_id),
            server_ids=[int(s["server_id"]) for s in servers],
            service_ids=[int(i) for i in service_ids],
        )

    updated = repo.update(
        con,
        tenant_id=int(tenant_id),
        service_id=int(service_id),
        changes=update,
    )
    if updated is None:
        raise ServiceNotFound(f"服务不存在或已归档：id={service_id}")

    if has_links:
        link_rows = _to_link_rows(servers, service_ids, middleware)
        repo.replace_links(
            con,
            tenant_id=int(tenant_id),
            service_id=int(service_id),
            links=link_rows,
        )

    result = get_service(con, tenant_id=int(tenant_id), service_id=int(service_id))
    if result is None:  # pragma: no cover
        raise ServiceNotFound(f"服务不存在：id={service_id}")
    return result


def archive_service(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    service_id: int,
    archived_at: str | None = None,
) -> dict[str, Any]:
    """软删：置 ``archived_at``，返回被归档服务的基本信息。

    不存在 / 已归档 → :class:`ServiceNotFound`（404）。
    """
    repo = store.get_store().services
    existing = repo.get(con, tenant_id=int(tenant_id), service_id=int(service_id))
    if existing is None:
        raise ServiceNotFound(f"服务不存在或已归档：id={service_id}")
    if not repo.archive(
        con,
        tenant_id=int(tenant_id),
        service_id=int(service_id),
        archived_at=archived_at or _now(),
    ):  # pragma: no cover - 事务内被并发删掉
        raise ServiceNotFound(f"服务不存在或已归档：id={service_id}")
    return {
        "id": int(service_id),
        "name": existing["name"],
        "archived_at": archived_at or _now(),
    }


# ------------------------------------------------------------------------ 依赖（独立管理）


def add_link(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    service_id: int,
    kind: str,
    server_id: int | None = None,
    container: str | None = None,
    target_service_id: int | None = None,
    target_name: str | None = None,
    target_host: str | None = None,
    target_port: int | None = None,
    log_path: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """给一条服务追加一条依赖。服务不存在 / 已归档 → :class:`ServiceNotFound`；
    跨租户 link 目标 → :class:`LinkTargetNotFound`。"""
    repo = store.get_store().services
    existing = repo.get(con, tenant_id=int(tenant_id), service_id=int(service_id))
    if existing is None:
        raise ServiceNotFound(f"服务不存在或已归档：id={service_id}")
    if kind == "server":
        link_targets_owned(
            con, tenant_id=int(tenant_id), server_ids=[server_id] if server_id else [], service_ids=[]
        )
    elif kind == "service":
        link_targets_owned(
            con, tenant_id=int(tenant_id),
            server_ids=[],
            service_ids=[target_service_id] if target_service_id else [],
        )
    return repo.add_link(
        con,
        tenant_id=int(tenant_id),
        service_id=int(service_id),
        link={
            "kind": kind,
            "server_id": server_id,
            "container": container,
            "target_service_id": target_service_id,
            "target_name": target_name,
            "target_host": target_host,
            "target_port": target_port,
            "log_path": log_path,
            "note": note,
        },
    )


def remove_link(
    con: store.StoreConnection,
    *,
    tenant_id: int,
    service_id: int,
    link_id: int,
) -> dict[str, Any]:
    """删除一条服务的依赖。服务不存在 / 已归档 → :class:`ServiceNotFound`；
    link 不存在或不属于该服务 → :class:`LinkTargetNotFound`（404，不泄露存在性）。"""
    repo = store.get_store().services
    existing = repo.get(con, tenant_id=int(tenant_id), service_id=int(service_id))
    if existing is None:
        raise ServiceNotFound(f"服务不存在或已归档：id={service_id}")
    if not repo.remove_link(
        con,
        tenant_id=int(tenant_id),
        service_id=int(service_id),
        link_id=int(link_id),
    ):
        raise LinkTargetNotFound(f"依赖不存在：link_id={link_id}")
    return {"id": int(link_id), "service_id": int(service_id)}
