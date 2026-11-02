"""模型池接口：``/opsapi/models``（全局多套模型，同一时刻只有一条启用）。

依据卡 t_65f20486 与 docs/垂直Agent数据库-SQLite模式.md §模型配置：全局一份模型池、
可配多个、``enabled = 1`` 的那条生效；支持 Anthropic Messages 与 OpenAI Chat Completions
两种协议。**不按租户划分**（单机版与服务器版一致），所以这里的接口都不带 tenant_id 路径参数。

硬边界（与凭证接口同一口径）：

1. **收明文，只回元数据**：响应走 ``response_model`` 白名单序列化（``extra="ignore"``）——
   dict 里多塞了字段也会被丢掉。明文密钥不进响应、不进日志、不进异常栈、不进审计。
2. **4xx 文案只说字段名，不回显请求体**：请求体不走 Pydantic 自动校验——Pydantic 的 422
   会把 ``input``（原始值）写进响应，「多传一个字段」「类型不对」都会把密钥原样吐回客户端。
   这里自己解析 JSON（:func:`_read_object`）。
3. **PATCH 改不了启用状态**：``enabled`` 不在允许的字段里，传了直接 400（卡面口径）——
   这是「请求语义不对」而不是「字段格式不对」，所以和其它 422 校验分开。
   启用/停用走单独的 activate / deactivate 接口。
4. **admin only**：非 admin 一律 403（文案 :data:`auth.FORBIDDEN_DETAIL`），未登录 401
   （全局中间件拦截 ``/opsapi/*``）。
5. **审计记目标标识 + name / protocol / model / 耗时 / token 用量 / 成败**
   （command = ``model.create`` / ``model.update`` / ``model.activate`` /
   ``model.deactivate`` / ``model.delete`` / ``model.test``），
   **不记密钥、不记 prompt 正文**。审计写在 SAVEPOINT 里：写失败不阻断配置本身，
   但显式记 WARNING，不能静默吞掉。
6. **成功与失败都记**：状态变更成功 → ``ok=true``（在**同一条连接**里、原子于变更）；
   失败（4xx / 5xx / 业务异常）→ ``ok=false`` + ``error_kind``，用独立连接记，
   审计写失败绝不掩盖原始错误。

审计行的 ``tenant_id`` 记 ``NULL``（卡 t_4363d4e2 / t_809dd1cf）：``model_configs``
是**系统级**配置，不属于任何租户，所以它的操作是平台级事件。这里的所有审计写入口
都显式 ``is_global=True``，由 :func:`audit.record` 把作用域归一化为 ``NULL``——
**不把操作者所在的租户写进去**。``audit_logs`` 里 ``tenant_id IS NULL`` 的行在
**所有**租户的审计视图里都可见（系统级事件，每个租户都该看得到模型池被谁改过）。
"""

from __future__ import annotations

import json
import logging
import time
from contextlib import contextmanager
from typing import Any, Iterator

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .. import audit, auth, crypto, store
from .. import model_config as mc
from .tenant_scope import scope_connection

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/models", tags=["models"])

#: 审计里的命令名（各一条，审计行不含任何密钥材料）
COMMAND_CREATE = "model.create"
COMMAND_UPDATE = "model.update"
COMMAND_ACTIVATE = "model.activate"
COMMAND_DEACTIVATE = "model.deactivate"
COMMAND_DELETE = "model.delete"
COMMAND_TEST = "model.test"

#: 请求体允许的字段（id / enabled / created_at / updated_at / updated_by / api_key_blob
#: 都不在里面——多传一个都 422，tenant_id 更是系统级配置不存在的概念）
CREATE_FIELDS = ("name", "protocol", "base_url", "model", "api_key", "max_tokens", "temperature")
PATCH_FIELDS = ("name", "protocol", "base_url", "model", "api_key", "max_tokens", "temperature")

#: 字段长度上限（与业务层同一份口径）
MAX_NAME_CHARS = mc.MAX_NAME_CHARS
MAX_URL_CHARS = mc.MAX_URL_CHARS
MAX_MODEL_CHARS = mc.MAX_MODEL_CHARS
MAX_KEY_CHARS = mc.MAX_KEY_CHARS

