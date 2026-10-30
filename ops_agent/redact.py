"""发给模型的文本出境脱敏（看板卡 t_7cccca75）。

定位：这是**数据出境的策略层**，不是 ssh 错误处理的一部分（旧的
``ssh.redact(text, secret)`` 只把「凭证本身」从错误文案里删掉，业务日志一个字不动）。
真实日志里天然有手机号、身份证、邮箱、银行卡、``Authorization: Bearer ...``、
``password=...``、``user:pass@host`` 连接串、``BEGIN RSA PRIVATE KEY`` 块——这些
一旦原样进 planner 的 observation 就等于发给模型，本模块在出境前统一拦一遍。

两条硬口径
----------
- **唯一出境出口**：只读工具的 observation 在 :meth:`ops_agent.engine.tools.ToolResult.to_state`
  里过滤一次（监工 2026-10-28 22:57 裁定）；``planner_llm`` 组装 messages 前再加一道
  「脱敏稳定性」断言防绕过（见 :func:`assert_redacted`）。
- **证据不动**：``task_steps.output`` 保留**原文**（证据链要求，卡 t_94a82fa1 口径），
  只有出境副本脱敏。

必须保留（误伤控制，验收逐条断言）
----------------------------------
UUID、订单号（``SO20261028000123``）、请求 ID / trace id、时间戳、IP、端口、域名、
路径、命令原文——D2 追链路与 F 下钻全靠它们。所以本模块**不做整段丢弃**：只把命中的
那一小段换成带类型标签的占位（``<redacted:phone>``），模型仍能看出「这里有个手机号」，
命令名、路径、IP 全须原样保留。

开关：``OPS_AGENT_REDACT_RULES=default|off|<path>``（解析与校验在
:mod:`ops_agent.config`；``off`` 只允许测试用，启动日志与每条 ``llm_call`` 步骤都要标注）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import config

logger = logging.getLogger(__name__)


def _placeholder(kind: str) -> str:
    """掩码口径：带类型标签的占位，保留可读性（模型能看出这里是什么）。"""
    return f"<redacted:{kind}>"


# ------------------------------------------------------------------ 规则模型


@dataclass(frozen=True)
class Rule:
    """一条正则规则：命中就把整段匹配换成掩码，并计入该类型的计数。"""

    kind: str
    pattern: re.Pattern[str]
    mask: str
    #: 返回 False 表示「这条不算命中」（银行卡的 Luhn 校验就用它）
    keep: Callable[[re.Match[str]], bool] | None = None
    #: 自定义替换（连接串只掩 ``user:pass@`` 这一段，保留 ``scheme://`` 与 host）
    repl: Callable[[re.Match[str]], str] | None = None

    def apply(self, text: str) -> tuple[str, int]:
        hits = 0

        def _sub(match: re.Match[str]) -> str:
            nonlocal hits
            if self.keep is not None and not self.keep(match):
                return match.group(0)
            hits += 1
            if self.repl is not None:
                return self.repl(match)
            return self.mask

        return self.pattern.sub(_sub, text), hits


# ------------------------------------------------------------------ 银行卡校验


def luhn_ok(digits: str) -> bool:
    """Luhn（模 10）校验：银行卡规则只对校验通过的号段脱敏。

    16~19 位纯数字在日志里到处都是（订单号、流水号、毫秒时间戳拼起来的串），
    不看校验位就脱会大面积误伤；校验位能挡住绝大多数随机数字串。
    """
    if not digits:
        return False
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = ord(char) - 48
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


# ------------------------------------------------------------------ 内置规则集
#
# 顺序有讲究，**长的 / 结构性强的在前**：
# 私钥块（整段）→ 连接串（``user:pass@``）→ 键值对 → Bearer → JWT → 邮箱 →
# 身份证（18 位）→ 银行卡（16~19 位）→ 手机号（11 位）。
# 数字类规则一律带 ``(?<!\d)`` / ``(?!\d)`` 环视：18 位身份证里含 11 位手机号片段、
# 19 位卡号里含 16 位片段，不设环视就会把长号段的尾巴脱成手机号。

_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)

#: 形如 ``scheme://user:pass@host`` 的连接串。userinfo 里出现 ``<`` / ``>`` 就说明
#: 这一段已经是掩码占位了（``mysql://<redacted:connection_string>@host``）——
#: 排除它们，掩码才不会被当成新凭证再命中一次（脱敏稳定性不变量）。
_CONNECTION_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)([^<>\s/@:]+):([^<>\s/@]+)@")

#: 键名清单（卡片要求）：api_key / apikey / token / secret / password / passwd / pwd。
#: 前缀 ``[\w.\-]*`` 让 ``db_password`` / ``session_token`` 这类带前缀的键也能命中；
#: 取值同时吃 JSON（带引号）、URL query（到 ``&`` 止）与 ini（到空白止）三种形式。
_SECRET_KEY_RE = re.compile(
    r"(?i)(\"?(?:[\w.\-]*(?:api[_-]?key|apikey|access[_-]?key|auth[_-]?token|token|secret"
    r"|password|passwd|pwd|private[_-]?key)[\w.\-]*)\"?)"
    r"(\s*[:=]\s*)"
    # ``(?!<redacted:)``：已经掩掉的值不能再被当成新值命中一次。
    # 没有它，``password=<redacted:password>`` 再过一遍规则会变成 ``password=<redacted:secret>``，
    # 出境断言（脱敏稳定性）就会误报漏脱。
    # 取值字符集再排除 ``<`` / ``>``：连接串规则先跑，掩码占位 ``mysql://<redacted:connection_string>@``
    # 里的 ``<`` 会截断取值——否则 ``password=hunter2，mysql://root:hunter2@host`` 这一行里，
    # ``hunter2，mysql://`` 会被当成 password 的取值整段吃掉，连带把已经脱好的连接串吞掉。
    r"(?!<redacted:)(\"[^\"]*\"|'[^']*'|[^\s,;}\]&<>]+)"
)

_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*")

#: JWT 的头部一定是 ``eyJ``（base64url 的 ``{"``），后跟 base64url 字符与两段 ``.``。
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9\-_.]{10,}")

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

_ID_CARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?![\dXx])")

_BANK_CARD_RE = re.compile(r"(?<!\d)\d{16,19}(?!\d)")

_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")


def _connection_repl(match: re.Match[str]) -> str:
    """``scheme://user:pass@host`` → ``scheme://<redacted:connection_string>@host``。

    只掩凭证那一段：scheme 与 host 是排查要保留的结构信息。
    """
    return f"{match.group(1)}{_placeholder('connection_string')}@"


def _label_for(kind: str) -> str:
    """按键名（已去引号、小写）定掩码标签：``db_password`` → ``password``。"""
    if "private" in kind:
        return "private_key"
    if "password" in kind or "passwd" in kind or "pwd" in kind:
        return "password"
    if "key" in kind:
        return "api_key"
    if "token" in kind:
        return "token"
    return "secret"


def _key_value_repl(match: re.Match[str]) -> str:
    """``password=hunter2`` → ``password=<redacted:password>``（键名与分隔符原样保留）。"""
    kind = match.group(1).strip('"\'').lower()
    return f"{match.group(1)}{match.group(2)}{_placeholder(_label_for(kind))}"


def _bank_card_keep(match: re.Match[str]) -> bool:
    """只对 Luhn 校验通过的 16~19 位号段脱敏，其余原样放行。"""
    return luhn_ok(match.group(0))


#: 默认规则集（``OPS_AGENT_REDACT_RULES=default``，也是未设置时的取值）。
DEFAULT_RULES: tuple[Rule, ...] = (
    Rule("private_key", _PRIVATE_KEY_RE, _placeholder("private_key")),
    Rule("connection_string", _CONNECTION_RE, _placeholder("connection_string"), repl=_connection_repl),
    Rule("secret_key", _SECRET_KEY_RE, _placeholder("secret"), repl=_key_value_repl),
    Rule("bearer_token", _BEARER_RE, _placeholder("bearer_token")),
    Rule("jwt", _JWT_RE, _placeholder("jwt")),
    Rule("email", _EMAIL_RE, _placeholder("email")),
    Rule("id_card", _ID_CARD_RE, _placeholder("id_card")),
    Rule("bank_card", _BANK_CARD_RE, _placeholder("bank_card"), keep=_bank_card_keep),
    Rule("phone", _PHONE_RE, _placeholder("phone")),
)

#: 卡片点名的 8 类（验收按这 8 类各一条样例）；连接串与键值对是第 9、10 类。
CARD_KINDS: tuple[str, ...] = (
    "phone",
    "id_card",
    "email",
    "bank_card",
    "jwt",
    "bearer_token",
    "secret_key",
    "connection_string",
    "private_key",
)


# ------------------------------------------------------------------ 规则集


class RedactionLeak(RuntimeError):
    """出境前发现文本里还有未脱敏的敏感原文——组装 messages 的断言用它兜底。

    这是「防绕过」的哨兵：正常路径下观测文本在 ``ToolResult.to_state()`` 就已脱敏，
    走到这里说明有人新开了一条没过出口的出境通道。
    """


@dataclass(frozen=True)
class RuleSet:
    """一套规则 + 它的来源口径（``default`` / ``off`` / ``custom``）。"""

    mode: str
    rules: tuple[Rule, ...]
    #: 自定义规则的源文件（``default`` / ``off`` 时为 None），启动日志要报出来
    source: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.rules)

    def apply(self, text: str) -> tuple[str, dict[str, int]]:
        """过一遍全部规则，返回 ``(脱敏后文本, 按类型计数)``。"""
        if not self.rules:
            return text, {}
        counts: dict[str, int] = {}
        for rule in self.rules:
            text, hits = rule.apply(text)
            if hits:
                counts[rule.kind] = counts.get(rule.kind, 0) + hits
        return text, counts


# ------------------------------------------------------------------ 加载


def _compile_custom(kind: str, pattern: str, mask: str | None) -> Rule:
    """把 JSON 里的一条规则编译成 :class:`Rule`（正则写错直接报错，不静默降级）。"""
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise config.RedactRulesError(
            f"自定义脱敏规则 {kind!r} 的正则无法编译：{exc}（规则文件见 {config.REDACT_RULES_ENV}）"
        ) from exc
    return Rule(kind=kind, pattern=compiled, mask=mask or _placeholder(kind))


def _load_custom(path: Path) -> tuple[Rule, ...]:
    """读自定义规则 JSON：``[{"kind", "pattern", "enabled", "mask"}]``（也接受 ``{"rules": [...]}``）。

    ``enabled=false`` 的条目跳过；JSON 坏了 / 字段缺了 / 类型不对都直接报错——
    脱敏规则写错就该起不来，不能悄悄退回默认集（那会让「我以为关了这条」变成「其实没关」）。
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise config.RedactRulesError(f"{config.REDACT_RULES_ENV} 指向的规则文件不存在：{path}") from exc
    except json.JSONDecodeError as exc:
        raise config.RedactRulesError(
            f"{config.REDACT_RULES_ENV} 的规则文件不是合法 JSON：{path}（{exc}）"
        ) from exc
    except OSError as exc:
        raise config.RedactRulesError(f"{config.REDACT_RULES_ENV} 的规则文件读不出来：{path}（{exc}）") from exc

    entries = raw.get("rules") if isinstance(raw, Mapping) else raw
    if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
        raise config.RedactRulesError(
            f"{config.REDACT_RULES_ENV} 的规则文件格式不对：{path}（应是规则数组，或含 rules 键的对象）"
        )
    rules: list[Rule] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise config.RedactRulesError(f"自定义脱敏规则必须是对象，收到 {entry!r}（文件 {path}）")
        kind = str(entry.get("kind") or "").strip()
        pattern = entry.get("pattern")
        if not kind or not isinstance(pattern, str) or not pattern:
            raise config.RedactRulesError(
                f"自定义脱敏规则缺 kind 或 pattern：{entry!r}（文件 {path}）"
            )
        if entry.get("enabled", True) is False:
            continue
        mask = entry.get("mask")
        rules.append(_compile_custom(kind, pattern, str(mask) if isinstance(mask, str) else None))
    return tuple(rules)


