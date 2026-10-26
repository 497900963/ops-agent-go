"""模型池业务层：全局多套模型配置，同一时刻只有 ``enabled = 1`` 的那一条生效。

依据 docs/垂直Agent数据库-SQLite模式.md §模型配置（用户 2026-10-26 定）：

- **全局一份模型池，可配多个，启用哪个用哪个**——不按租户划分。单机版与服务器版一致，
  客户服务器上也是「一套系统一个模型池」，所以 ``model_configs`` 表里没有 ``tenant_id``；
- **同一时刻最多一条生效**：部分唯一索引 ``ux_model_configs_enabled`` 在库级兜住，
  并发启用两条时后提交的那条撞索引回滚（对外 409）；
- **密钥进库，但库里只有密文**：复用 :mod:`ops_agent.crypto` 的 age 加密，
  与 ``credentials.encrypted_blob`` 同一套密钥管理；
- **数据访问走仓储层**（卡 t_04f83b09 的 ``store``）：本模块只调语义方法，不拼 SQL。

明文只活一瞬：接口收明文 → :func:`encrypt_api_key` → 落库 → 丢弃；
:func:`row_to_config` 解出来的 :class:`ops_agent.llm.base.ModelConfig` 只用于
**这一次**模型调用。明文不进日志、不进审计、不进任何响应体。

本模块只做「配置 + 协议适配 + 连通性测试」，**不把模型接进排查流程**
（那是下一张卡；:func:`active_config` 留的就是那条卡的读取入口，读不到时返回 None）。
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Mapping

from . import crypto, llm, store
from .llm.base import TEST_TIMEOUTS, Completion, ModelConfig as ModelConfigData

__all__ = [
    "TABLE",
    "META_FIELDS",
    "FINGERPRINT_PREFIX",
    "FINGERPRINT_LENGTH",
    "PROTOCOLS",
    "MAX_NAME_CHARS",
    "MAX_URL_CHARS",
    "MAX_MODEL_CHARS",
    "MAX_KEY_CHARS",
    "MAX_MAX_TOKENS",
    "TEMPERATURE_MIN",
    "TEMPERATURE_MAX",
    "TEST_SYSTEM",
    "TEST_MESSAGES",
    "TEST_PROMPT_MAX_TOKENS",
    "SAMPLE_MAX_CHARS",
    "DECRYPT_ERRORS",
    "ModelConfigNotFound",
    "ModelConfigError",
    "now",
    "api_key_fingerprint",
    "validate_protocol",
    "validate_text",
    "validate_base_url",
    "validate_max_tokens",
    "validate_temperature",
    "encrypt_api_key",
    "decrypt_api_key",
    "to_meta",
    "row_to_config",
    "list_all",
    "get_meta",
    "get_row",
    "find_by_name",
    "create",
    "update",
    "activate",
    "deactivate",
    "delete",
    "active_config",
    "test_request",
]

#: 模型池表名（系统级配置，没有 tenant_id）
TABLE = "model_configs"

#: 对外可见的元信息字段（**白名单**）：响应体只从 :func:`to_meta` 出，多一个字段都进不来
META_FIELDS: tuple[str, ...] = (
    "id",
    "name",
    "protocol",
    "base_url",
    "model",
    "max_tokens",
    "temperature",
    "enabled",
    "created_at",
    "updated_at",
    "updated_by",
    "api_key_set",
    "api_key_fingerprint",
)

#: 协议值域与库级 CHECK、llm 适配层共用一份（不在这复述，避免三份口径漂移）
PROTOCOLS: tuple[str, ...] = llm.base.PROTOCOLS

#: ``api_key_fingerprint``：密文的短指纹（``sha256:`` + sha256(密文) 前 8 位 hex）。
#: 8 位只为让页面一眼认出「是这一条」，不是标识符，也不参与任何安全判定。
FINGERPRINT_PREFIX = "sha256:"
FINGERPRINT_LENGTH = 8

#: 字段长度上限：只为挡住误用，不参与安全判定
MAX_NAME_CHARS = 128
MAX_URL_CHARS = 2048
MAX_MODEL_CHARS = 256
MAX_KEY_CHARS = 4096

#: 参数合法区间（两套协议的最大公约数）
MAX_MAX_TOKENS = 200_000
TEMPERATURE_MIN = 0.0
TEMPERATURE_MAX = 2.0

#: 连通性测试的预算与回显：够模型回一句就行，别在大预算上跑
TEST_PROMPT_MAX_TOKENS = 512
#: 响应里 sample 的截断长度（卡面口径）
SAMPLE_MAX_CHARS = 120

#: 连通性测试的最小真实请求（固定文案，不含任何用户数据，也不进审计）
TEST_SYSTEM = "你是 ops-agent 的连通性自检。"
TEST_MESSAGES: list[dict[str, str]] = [{"role": "user", "content": "连通性自检：请只回复 OK。"}]

#: 解密链路可能出的错（age 密钥换了 / 密文损坏 / pyrage 缺失）
DECRYPT_ERRORS: tuple[type[Exception], ...] = (
    crypto.DecryptFailed,
    crypto.IdentityMissing,
    crypto.CryptoUnavailable,
)

class ModelConfigNotFound(LookupError):
    """模型配置不存在（对外 404）。"""


class ModelConfigError(ValueError):
    """配置内容不对（协议不合法、base_url / model 为空、参数越界、缺少密钥）。"""


# --------------------------------------------------------------------- 仓储 / 时间


def repo() -> store.ModelConfigRepository:
    """取模型池仓储：业务代码只见语义方法，不拼 SQL。

    仓储按后端 URL（``OPS_AGENT_DB_URL`` > ``OPS_AGENT_DB``）解析，与各调用方
    ``store.connect_writable()`` 拿到的连接同一个库——两处都读环境变量，口径一致。
    事务边界由调用方给的连接负责（``con.transaction()``），这里不开自己的连接。
    """
    return store.get_store().model_configs


def now() -> str:
    """created_at / updated_at：UTC ISO8601（与 audit_logs 同一口径，字典序即时间序）。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def api_key_fingerprint(blob: bytes | None) -> str | None:
    """**密文**的短指纹，只回答「库里当前是这一条」（``sha256:<前 8 位 hex>``）。

    刻意不做材料指纹：材料的指纹等于密钥哈希，存下来就是可被字典攻击的副本。
    age 每次写 nonce 不同，所以重新提交同一个密钥值也会得到新指纹。
    8 位十六进制（32 bit）足够在几条到几十条配置的列表里认人，不是标识符。
    """
    if not blob:
        return None
    return FINGERPRINT_PREFIX + hashlib.sha256(bytes(blob)).hexdigest()[:FINGERPRINT_LENGTH]