#: 响应里 sample 的截断长度（卡面口径）
SAMPLE_MAX_CHARS = mc.SAMPLE_MAX_CHARS


# --------------------------------------------------------------------- 响应模型
#
# 白名单序列化：只有这些字段能出去。dict 里万一多塞了东西也会被丢掉——这是「出参永远只有
# 元数据」在代码层的兜底，不靠写代码的人自觉。


class ModelMeta(BaseModel):
    """对外暴露的单条配置元信息——不含密文、不含明文密钥。"""

    model_config = ConfigDict(extra="ignore")

    id: int
    name: str
    protocol: str = Field(..., description="anthropic / openai")
    base_url: str
    model: str
    max_tokens: int | None = None
    temperature: float | None = None
    enabled: bool = Field(..., description="这条是不是当前生效的那一条")
    created_at: str | None = None
    updated_at: str | None = None
    updated_by: int | None = None
    api_key_set: bool = Field(..., description="有没有配密钥")
    api_key_fingerprint: str | None = Field(
        None,
        description=(
            "密文指纹（sha256: + 密文 sha256 前 8 位 hex），只用于在列表里认出「是这一条」；"
            "重新提交密钥后会变（age 每次写新 nonce），不是密钥的哈希"
        ),
    )


class ModelListResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    items: list[ModelMeta]
    active: int | None = Field(
        None, description="当前启用中那条的 id；没有启用任何模型时为 null（合法状态）"
    )


class ModelResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    model: ModelMeta


class ModelDeleteResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    deleted: bool
    id: int
    active: int | None = Field(None, description="删除后当前启用中那条的 id（不自动挑替补）")


class ModelTestResponse(BaseModel):
    """连通性测试结果。

    ``ok`` 表示「请求成功往返、流正常收口」，不代表模型回了可见文本——reasoning 模型
    在小预算内可能只出推理不出正文，那种情况 ``sample`` 为 null。
    失败时 ``ok=false``，``error`` 是可读文案（**不含密钥**）。
    """

    model_config = ConfigDict(extra="ignore")

    ok: bool
    protocol: str
    model: str
    latency_ms: int = Field(..., description="从发出请求到流收口的总耗时（毫秒）")
    sample: str | None = Field(None, description=f"回复正文的前 {SAMPLE_MAX_CHARS} 字符")
    stop_reason: str | None = Field(None, description="归一化后的结束原因")
    usage: dict[str, int | None] | None = Field(None, description="token 用量")
    error: str | None = Field(None, description="失败原因（可读、已脱敏）")
    error_kind: str | None = Field(None, description="错误分类：auth / http / network / ...")


# ------------------------------------------------------------------ 依赖 / 连接


def admin(user: auth.SessionUser = Depends(auth.require_admin)) -> auth.SessionUser:
    """模型池接口的统一守卫：非 admin 403，未登录 401（全局中间件）。"""
    return user


def _audit_tenant(user: auth.SessionUser) -> int | None:
    """模型池是**系统级**配置（``model_configs`` 没有 ``tenant_id``），审计行记 NULL。

    这里**不能**用 :func:`ops_agent.auth.scope_tenant_id`：它在 server 模式下对「没绑租户的
    admin」直接抛 403「不能操作模型配置；请管理员用 ops-agent create-user --tenant-id 指定租户」。
    刚装完、还没走完向导的用户去「设置 → 模型」保存时会撞上这句，看起来像配置报错
    （用户 2026-11-02 反馈）。模型池与租户无关，未绑租户也能配，审计按系统级事件记 NULL。
    """
    return user.tenant_id