#: ``(mode, path)`` → :class:`RuleSet`。规则集编译一次就够，不必每条观测重编译 9 个正则。
_CACHE: dict[tuple[str, str | None], RuleSet] = {}
_CACHE_LOCK = threading.Lock()


def clear_cache() -> None:
    """清掉规则集缓存（测试切 ``OPS_AGENT_REDACT_RULES`` 用）。"""
    with _CACHE_LOCK:
        _CACHE.clear()


def load_rules(mode: str | None = None) -> RuleSet:
    """按 ``OPS_AGENT_REDACT_RULES`` 取规则集。

    - ``default`` / 未设置：:data:`DEFAULT_RULES`；
    - ``off``：空规则集（**只允许测试用**；调用方要在启动日志与每条 ``llm_call`` 标注）；
    - ``<path>``：读 JSON 自定义规则。

    非法取值抛 :class:`ops_agent.config.RedactRulesError`，不静默回落默认集。
    """
    resolved = config.normalize_redact_rules(
        mode if mode is not None else os.environ.get(config.REDACT_RULES_ENV)
    )
    if resolved == config.REDACT_MODE_OFF:
        return RuleSet(mode=resolved, rules=())
    if resolved == config.REDACT_MODE_DEFAULT:
        source = None
        rules = DEFAULT_RULES
    else:
        path = config.redact_rules_path()
        source = str(path)
        rules = _load_custom(path)
    key = (resolved, source)
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
    if cached is not None:
        return cached
    ruleset = RuleSet(mode=resolved, rules=rules, source=source)
    with _CACHE_LOCK:
        _CACHE[key] = ruleset
    return ruleset