# ------------------------------------------------------------------------ 校验


def validate_protocol(protocol: object) -> str:
    """协议值域校验：只许 ``anthropic`` / ``openai``。库级 CHECK 还有一道兜底。"""
    text = str(protocol or "").strip()
    if text not in PROTOCOLS:
        raise ModelConfigError(f"protocol 不合法：只支持 {' / '.join(PROTOCOLS)}")
    return text


def validate_text(value: object, *, field: str, limit: int) -> str:
    """通用字符串字段校验：非空、去空白、不超长。

    文案只说字段名，**不回显值**——请求体回显是密钥泄漏的常见路径。
    """
    if not isinstance(value, str):
        raise ModelConfigError(f"{field} 必须是字符串")
    text = value.strip()
    if not text:
        raise ModelConfigError(f"{field} 不能为空")
    if len(text) > limit:
        raise ModelConfigError(f"{field} 过长（最多 {limit} 字符）")
    return text


def validate_base_url(url: object) -> str:
    """base_url：必须是 http(s) URL。不带密钥的网关地址，但照旧不回显值。"""
    text = validate_text(url, field="base_url", limit=MAX_URL_CHARS)
    if not text.startswith(("http://", "https://")):
        raise ModelConfigError("base_url 必须是 http(s) URL")
    return text