@contextmanager
def _connection(user: auth.SessionUser) -> Iterator[store.StoreConnection]:
    """读写连接（卡 t_c5e1bac0 缺陷 B）。

    ``model_configs`` 是**系统级**表（无 ``tenant_id`` 列，不按租户划分），这里的接口是
    admin 的全局管理动作，所以走 :func:`scope_connection` 的 ``cross_tenant=True`` 分支：
    不设租户 GUC，也不要求会话绑租户——配置查询 / 启用 / 删除按全局集合走。SQLite 下
    同样空操作，行为不变。审计写 ``audit_logs`` 时 ``is_global=True``（tenant_id 记 NULL），
    与「模型池是平台级配置」一致。
    """
    try:
        con = store.connect_writable()
    except FileNotFoundError as exc:
        raise auth.DatabaseUnavailable(str(exc)) from exc
    try:
        scope_connection(con, user, cross_tenant=True)
        yield con
    except store.ConstraintViolation as exc:
        # 唯一约束冲突：名字重复，或并发启用撞了部分唯一索引
        raise HTTPException(status_code=409, detail=f"数据约束冲突：{exc}") from exc
    except store.Unavailable as exc:  # 没跑 init-db / 表被删 → 503，不是 401
        raise auth.DatabaseUnavailable(f"{mc.TABLE} 表不可用：{exc}") from exc
    finally:
        con.close()


def _millis(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _not_found(config_id: int) -> HTTPException:
    """各接口同一个 404 文案：不区分「不存在」和「被并发删了」，不泄露存在性。"""
    return HTTPException(status_code=404, detail=f"模型配置不存在：id={config_id}")


def _conflict(config_id: int) -> HTTPException:
    """并发启用撞了部分唯一索引：另一个请求刚刚切换了生效模型，让调用方重试。"""
    return HTTPException(
        status_code=409,
        detail=(
            f"启用失败：同一时刻只能有一条配置生效（id={config_id} 的启用请求与其它请求冲突）。"
            "请刷新列表后重试"
        ),
    )


# ---------------------------------------------------------------- 请求体解析


def _read_object(raw: bytes, *, allowed: tuple[str, ...], action: str) -> dict[str, Any]:
    """请求体 → dict。

    422 文案只说明「哪里不对」，**不回显任何值**：密钥一旦进了 422 的 detail，就等于把明文
    吐回给客户端。
    """
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(status_code=422, detail="请求体必须是 JSON 对象") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="请求体必须是 JSON 对象")

    if "enabled" in payload:
        # 单独判、单独给 400（卡面口径）：启用状态只有 activate / deactivate 能改，
        # 走创建/修改接口是「请求本身不成立」，不是「某个字段格式不对」（那是 422）。
        # 文案只说字段名与出路，不带任何值。
        raise HTTPException(
            status_code=400,
            detail="enabled 不能通过这个接口改：启用/停用请用 activate / deactivate 接口",
        )

    unknown = sorted(str(key) for key in payload if key not in allowed)
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=(
                f"{action} 请求体含不允许的字段：{', '.join(unknown)}"
                f"（只允许 {' / '.join(allowed)}）"
            ),
        )
    return payload


def _text_field(payload: dict[str, Any], field: str, *, limit: int) -> str:
    value = payload.get(field)
    if not isinstance(value, str):
        raise HTTPException(status_code=422, detail=f"{field} 必须是字符串")
    text = value.strip()
    if not text:
        raise HTTPException(status_code=422, detail=f"{field} 不能为空")
    if len(text) > limit:
        raise HTTPException(status_code=422, detail=f"{field} 过长（最多 {limit} 字符）")
    return text


def _protocol_field(payload: dict[str, Any]) -> str:
    text = _text_field(payload, "protocol", limit=32)
    if text not in mc.PROTOCOLS:
        raise HTTPException(
            status_code=422,
            detail=f"protocol 不合法：只支持 {' / '.join(mc.PROTOCOLS)}",
        )
    return text


def _api_key_field(payload: dict[str, Any]) -> str | None:
    """api_key：可选。省略 / null / 空白视同「没给」= 保留原密钥。"""
    value = payload.get("api_key")
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(
            status_code=422, detail="api_key 必须是字符串（省略该字段则保留原密钥）"
        )
    text = value.strip()
    if not text:
        return None
    if len(text) > MAX_KEY_CHARS:
        raise HTTPException(status_code=422, detail=f"api_key 过长（最多 {MAX_KEY_CHARS} 字符）")
    return text


def _max_tokens_field(payload: dict[str, Any]) -> int | None:
    value = payload.get("max_tokens")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise HTTPException(status_code=422, detail="max_tokens 必须是整数或 null")
    if not 1 <= value <= mc.MAX_MAX_TOKENS:
        raise HTTPException(
            status_code=422, detail=f"max_tokens 必须在 1~{mc.MAX_MAX_TOKENS} 之间"
        )
    return value