# ------------------------------------------------------------------ 对外接口


#: 键名本身就是敏感键时，值整段掩掉（``{"password": "..."}`` 这种**解析后**的 JSON
#: 文本规则看不到键名，只能靠这条堵）。口径与 :data:`_SECRET_KEY_RE` 一致：
#: 允许前缀（``db_password`` / ``session_token``），结尾必须落在敏感词之后。
_SECRET_NAME_RE = re.compile(
    r"(?i)^[\w.\-]*?(api[_-]?key|apikey|access[_-]?key|auth[_-]?token|token|secret"
    r"|password|passwd|pwd|private[_-]?key)[\w.\-]*$"
)


def _key_is_secret(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    return _SECRET_NAME_RE.match(key) is not None


def redact_text(text: str | None, *, rules: RuleSet | None = None) -> tuple[str, dict[str, int]]:
    """把一段文本脱敏成「可发给模型」的副本，返回 ``(masked, counts)``。

    ``None`` / 空串原样返回（计数为空）。**不做整段丢弃**：只替换命中的片段。
    """
    if not text:
        return text or "", {}
    ruleset = rules if rules is not None else load_rules()
    return ruleset.apply(text)


def redact_value(value: Any, *, rules: RuleSet | None = None) -> tuple[Any, dict[str, int]]:
    """递归脱敏一个结构化值（dict / list / str），返回 ``(副本, counts)``。

    观测里的 ``extra``（审批卡 payload、知识库命中）是嵌套结构，逐层过一遍；
    非文本（int / bool / None）原样保留。**原对象不被修改**——观测是共享的。
    """
    ruleset = rules if rules is not None else load_rules()
    if not ruleset.enabled:
        return value, {}
    if isinstance(value, str):
        return ruleset.apply(value)
    if isinstance(value, Mapping):
        out: dict[Any, Any] = {}
        counts: dict[str, int] = {}
        for key, item in value.items():
            if _key_is_secret(key):
                # 解析后的 JSON 也是「JSON 形式」：文本规则看不到键名，
                # 键名本身是敏感键就把整个值掩掉，并照文本规则的口径计入 secret_key。
                out[key] = _placeholder(_label_for(str(key).strip("\"'").lower()))
                counts["secret_key"] = counts.get("secret_key", 0) + 1
                continue
            masked, hit = redact_value(item, rules=ruleset)
            out[key] = masked
            for kind, number in hit.items():
                counts[kind] = counts.get(kind, 0) + number
        return out, counts
    if isinstance(value, (list, tuple)):
        out_list: list[Any] = []
        counts = {}
        for item in value:
            masked, hit = redact_value(item, rules=ruleset)
            out_list.append(masked)
            for kind, number in hit.items():
                counts[kind] = counts.get(kind, 0) + number
        return (tuple(out_list) if isinstance(value, tuple) else out_list), counts
    return value, {}


def merge_counts(*count_maps: Mapping[str, int]) -> dict[str, int]:
    """把多段脱敏的计数并起来（同一类型累加）。"""
    total: dict[str, int] = {}
    for counts in count_maps:
        for kind, number in (counts or {}).items():
            total[kind] = total.get(kind, 0) + int(number)
    return total


def assert_redacted(
    text: str | None,
    *,
    source: str = "text",
    rules: RuleSet | None = None,
) -> str:
    """出境断言：文本必须已经是「脱敏稳定」的（再过一遍规则不该有任何变化）。

    ``planner_llm`` 组装 messages **之前**对每一段出境文本调它；变了就说明这条文本
    没走过 :meth:`ops_agent.engine.tools.ToolResult.to_state` 那条唯一出口，直接抛
    :class:`RedactionLeak`，不让它发出去。

    错误信息里只报命中类型，**不回显原文**（异常栈与日志都不许出现敏感片段）。
    """
    body = text or ""
    ruleset = rules if rules is not None else load_rules()
    masked, counts = ruleset.apply(body)
    if masked != body:
        kinds = "、".join(sorted(counts)) or "未知类型"
        raise RedactionLeak(
            f"出境断言失败：{source} 里还有未脱敏的敏感原文（命中类型：{kinds}）。"
            "请走 ToolResult.to_state() 这条唯一出境出口，不要另开通道。"
        )
    return body


def counts_text(counts: Mapping[str, int] | None) -> str:
    """计数落 ``llm_call`` 步骤的文案：只记「按类型几个」，**不记原文**。"""
    total = sum(int(v) for v in (counts or {}).values())
    if not total:
        return "0"
    detail = "、".join(f"{kind}={number}" for kind, number in sorted((counts or {}).items()))
    return f"{total}（{detail}）"


def describe(rules: RuleSet | None = None) -> str:
    """启动日志口径：当前生效的脱敏配置（``off`` 时必须让人一眼看见）。"""
    ruleset = rules if rules is not None else load_rules()
    if ruleset.mode == config.REDACT_MODE_OFF:
        return f"redact=off（{config.REDACT_RULES_ENV}=off：不脱敏，仅测试用）"
    kinds = "、".join(rule.kind for rule in ruleset.rules) or "（空规则集）"
    if ruleset.source:
        return f"redact=custom（{ruleset.source}，{len(ruleset.rules)} 条：{kinds}）"
    return f"redact=default（{len(ruleset.rules)} 条内置规则：{kinds}）"


#: 启动日志只打一次（模块被导入即打）：进程一启动就能看出脱敏开没开、用的是哪套规则。
_announced = False


def is_disabled() -> bool:
    """当前是不是 ``OPS_AGENT_REDACT_RULES=off``（**只允许测试用**）。

    ``llm_call`` 步骤与启动日志都要靠它标注 ``redact=off``——关掉脱敏必须留痕，
    不能让人以为「没命中」和「根本没脱」是一回事。
    """
    return load_rules().mode == config.REDACT_MODE_OFF


def announce_startup(*, force: bool = False) -> str:
    """把当前脱敏配置写进启动日志，返回这段文案（测试可用 ``force=True`` 重取）。

    非法取值在这里记一条 ERROR（**不回显取值本身**，只报是哪一项不合法），真正的报错
    由 :func:`ops_agent.config.normalize_redact_rules` 在用的时候抛——不静默降级。
    """
    global _announced
    try:
        ruleset = load_rules()
    except config.RedactRulesError as exc:
        logger.error("脱敏配置不可用（%s）；出境脱敏本次不生效，用的时候会直接报错", exc)
        return f"redact=invalid（{exc}）"
    text = describe(ruleset)
    if ruleset.mode == config.REDACT_MODE_OFF:
        logger.warning("脱敏已关闭：%s（仅限测试；证据与发给模型的文本都不脱敏）", text)
    else:
        logger.info("出境脱敏：%s", text)
    if force or not _announced:
        _announced = True
    return text


announce_startup()

__all__ = [
    "CARD_KINDS",
    "DEFAULT_RULES",
    "RedactionLeak",
    "Rule",
    "RuleSet",
    "announce_startup",
    "assert_redacted",
    "clear_cache",
    "counts_text",
    "describe",
    "luhn_ok",
    "load_rules",
    "merge_counts",
    "redact_text",
    "redact_value",
]