def validate_max_tokens(value: object) -> int | None:
    """max_tokens：整数或 None（省略 = 用模型默认预算）。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ModelConfigError("max_tokens 必须是整数或 null")
    if not 1 <= value <= MAX_MAX_TOKENS:
        raise ModelConfigError(f"max_tokens 必须在 1~{MAX_MAX_TOKENS} 之间")
    return value


def validate_temperature(value: object) -> float | None:
    """temperature：0~2 的数字或 None。两套协议的最大公约数。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ModelConfigError("temperature 必须是数字或 null")
    number = float(value)
    if not TEMPERATURE_MIN <= number <= TEMPERATURE_MAX:
        raise ModelConfigError(f"temperature 必须在 {TEMPERATURE_MIN:g}~{TEMPERATURE_MAX:g} 之间")
    return number


# ------------------------------------------------------------------------ 密钥


def encrypt_api_key(api_key: str) -> bytes:
    """明文密钥 → age 密文（写库前再验一次确实是 age blob）。"""
    text = (api_key or "").strip()
    if not text:
        raise ModelConfigError("api_key 不能为空")
    blob = crypto.encrypt(text.encode("utf-8"))
    if not crypto.is_age_blob(blob):  # 防御：加密产物必须是 age 密文
        raise ModelConfigError("密钥加密结果不是 age 密文，拒绝落库")
    return blob


def decrypt_api_key(blob: bytes) -> str:
    """age 密文 → 明文密钥（只进内存，用完即弃）。

    解密失败抛 :data:`DECRYPT_ERRORS`，不吞：管理员换了 age 密钥后「配置看起来在、
    但解不开」必须当场报出来，不能带着空密钥发一次注定失败的请求。
    """
    if not bytes(blob):
        raise ModelConfigError("这条配置没有密钥密文")
    return crypto.decrypt(bytes(blob)).decode("utf-8")


# --------------------------------------------------------------------- 序列化


def to_meta(row: Mapping[str, Any] | dict[str, Any]) -> dict[str, Any]:
    """一行 → 对外元信息 dict。

    出参永远只有元数据：这里从白名单字段逐个取，缺的补 None——dict 里多塞了东西
    也不会漏出去，这是「密钥不进响应」在代码层的兜底。
    """
    blob = row.get("api_key_blob") if "api_key_blob" in row else None
    meta: dict[str, Any] = {
        "id": int(row["id"]),
        "name": row["name"],
        "protocol": row["protocol"],
        "base_url": row["base_url"],
        "model": row["model"],
        "max_tokens": row.get("max_tokens"),
        "temperature": row.get("temperature"),
        "enabled": int(row.get("enabled") or 0) == 1,
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "updated_by": row.get("updated_by"),
        "api_key_set": bool(blob),
        "api_key_fingerprint": api_key_fingerprint(blob) if blob else None,
    }
    return {field: meta[field] for field in META_FIELDS}


def row_to_config(row: Mapping[str, Any] | dict[str, Any]) -> ModelConfigData:
    """一行（含密文）→ 内存表示（**含明文密钥**，只用于这一次调用）。"""
    return ModelConfigData(
        protocol=str(row["protocol"]),
        base_url=str(row["base_url"]),
        model=str(row["model"]),
        api_key=decrypt_api_key(bytes(row.get("api_key_blob") or b"")),
        max_tokens=row.get("max_tokens"),
        temperature=row.get("temperature"),
    )


# ------------------------------------------------------------------------ 读