def _temperature_field(payload: dict[str, Any]) -> float | None:
    value = payload.get("temperature")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HTTPException(status_code=422, detail="temperature 必须是数字或 null")
    number = float(value)
    if not mc.TEMPERATURE_MIN <= number <= mc.TEMPERATURE_MAX:
        raise HTTPException(
            status_code=422,
            detail=f"temperature 必须在 {mc.TEMPERATURE_MIN:g}~{mc.TEMPERATURE_MAX:g} 之间",
        )
    return number


def _patched_text(payload: dict[str, Any], existing: dict[str, Any], field: str, *, limit: int) -> str:
    """PATCH 的一个必填文本字段：没传 = 保留原值，传了 = 覆盖。

    判断「传了没有」用 ``field in payload``，不靠哨兵值——这样 null 也可以明确当成
    「传了个 null」（会被下面的非空校验拦下），不会和「没传」混淆。
    """
    if field not in payload:
        return str(existing[field])
    return _text_field(payload, field, limit=limit)


# ------------------------------------------------------------------------ 审计


def _audit_result(
    *,
    name: str | None = None,
    protocol: str | None = None,
    model: str | None = None,
    target_id: int | None = None,
    latency_ms: int | None = None,
    usage: Any = None,
    ok: bool | None = None,
    error_kind: str | None = None,
    key_submitted: bool | None = None,
) -> str:
    """审计行 result：目标标识 + name / protocol / model / 耗时 / token 用量 / 成败。

    **不记密钥、不记 prompt 正文**（卡面口径）。``ok`` 与 ``error_kind`` 只是给运维一个
    「测通了没有」的信号，不带任何上游原文。``target_id`` 是模型配置的主键：失败时
    （比如 404）配置可能已经不存在，靠它仍能指认出操作对象；name / protocol / model
    只在拿得到的时候才放，失败分支可能只有 target_id。
    """
    payload: dict[str, Any] = {"latency_ms": latency_ms}
    if name is not None:
        payload["name"] = name
    if protocol is not None:
        payload["protocol"] = protocol
    if model is not None:
        payload["model"] = model
    if target_id is not None:
        payload["target_id"] = target_id
    if usage is not None:
        payload["tokens"] = usage
    if ok is not None:
        payload["ok"] = ok
    if error_kind is not None:
        payload["error_kind"] = error_kind
    if key_submitted is not None:
        payload["key_submitted"] = key_submitted
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _record_audit(
    con: store.StoreConnection,
    *,
    user: auth.SessionUser,
    tenant_id: int | None,
    command: str,
    result: str,
) -> None:
    """写审计：写失败不阻断主流程（保存点隔离），但显式记 WARNING。

    这里只调 :func:`audit.record`（append-only 的唯一写路径），审计表的 SQL 不在这里拼。
    ``is_global=True``：模型池是**系统级**配置，不属于任何租户，所以它的操作是平台级
    事件——由 :func:`audit.record` 把作用域归一化为 ``tenant_id IS NULL``，**不把操作者
    所在的租户写进去**（卡 t_63342de0）。``tenant_id`` 参数仍保留，只用于 WARNING 里的
    溯源信息，不参与审计行的租户字段。
    """
    try:
        with con.savepoint("model_config_audit"):
            audit.record(
                con,
                tenant_id=tenant_id,
                user_id=user.user_id,
                command=command,
                result=result,
                is_global=True,
            )
    except store.ACCESS_ERRORS:
        logger.warning(
            "审计日志写入失败：command=%s tenant_id=%s（模型配置操作本身已生效）",
            command,
            tenant_id,
        )


def _error_kind(exc: HTTPException) -> str:
    """把对外状态码收敛成审计里可读的错误分类（不带上游原文）。"""
    return {
        400: "bad_request",
        404: "not_found",
        409: "conflict",
        422: "validation",
        503: "unavailable",
    }.get(exc.status_code, f"http_{exc.status_code}")


def _record_failure(
    *,
    user: auth.SessionUser,
    tenant_id: int | None,
    command: str,
    target_id: int | None,
    exc: HTTPException,
) -> None:
    """记录一次失败审计（独立连接）：写失败只记 WARNING，绝不掩盖原始错误。

    失败分支里原始错误是``HTTPException``（4xx / 5xx / 业务异常），审计写只是补充——
    即使库不可用也绝不能让审计写把原始错误顶掉，所以这里对连接与写入都兜底。
    """
    result = _audit_result(target_id=target_id, ok=False, error_kind=_error_kind(exc))
    try:
        con = store.connect_writable()
    except Exception:  # noqa: BLE001 - 审计写失败绝不掩盖原始错误
        logger.warning("审计日志写入失败：command=%s（模型配置操作已失败）", command)
        return
    try:
        # 模型池是系统级配置，审计行 tenant_id 记 NULL（is_global=True）；连接走
        # cross_tenant 通道，不设租户 GUC（卡 t_c5e1bac0 缺陷 B）。
        scope_connection(con, user, cross_tenant=True)
        _record_audit(
            con,
            user=user,
            tenant_id=tenant_id,
            command=command,
            result=result,
        )
    except Exception:  # noqa: BLE001 - 审计写失败绝不掩盖原始错误
        logger.warning("审计日志写入失败：command=%s（模型配置操作已失败）", command)
    finally:
        con.close()


# ------------------------------------------------------------------ 写入 / 读取


def _do_create(
    *, user: auth.SessionUser, tenant_id: int | None, fields: dict[str, Any]
) -> dict[str, Any]:
    """新增配置（默认 enabled=0，不自动顶掉当前生效那条）+ 落审计。"""
    started = time.perf_counter()
    with _connection(user) as con:
        meta = mc.create(
            con,
            name=fields["name"],
            protocol=fields["protocol"],
            base_url=fields["base_url"],
            model=fields["model"],
            api_key=fields["api_key"],
            max_tokens=fields["max_tokens"],
            temperature=fields["temperature"],
            updated_by=user.user_id,
        )
        _record_audit(
            con,
            user=user,
            tenant_id=tenant_id,
            command=COMMAND_CREATE,
            result=_audit_result(
                name=meta["name"],
                protocol=meta["protocol"],
                model=meta["model"],
                target_id=meta["id"],
                latency_ms=_millis(started),
                key_submitted=fields["api_key"] is not None,
            ),
        )
    return {"model": meta}


def _do_update(
    *, user: auth.SessionUser, tenant_id: int | None, config_id: int, fields: dict[str, Any]
) -> dict[str, Any]:
    """改参数（与可选的密钥轮换）+ 落审计。不动 enabled。"""
    started = time.perf_counter()
    with _connection(user) as con:
        meta = mc.update(
            con,
            config_id=config_id,
            name=fields["name"],
            protocol=fields["protocol"],
            base_url=fields["base_url"],
            model=fields["model"],
            max_tokens=fields["max_tokens"],
            temperature=fields["temperature"],
            api_key=fields["api_key"],
            updated_by=user.user_id,
        )
        _record_audit(
            con,
            user=user,
            tenant_id=tenant_id,
            command=COMMAND_UPDATE,
            result=_audit_result(
                name=meta["name"],
                protocol=meta["protocol"],
                model=meta["model"],
                target_id=meta["id"],
                latency_ms=_millis(started),
                key_submitted=fields["api_key"] is not None,
            ),
        )
    return {"model": meta}


# ------------------------------------------------------------------------ 接口


@router.get(
    "",
    summary="模型池列表（只回元数据，不含密钥）",
    description=(
        "返回全部模型配置（只元信息：id / name / protocol / base_url / model / max_tokens / "
        "temperature / enabled / created_at / updated_at / updated_by / api_key_set / "
        "api_key_fingerprint）与 ``active``（当前启用中那条的 id）。"
        "没有启用任何模型时 ``active`` 为 null——这是合法状态，引擎侧会降级到规则表。"
    ),
    response_model=ModelListResponse,
)
def list_models(admin_user: auth.SessionUser = Depends(admin)) -> dict[str, Any]:
    """全局模型池列表（admin only）。配置很少，不分页。"""
    with _connection(admin_user) as con:
        items, active = mc.list_all(con)
    return {"items": items, "active": active}