def list_all(con: store.StoreConnection) -> tuple[list[dict[str, Any]], int | None]:
    """全部配置（只元信息）+ 当前启用中那条的 id。

    没有启用任何模型时返回 ``(items, None)``——这是**合法状态**，调用方（页面、
    排查引擎）都得能处理空。
    """
    r = repo()
    return [to_meta(row) for row in r.list_model_configs(con)], r.active_id(con)


def get_meta(con: store.StoreConnection, config_id: int) -> dict[str, Any] | None:
    """按 id 取元信息（不读密文）；不存在返回 None。"""
    row = repo().get_model_config(con, config_id=config_id)
    return to_meta(row) if row is not None else None


def get_row(con: store.StoreConnection, config_id: int) -> dict[str, Any] | None:
    """按 id 取整行（**含密文**）：只有要解密发请求的调用方才用。"""
    return repo().get_model_config(con, config_id=config_id)


def find_by_name(con: store.StoreConnection, name: str) -> int | None:
    """按名字找 id：POST 的 409 判定用。"""
    return repo().find_by_name(con, name=name)


def active_config(con: store.StoreConnection) -> ModelConfigData | None:
    """当前启用中那条配置的内存表示；没有启用任何模型时返回 None。

    这是给排查引擎（下一张卡）留的读取入口：读到 None 就该降级到规则表，
    页面也要显式提示「当前未启用任何模型」。本卡只留接口，不改 diagnose / engine。
    """
    row = repo().get_enabled_model_config(con)
    if row is None:
        return None
    return row_to_config(row)


# ------------------------------------------------------------------------ 写


def create(
    con: store.StoreConnection,
    *,
    name: str,
    protocol: str,
    base_url: str,
    model: str,
    api_key: str,
    max_tokens: int | None = None,
    temperature: float | None = None,
    updated_by: int | None = None,
) -> dict[str, Any]:
    """新增一条配置，返回元信息。

    - ``name`` 唯一：重复时仓库抛 :class:`store.DuplicateName`（对外 409）；
    - **新建默认 ``enabled = 0``**——不自动顶掉当前生效那条，启用走 :func:`activate`；
    - 加密在事务之外做：加密失败（age 密钥没生成）不会留下半截图数据。
    """
    clean_name = validate_text(name, field="name", limit=MAX_NAME_CHARS)
    clean_protocol = validate_protocol(protocol)
    clean_url = validate_base_url(base_url)
    clean_model = validate_text(model, field="model", limit=MAX_MODEL_CHARS)
    clean_tokens = validate_max_tokens(max_tokens)
    clean_temp = validate_temperature(temperature)

    blob = encrypt_api_key(api_key)  # 抛 ModelConfigError / crypto.* 异常
    stamp = now()
    config_id = repo().create_model_config(
        con,
        name=clean_name,
        protocol=clean_protocol,
        base_url=clean_url,
        model=clean_model,
        api_key_blob=blob,
        max_tokens=clean_tokens,
        temperature=clean_temp,
        enabled=False,
        created_at=stamp,
        updated_at=stamp,
        updated_by=updated_by,
    )
    meta = get_meta(con, config_id)
    if meta is None:  # pragma: no cover - 写入后立刻读不到只可能是库被换掉
        raise RuntimeError("模型配置写入后读取失败")
    return meta