@router.post(
    "",
    status_code=201,
    summary="新增模型配置（只收明文，只回元数据）",
    description=(
        "请求体：name（唯一，重复 409）/ protocol（anthropic|openai）/ base_url / model / "
        "api_key 必填；max_tokens / temperature 可选，传 null 表示清空。"
        "age 加密后落库，库里只有密文；**新建默认 enabled=0**，不自动顶掉当前生效那条。"
        "响应只有元信息，不含任何密钥内容。"
    ),
    response_model=ModelResponse,
)
async def create_model(
    request: Request,
    admin_user: auth.SessionUser = Depends(admin),
) -> dict[str, Any]:
    """新增一条模型配置（admin only）。"""
    tenant_id = _audit_tenant(admin_user)
    try:
        payload = _read_object(await request.body(), allowed=CREATE_FIELDS, action="新增模型配置")
        api_key = _api_key_field(payload)
        if not api_key:
            raise HTTPException(status_code=422, detail="api_key 必填（新建配置必须给密钥）")
        fields = {
            "name": _text_field(payload, "name", limit=MAX_NAME_CHARS),
            "protocol": _protocol_field(payload),
            "base_url": _text_field(payload, "base_url", limit=MAX_URL_CHARS),
            "model": _text_field(payload, "model", limit=MAX_MODEL_CHARS),
            "api_key": api_key,
            "max_tokens": _max_tokens_field(payload),
            "temperature": _temperature_field(payload),
        }
        try:
            return await run_in_threadpool(_do_create, user=admin_user, tenant_id=tenant_id, fields=fields)
        except mc.ModelConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except (crypto.IdentityMissing, crypto.CryptoUnavailable) as exc:
            # 系统侧问题：age 密钥文件没生成 / pyrage 缺失。文案里没有请求体的值。
            raise HTTPException(status_code=503, detail=f"age 加密密钥不可用：{exc}") from None
    except HTTPException as exc:
        _record_failure(
            user=admin_user, tenant_id=tenant_id, command=COMMAND_CREATE, target_id=None, exc=exc
        )
        raise


@router.patch(
    "/{config_id}",
    summary="修改模型配置（不改启用状态）",
    description=(
        "改 name / protocol / base_url / model / max_tokens / temperature。"
        "**省略的字段保留原值**；max_tokens / temperature 传 null 表示清空；"
        "api_key 省略 = 保留原密文（指纹不变），传了就是轮换。"
        "``enabled`` 不能通过这个接口改，传了直接 400。"
    ),
    response_model=ModelResponse,
)
async def update_model(
    request: Request,
    config_id: int,
    admin_user: auth.SessionUser = Depends(admin),
) -> dict[str, Any]:
    """改一条模型配置的参数（admin only）。"""
    tenant_id = _audit_tenant(admin_user)
    try:
        payload = _read_object(await request.body(), allowed=PATCH_FIELDS, action="修改模型配置")

        with _connection(admin_user) as con:
            existing = mc.get_meta(con, config_id)
            if existing is None:
                raise _not_found(config_id)
            fields = {
                "name": _patched_text(payload, existing, "name", limit=MAX_NAME_CHARS),
                "protocol": _protocol_field(payload) if "protocol" in payload else str(existing["protocol"]),
                "base_url": _patched_text(payload, existing, "base_url", limit=MAX_URL_CHARS),
                "model": _patched_text(payload, existing, "model", limit=MAX_MODEL_CHARS),
                "max_tokens": (
                    existing["max_tokens"] if "max_tokens" not in payload else _max_tokens_field(payload)
                ),
                "temperature": (
                    existing["temperature"]
                    if "temperature" not in payload
                    else _temperature_field(payload)
                ),
                "api_key": _api_key_field(payload),
            }

        try:
            return await run_in_threadpool(
                _do_update,
                user=admin_user,
                tenant_id=tenant_id,
                config_id=config_id,
                fields=fields,
            )
        except mc.ModelConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except mc.ModelConfigNotFound as exc:
            raise _not_found(config_id) from None
        except (crypto.IdentityMissing, crypto.CryptoUnavailable) as exc:
            raise HTTPException(status_code=503, detail=f"age 加密密钥不可用：{exc}") from None
    except HTTPException as exc:
        _record_failure(
            user=admin_user, tenant_id=tenant_id, command=COMMAND_UPDATE, target_id=config_id, exc=exc
        )
        raise


@router.post(
    "/{config_id}/activate",
    summary="启用这条配置（同事务先把其它行置 0）",
    description=(
        "启用哪条就用哪条：同一事务里先把所有行置 enabled=0，再置本条为 1。"
        "同一时刻最多一条生效，由库级部分唯一索引兜住；并发启用两条时后提交的那条 409。"
        "响应只回元信息。"
    ),
    response_model=ModelResponse,
)
def activate_model(
    config_id: int,
    admin_user: auth.SessionUser = Depends(admin),
) -> dict[str, Any]:
    """启用一条配置（admin only）。"""
    tenant_id = _audit_tenant(admin_user)
    started = time.perf_counter()
    try:
        with _connection(admin_user) as con:
            meta = mc.get_meta(con, config_id)
            if meta is None:
                raise _not_found(config_id)
            try:
                meta = mc.activate(con, config_id=config_id, updated_by=admin_user.user_id)
            except store.ConstraintViolation:
                # 并发启用撞了部分唯一索引。这里必须接 store 的异常而不是 HTTPException：
                # HTTPException 要到 _connection() 退出时才由 ConstraintViolation 转出来，
                # 那时候已经绕过了本处，客户看到的会是裸的「UNIQUE constraint failed」。
                # 启用这个接口上唯一约束只会是这个原因（name 重复发生在 create 接口）。
                # SQLite 后端上这条不可达（同一事务里先让位，索引里永远只有一条）；
                # Postgres 后端可能真的撞到。
                logger.info("启用模型配置冲突：id=%s tenant_id=%s", config_id, tenant_id)
                raise _conflict(config_id) from None
            _record_audit(
                con,
                user=admin_user,
                tenant_id=tenant_id,
                command=COMMAND_ACTIVATE,
                result=_audit_result(
                    name=meta["name"],
                    protocol=meta["protocol"],
                    model=meta["model"],
                    target_id=meta["id"],
                    latency_ms=_millis(started),
                ),
            )
        return {"model": meta}
    except HTTPException as exc:
        _record_failure(
            user=admin_user, tenant_id=tenant_id, command=COMMAND_ACTIVATE, target_id=config_id, exc=exc
        )
        raise


@router.post(
    "/{config_id}/deactivate",
    summary="取消启用这条配置",
    description="允许取消启用——之后就是「没有启用任何模型」的状态，引擎侧降级到规则表。",
    response_model=ModelResponse,
)
def deactivate_model(
    config_id: int,
    admin_user: auth.SessionUser = Depends(admin),
) -> dict[str, Any]:
    """停用一条配置（admin only）。"""
    tenant_id = _audit_tenant(admin_user)
    started = time.perf_counter()
    try:
        with _connection(admin_user) as con:
            meta = mc.get_meta(con, config_id)
            if meta is None:
                raise _not_found(config_id)
            # 置 enabled=0 不会撞部分唯一索引（那行是从索引里出去的），所以这里不需要冲突处理
            meta = mc.deactivate(con, config_id=config_id, updated_by=admin_user.user_id)
            _record_audit(
                con,
                user=admin_user,
                tenant_id=tenant_id,
                command=COMMAND_DEACTIVATE,
                result=_audit_result(
                    name=meta["name"],
                    protocol=meta["protocol"],
                    model=meta["model"],
                    target_id=meta["id"],
                    latency_ms=_millis(started),
                ),
            )
        return {"model": meta}
    except HTTPException as exc:
        _record_failure(
            user=admin_user, tenant_id=tenant_id, command=COMMAND_DEACTIVATE, target_id=config_id, exc=exc
        )
        raise