def update(
    con: store.StoreConnection,
    *,
    config_id: int,
    name: str,
    protocol: str,
    base_url: str,
    model: str,
    max_tokens: int | None = None,
    temperature: float | None = None,
    api_key: str | None = None,
    updated_by: int | None = None,
) -> dict[str, Any]:
    """改参数（与可选的密钥），返回元信息。**不改 ``enabled``**——启用走单独接口。

    ``api_key`` 为 None（或空白）时保留原密文：轮换参数不该顺手换密钥，
    指纹也就不变（便于确认「我没动过密钥」）。
    """
    r = repo()
    existing = r.get_model_config(con, config_id=config_id)
    if existing is None:
        raise ModelConfigNotFound(f"模型配置不存在：id={config_id}")

    clean_name = validate_text(name, field="name", limit=MAX_NAME_CHARS)
    clean_protocol = validate_protocol(protocol)
    clean_url = validate_base_url(base_url)
    clean_model = validate_text(model, field="model", limit=MAX_MODEL_CHARS)
    clean_tokens = validate_max_tokens(max_tokens)
    clean_temp = validate_temperature(temperature)

    incoming = (api_key or "").strip()
    if incoming:
        blob = encrypt_api_key(incoming)
    else:
        blob = bytes(existing.get("api_key_blob") or b"")
    if not blob:
        raise ModelConfigError("这条配置没有密钥密文，必须提供 api_key")

    stamp = now()
    if not r.update_model_config(
        con,
        config_id=config_id,
        name=clean_name,
        protocol=clean_protocol,
        base_url=clean_url,
        model=clean_model,
        api_key_blob=blob,
        max_tokens=clean_tokens,
        temperature=clean_temp,
        updated_at=stamp,
        updated_by=updated_by,
    ):
        raise ModelConfigNotFound(f"模型配置不存在：id={config_id}")
    meta = get_meta(con, config_id)
    if meta is None:  # pragma: no cover
        raise RuntimeError("模型配置更新后读取失败")
    return meta


def activate(con: store.StoreConnection, *, config_id: int, updated_by: int | None = None) -> dict[str, Any]:
    """启用这条配置：**同一个事务里**先把所有行置 0，再置这条 1（事务在仓库里开）。

    并发下由部分唯一索引兜住（见模块 docstring）：撞索引抛
    :class:`store.ConstraintViolation`，调用方应当重试而不是当成功。
    """
    outcome = repo().activate_model_config(con, config_id=config_id, updated_at=now(), updated_by=updated_by)
    if outcome is store.ActivationResult.NOT_FOUND:
        raise ModelConfigNotFound(f"模型配置不存在：id={config_id}")

    meta = get_meta(con, config_id)
    if meta is None:  # pragma: no cover
        raise RuntimeError("模型配置启用后读取失败")
    return meta


def deactivate(con: store.StoreConnection, *, config_id: int, updated_by: int | None = None) -> dict[str, Any]:
    """取消启用（允许）：之后就是「没有启用模型」的合法状态，页面与引擎都要能处理空。"""
    r = repo()
    if not r.deactivate_model_config(con, config_id=config_id, updated_at=now(), updated_by=updated_by):
        raise ModelConfigNotFound(f"模型配置不存在：id={config_id}")
    meta = get_meta(con, config_id)
    if meta is None:  # pragma: no cover
        raise RuntimeError("模型配置停用后读取失败")
    return meta


def delete(con: store.StoreConnection, *, config_id: int) -> bool:
    """删除。删掉的是启用中那条时**不自动挑替补**——那是一次静默换模型，风险比「不启用」高。

    返回是否真的删了一行（False = 本来就没有，调用方回 404）。只删这一行，
    age 密钥不动（它是全实例共用的，别的凭证还在用）。
    """
    return repo().delete_model_config(con, config_id=config_id)


# ------------------------------------------------------------------------ 连通性测试


async def test_request(config: ModelConfigData) -> Completion:
    """发一条最小真实请求（流式），收拢成一个 :class:`Completion`。

    不发重试（``retries=0``）：连通性测试要的是「配置对不对」，不是「网络抖没抖」；
    重试会拉长失败反馈，也让审计里的耗时失真。
    失败永远变成 ``error`` 事件而不是异常（适配器契约），所以这里不会抛。
    """
    adapter = llm.make_adapter(config)
    return await llm.gather(
        adapter.stream(
            TEST_MESSAGES,
            system=TEST_SYSTEM,
            max_tokens=TEST_PROMPT_MAX_TOKENS,
            timeouts=TEST_TIMEOUTS,
            retries=0,
        )
    )