@router.delete(
    "/{config_id}",
    summary="删除模型配置（删掉启用中那条不自动挑替补）",
    response_model=ModelDeleteResponse,
)
def delete_model(
    config_id: int,
    admin_user: auth.SessionUser = Depends(admin),
) -> dict[str, Any]:
    """删除一条配置（admin only）；不存在的 id 返回 404。"""
    tenant_id = _audit_tenant(admin_user)
    started = time.perf_counter()
    try:
        with _connection(admin_user) as con:
            meta = mc.get_meta(con, config_id)
            if meta is None:
                raise _not_found(config_id)
            if not mc.delete(con, config_id=config_id):
                raise _not_found(config_id)  # 并发删掉了：没删成，记失败审计
            _record_audit(
                con,
                user=admin_user,
                tenant_id=tenant_id,
                command=COMMAND_DELETE,
                result=_audit_result(
                    name=meta["name"],
                    protocol=meta["protocol"],
                    model=meta["model"],
                    target_id=meta["id"],
                    latency_ms=_millis(started),
                ),
            )
            _, active = mc.list_all(con)
        return {"deleted": True, "id": config_id, "active": active}
    except HTTPException as exc:
        _record_failure(
            user=admin_user, tenant_id=tenant_id, command=COMMAND_DELETE, target_id=config_id, exc=exc
        )
        raise


@router.post(
    "/{config_id}/test",
    summary="连通性测试：发一条最小真实请求",
    description=(
        "用这条配置发一条最小真实请求（流式，不发重试），返回 ok / protocol / model / "
        "latency_ms / sample（截断到 120 字符）+ stop_reason / usage / error。"
        "失败时 ok=false，error 是可读文案且**不含密钥**。"
        "配置不是必须启用才能测——测试的是这条配置本身对不对。"
    ),
    response_model=ModelTestResponse,
)
async def test_model(
    config_id: int,
    admin_user: auth.SessionUser = Depends(admin),
) -> dict[str, Any]:
    """连通性测试（admin only）：真发一次请求，不 mock。"""
    tenant_id = _audit_tenant(admin_user)

    with _connection(admin_user) as con:
        row = mc.get_row(con, config_id)
        if row is None:
            raise _not_found(config_id)
        try:
            # 解密单独一步：管理员换了 age 密钥时「配置看起来在、但解不开」必须当场报出来，
            # 不能带着空密钥发一次注定失败的请求。
            config = mc.row_to_config(row)
        except mc.DECRYPT_ERRORS as exc:
            raise HTTPException(status_code=503, detail=f"密钥解密失败：{exc}") from None
        except mc.ModelConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    started = time.perf_counter()
    completion = await mc.test_request(config)
    latency_ms = _millis(started)
    sample = completion.text[:SAMPLE_MAX_CHARS] if completion.text else None

    _record_audit_outside(
        user=admin_user,
        tenant_id=tenant_id,
        command=COMMAND_TEST,
        result=_audit_result(
            name=str(row["name"]),
            protocol=config.protocol,
            model=config.model,
            latency_ms=latency_ms,
            usage=completion.usage.to_dict(),
            ok=completion.ok,
            error_kind=completion.error_kind,
        ),
    )
    return {
        "ok": completion.ok,
        "protocol": config.protocol,
        "model": config.model,
        "latency_ms": latency_ms,
        "sample": sample,
        "stop_reason": completion.stop_reason,
        "usage": completion.usage.to_dict(),
        "error": completion.error,
        "error_kind": completion.error_kind,
    }


def _record_audit_outside(*, user: auth.SessionUser, tenant_id: int | None, command: str, result: str) -> None:
    """连通性测试的审计单独开连接：网络调用耗时长，不占用读配置那条连接。"""
    try:
        con = store.connect_writable()
    except FileNotFoundError:
        # 库在测试过程中被删掉了：审计写不进去，配置也没得读，返回 503 才对
        raise auth.DatabaseUnavailable(f"数据库不存在：{mc.TABLE} 表不可用") from None
    try:
        # 模型池是系统级配置，审计行 tenant_id 记 NULL（is_global=True）；连接走
        # cross_tenant 通道，不设租户 GUC（卡 t_c5e1bac0 缺陷 B）。
        scope_connection(con, user, cross_tenant=True)
        _record_audit(con, user=user, tenant_id=tenant_id, command=command, result=result)
    except store.Unavailable as exc:
        raise auth.DatabaseUnavailable(f"{mc.TABLE} 表不可用：{exc}") from exc
    finally:
        con.close()
