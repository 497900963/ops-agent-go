"""出境脱敏规则验收（看板卡 t_7cccca75）。

本文件只验收 :mod:`ops_agent.redact` 这一层：

- 8 类敏感信息各一条样例 → 全部命中，掩码后原文不再出现（用例贴 before / after）；
- 必须保留项（UUID / 订单号 / trace id / 时间戳 / IP:port / 域名 / 路径 / 命令原文）
  逐条不误伤；
- 银行卡只对 Luhn 校验通过的号段脱敏；
- ``OPS_AGENT_REDACT_RULES`` 三态（``default`` / ``off`` / ``<path>``）与非法取值直接报错；
- 计数只记数量不记原文；出境断言失败时不回显原文。

出境链路（``ToolResult.to_state`` 唯一出口 / planner 组装 messages 前的断言 /
``llm_call`` 的 ``redactions`` 计数）在 ``tests/test_redact_outbound.py`` 与
``tests/test_engine_llm.py`` 里验收。
"""

from __future__ import annotations

import json
import logging

import pytest

from ops_agent import config, redact


@pytest.fixture(autouse=True)
def _clean_redact_env(monkeypatch):
    """每个用例都从「未设置开关」开始，并清掉规则集缓存。

    ``OPS_AGENT_REDACT_RULES`` 是进程级环境变量：上一个用例设了 ``off`` / 自定义路径，
    下一个用例会直接继承，结果就是「明明该脱的没脱」的假失败（或假通过）。
    """
    monkeypatch.delenv(config.REDACT_RULES_ENV, raising=False)
    redact.clear_cache()
    yield
    redact.clear_cache()


def luhn_valid(length: int, seed: str = "4") -> str:
    """造一个 length 位、Luhn 校验通过的号段（末位由校验位补齐）——不用写死的卡号。"""
    prefix = (seed * length)[: length - 1]
    for candidate in "0123456789":
        if redact.luhn_ok(prefix + candidate):
            return prefix + candidate
    raise AssertionError(f"造不出 {length} 位的 Luhn 合法号段")


BANK_16 = luhn_valid(16)                            # 16 位，Luhn 合法
BANK_19 = luhn_valid(19)                            # 19 位，Luhn 合法
BANK_BAD = "1234567890123456"                       # 16 位，Luhn 不合法 → 不许脱

PHONE = "13812345678"
ID_CARD = "11010119900307779X"
EMAIL = "ops-oncall@example.com"
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryPmuJWmYm7rN6w"
BEARER = "Bearer sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWx"
SECRET_KV = "password=hunter2"
CONN_STR = "mysql://root:hunter2@db.internal:3306/orders"
PRIVATE_KEY = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEowIBAAKCAQEA7dE0wLI9wWkA+q3V9ZmJj\n"
    "-----END RSA PRIVATE KEY-----"
)

#: 卡片点名的 8 类 → (类型名, 原文片段, 掩码)
EIGHT_KINDS = [
    ("phone", PHONE, "<redacted:phone>"),
    ("id_card", ID_CARD, "<redacted:id_card>"),
    ("email", EMAIL, "<redacted:email>"),
    ("bank_card", BANK_16, "<redacted:bank_card>"),
    ("jwt", JWT, "<redacted:jwt>"),
    ("bearer_token", BEARER, "<redacted:bearer_token>"),
    ("secret_key", SECRET_KV, "password=<redacted:password>"),
    ("connection_string", CONN_STR, "mysql://<redacted:connection_string>@db.internal:3306/orders"),
]


# ============================================================ 1. 8 类样例


@pytest.mark.parametrize("kind,sample,mask", EIGHT_KINDS, ids=[k for k, _, _ in EIGHT_KINDS])
def test_each_card_kind_is_masked_and_the_raw_text_disappears(kind, sample, mask):
    """8 类样例各一条：命中、换成带类型标签的占位、原文不再出现。"""
    text = f"现场日志：{sample} —— 就这么一条"
    masked, counts = redact.redact_text(text)

    assert sample not in masked, f"{kind} 的原文还留在出境文本里：{masked}"
    assert mask in masked
    assert counts.get(kind) == 1, f"{kind} 的计数不对：{counts}"
    # 只替换命中的那一小段：其余文字原样保留（不做整段丢弃）
    assert masked.startswith("现场日志：") and masked.endswith(" —— 就这么一条")


def test_private_key_block_is_masked_whole_but_keeps_the_surrounding_lines():
    """私钥块整段掩掉，前后的正常日志行保留。"""
    text = "加载密钥：\n" + PRIVATE_KEY + "\n加载完成"
    masked, counts = redact.redact_text(text)

    assert counts == {"private_key": 1}
    assert "PRIVATE KEY" not in masked
    assert "MIIEowIBAAKCAQEA7dE0wLI9wWkA+q3V9ZmJj" not in masked
    assert masked == "加载密钥：\n<redacted:private_key>\n加载完成"


def test_key_value_pairs_are_masked_in_json_url_and_ini_forms():
    """键值对的三种载体（JSON / URL query / ini）都要吃掉。"""
    cases = [
        ('{"api_key": "sk-live-abcdefgh"}', '"api_key": <redacted:api_key>'),
        ("?api_key=sk-live-abcdefgh&ts=1", "api_key=<redacted:api_key>&ts=1"),
        ("secret = s3cr3t-value", "secret = <redacted:secret>"),
        ("pwd: zzz-plain", "pwd: <redacted:password>"),
        ("db_password=hunter2", "db_password=<redacted:password>"),
    ]
    for raw, expected in cases:
        masked, counts = redact.redact_text(raw)
        assert expected in masked, f"{raw} → {masked}"
        assert counts == {"secret_key": 1}, counts
        for value in ("sk-live-abcdefgh", "s3cr3t-value", "zzz-plain", "hunter2"):
            if value in raw:
                assert value not in masked


def test_masked_placeholders_do_not_get_re_masked():
    """掩码本身不能再被规则命中（占位里的类型名不该被当成新的敏感段）。"""
    masked, _ = redact.redact_text(f"{PHONE} {EMAIL} {JWT}")
    again, counts2 = redact.redact_text(masked)

    assert again == masked
    assert counts2 == {}


# ============================================================ 2. 必须保留项


KEEP_SAMPLES = [
    ("uuid", "550e8400-e29b-41d4-a716-446655440000"),
    ("订单号", "SO20261028000123"),
    ("trace id", "a3f2deadbeef04c1b8e77d5f6a"),
    ("请求 ID", "req-9f2c1ab7-4d8e-4c1a-9b3d-2e5f6a7b8c9d"),
    ("时间戳", "2026-10-28T10:00:00Z"),
    ("本地时间戳", "2026-10-28 10:00:00.123456"),
    ("IP:port", "10.0.2.21:3306"),
    ("IPv6", "fd00:1122:3344:5566::1a2b"),
    ("域名", "db.internal"),
    ("路径", "/var/log/nginx/error.log"),
    ("命令原文", "systemctl status nginx"),
    ("命令原文（带参数）", "du -sh /var/log/* 2>&1"),
    ("退出码", "[exit 137]"),
    ("负载", "load average: 12.50, 8.00, 4.00"),
    ("百分比", "Use% 95"),
]


@pytest.mark.parametrize("label,sample", KEEP_SAMPLES, ids=[k for k, _ in KEEP_SAMPLES])
def test_structure_identifiers_are_never_masked(label, sample):
    """误伤控制：订单号 / trace id / UUID / 时间戳 / IP:port / 域名 / 路径 / 命令原文一个都不许脱。"""
    text = f"{sample} 前后都是正常日志"
    masked, counts = redact.redact_text(text)

    assert masked == text, f"{label} 被误伤了：{masked}"
    assert counts == {}


def test_a_realistic_log_line_keeps_everything_but_the_phone():
    """一整行真实日志：只有手机号被换掉，机器名 / IP / 路径 / 命令全在。"""
    text = "10.0.2.21 df -h 挂载点 /dev/vda1 打给 13812345678 了，看 /var/log/nginx/error.log"
    masked, counts = redact.redact_text(text)

    assert counts == {"phone": 1}
    assert masked == "10.0.2.21 df -h 挂载点 /dev/vda1 打给 <redacted:phone> 了，看 /var/log/nginx/error.log"


def test_order_number_and_bank_card_do_not_collide():
    """订单号是 14 位数字、卡号是 16~19 位：长度相近但绝不能互相误伤。"""
    masked, counts = redact.redact_text(f"订单 SO20261028000123 卡 {BANK_16}")

    assert "SO20261028000123" in masked
    assert BANK_16 not in masked
    assert counts == {"bank_card": 1}


def test_masking_is_idempotent_even_for_key_value_pairs():
    """脱敏稳定性：掩码文本再过一遍规则必须一字不变（出境断言靠这条不变量）。"""
    for raw in (SECRET_KV, '{"api_key": "sk-live-abcdefgh"}', f"{PHONE} {EMAIL}", CONN_STR):
        once, _ = redact.redact_text(raw)
        twice, counts2 = redact.redact_text(once)
        assert twice == once, f"{raw} → {once} → {twice}"
        assert counts2 == {}, f"{raw} 的掩码又被当成新敏感段了：{counts2}"


def test_the_mask_carries_the_kind_so_the_model_can_still_read_structure():
    """掩码口径：带类型标签的占位，模型仍能看出「这里有个手机号」。"""
    masked, _ = redact.redact_text(f"联系 {PHONE}")
    assert "<redacted:phone>" in masked
    assert PHONE not in masked


# ============================================================ 3. 银行卡 Luhn


def test_bank_card_is_masked_only_when_luhn_passes():
    """16~19 位数字到处都有：Luhn 不通过的号段原样放行，通过的才脱。"""
    masked, counts = redact.redact_text(f"{BANK_16} 和 {BANK_19} 以及 {BANK_BAD}")

    assert counts == {"bank_card": 2}
    assert BANK_16 not in masked and BANK_19 not in masked
    assert BANK_BAD in masked, "Luhn 不通过的号段被误伤了"
    assert masked.count("<redacted:bank_card>") == 2


def test_luhn_helper_agrees_with_the_well_known_test_vectors():
    assert redact.luhn_ok("4111111111111111") is True
    assert redact.luhn_ok("4012888888881881") is True
    assert redact.luhn_ok("1234567890123456") is False
    assert redact.luhn_ok("") is False


def test_a_digit_run_longer_than_a_card_is_not_split_into_a_phone():
    """20 位以上的纯数字串：手机号规则不许从中间切一段出来。"""
    run = "9" * 22
    masked, counts = redact.redact_text(f"流水 {run}")

    assert counts == {}
    assert run in masked


# ============================================================ 4. 计数


def test_counts_are_per_kind_and_never_carry_the_text():
    """计数按类型累加；文案里只有数量，没有原文。"""
    _, counts = redact.redact_text(f"{PHONE} {PHONE} {EMAIL} {JWT}")
    assert counts == {"phone": 2, "email": 1, "jwt": 1}

    text = redact.counts_text(counts)
    assert text == "4（email=1、jwt=1、phone=2）"
    for sample in (PHONE, EMAIL, JWT):
        assert sample not in text


def test_counts_text_of_nothing_is_zero():
    assert redact.counts_text({}) == "0"
    assert redact.counts_text(None) == "0"


def test_merge_counts_adds_across_observations():
    merged = redact.merge_counts({"phone": 2}, {}, {"phone": 1, "email": 1})
    assert merged == {"phone": 3, "email": 1}


def test_redact_value_walks_nested_structures_without_touching_the_original():
    """``extra``（审批卡 payload / 知识库命中）是嵌套结构：逐层脱敏，原对象不动。"""
    value = {
        "hits": [{"source": "sop/x.md", "content": f"联系 {PHONE}，邮箱 {EMAIL}"}],
        "payload": {"command": "df -h", "password": "hunter2"},
        "total_lines": 3,
        "ok": True,
    }
    masked, counts = redact.redact_value(value)

    assert counts == {"phone": 1, "email": 1, "secret_key": 1}
    assert masked["hits"][0]["content"] == "联系 <redacted:phone>，邮箱 <redacted:email>"
    assert masked["payload"]["command"] == "df -h"
    assert masked["payload"]["password"] == "<redacted:password>"
    assert masked["total_lines"] == 3 and masked["ok"] is True
    # 原对象不被修改（观测是共享的）
    assert value["hits"][0]["content"] == f"联系 {PHONE}，邮箱 {EMAIL}"
    assert value["payload"]["password"] == "hunter2"


# ============================================================ 5. 开关


def test_default_mode_is_used_when_the_env_is_unset(monkeypatch):
    monkeypatch.delenv(config.REDACT_RULES_ENV, raising=False)
    ruleset = redact.load_rules()

    assert ruleset.mode == config.REDACT_MODE_DEFAULT
    assert ruleset.enabled
    assert redact.is_disabled() is False


def test_off_mode_leaves_text_untouched(monkeypatch):
    """``off`` 生效：文本一字不改、计数为空、``is_disabled`` 为真。"""
    monkeypatch.setenv(config.REDACT_RULES_ENV, "off")
    redact.clear_cache()

    ruleset = redact.load_rules()
    assert ruleset.mode == config.REDACT_MODE_OFF
    assert not ruleset.enabled
    assert redact.is_disabled() is True

    masked, counts = redact.redact_text(f"联系 {PHONE}，密码 password=hunter2")
    assert masked == f"联系 {PHONE}，密码 password=hunter2"
    assert counts == {}


def test_off_is_advertised_in_the_startup_log(monkeypatch, caplog):
    """``off`` 必须在启动日志里看得见（``redact=off``），不能静默。"""
    monkeypatch.setenv(config.REDACT_RULES_ENV, "off")
    redact.clear_cache()

    with caplog.at_level(logging.WARNING, logger="ops_agent.redact"):
        text = redact.announce_startup(force=True)

    assert "redact=off" in text
    assert any("redact=off" in record.message for record in caplog.records)


def test_default_mode_is_advertised_in_the_startup_log(monkeypatch, caplog):
    monkeypatch.delenv(config.REDACT_RULES_ENV, raising=False)
    redact.clear_cache()

    with caplog.at_level(logging.INFO, logger="ops_agent.redact"):
        text = redact.announce_startup(force=True)

    assert text.startswith("redact=default")


@pytest.mark.parametrize("bad", ["OF", "OFF", "defaults", "/nope/missing.json", "."])
def test_illegal_values_raise_instead_of_silently_falling_back(monkeypatch, bad):
    """非法取值直接报错：不能悄悄退回默认集（那等于「以为脱了其实没脱」）。"""
    monkeypatch.setenv(config.REDACT_RULES_ENV, bad)
    redact.clear_cache()

    with pytest.raises(config.RedactRulesError):
        redact.load_rules()


def test_surrounding_whitespace_is_normalized_like_the_mode_switch():
    """首尾空白先收敛再判（与 :func:`config.normalize_mode` 同一口径），不算非法值。"""
    assert config.normalize_redact_rules("  off  ") == "off"
    assert config.normalize_redact_rules("\tdefault\n") == "default"


def test_normalize_accepts_the_two_literals_and_blank():
    assert config.normalize_redact_rules(None) == "default"
    assert config.normalize_redact_rules("") == "default"
    assert config.normalize_redact_rules("   ") == "default"
    assert config.normalize_redact_rules("default") == "default"
    assert config.normalize_redact_rules("off") == "off"


def test_normalize_rejects_a_directory_as_a_rule_path(tmp_path):
    with pytest.raises(config.RedactRulesError):
        config.normalize_redact_rules(str(tmp_path))


def test_custom_rules_file_replaces_the_builtin_set(tmp_path, monkeypatch):
    """自定义 path 读 JSON 规则（正则 + 类型名 + 是否启用）。"""
    path = tmp_path / "rules.json"
    path.write_text(
        json.dumps(
            {
                "rules": [
                    {"kind": "internal_id", "pattern": r"IN\d{6}", "enabled": True},
                    {"kind": "legacy", "pattern": r"never-matches-this", "enabled": False},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(config.REDACT_RULES_ENV, str(path))
    redact.clear_cache()

    ruleset = redact.load_rules()
    assert ruleset.mode == config.REDACT_MODE_CUSTOM
    assert [rule.kind for rule in ruleset.rules] == ["internal_id"]
    # 内置规则不再生效：手机号原样放行，自定义规则命中
    masked, counts = redact.redact_text(f"单号 IN123456 电话 {PHONE}")
    assert counts == {"internal_id": 1}
    assert masked == f"单号 <redacted:internal_id> 电话 {PHONE}"


def test_custom_rules_file_accepts_a_bare_array(tmp_path, monkeypatch):
    path = tmp_path / "rules.json"
    path.write_text(json.dumps([{"kind": "ticket", "pattern": r"TK-\d+"}]), encoding="utf-8")
    monkeypatch.setenv(config.REDACT_RULES_ENV, str(path))
    redact.clear_cache()

    masked, counts = redact.redact_text("工单 TK-12345 处理中")
    assert counts == {"ticket": 1}
    assert masked == "工单 <redacted:ticket> 处理中"


def test_custom_rules_file_with_a_broken_regex_raises(tmp_path, monkeypatch):
    path = tmp_path / "rules.json"
    path.write_text(json.dumps([{"kind": "bad", "pattern": r"([unclosed"}]), encoding="utf-8")
    monkeypatch.setenv(config.REDACT_RULES_ENV, str(path))
    redact.clear_cache()

    with pytest.raises(config.RedactRulesError):
        redact.load_rules()


def test_custom_rules_file_with_broken_json_raises(tmp_path, monkeypatch):
    path = tmp_path / "rules.json"
    path.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv(config.REDACT_RULES_ENV, str(path))
    redact.clear_cache()

    with pytest.raises(config.RedactRulesError):
        redact.load_rules()


def test_custom_rules_file_missing_a_field_raises(tmp_path, monkeypatch):
    path = tmp_path / "rules.json"
    path.write_text(json.dumps([{"pattern": r"x+"}]), encoding="utf-8")
    monkeypatch.setenv(config.REDACT_RULES_ENV, str(path))
    redact.clear_cache()

    with pytest.raises(config.RedactRulesError):
        redact.load_rules()


# ============================================================ 6. 出境断言


def test_assert_redacted_passes_on_clean_and_masked_text():
    assert redact.assert_redacted("10.0.2.21:3306 df -h") == "10.0.2.21:3306 df -h"
    assert redact.assert_redacted(f"联系 <redacted:phone>") == "联系 <redacted:phone>"
    assert redact.assert_redacted(None) == ""


def test_assert_redacted_raises_without_echoing_the_raw_text():
    """断言失败要抛，但异常信息里不许出现原文片段（异常栈也算出境通道）。"""
    try:
        redact.assert_redacted(f"联系人 {PHONE}", source="上下文摘要")
    except redact.RedactionLeak as exc:
        message = str(exc)
        assert PHONE not in message
        assert "上下文摘要" in message and "phone" in message
    else:  # pragma: no cover - 不抛就是漏了
        raise AssertionError("断言没拦住未脱敏的手机号")


def test_assert_redacted_is_a_no_op_when_redaction_is_off(monkeypatch):
    """``off`` 时断言不能误伤：规则集为空，任何文本都是「脱敏稳定」的。"""
    monkeypatch.setenv(config.REDACT_RULES_ENV, "off")
    redact.clear_cache()

    assert redact.assert_redacted(f"联系人 {PHONE}") == f"联系人 {PHONE}"


def test_describe_reports_the_custom_source(tmp_path, monkeypatch):
    path = tmp_path / "rules.json"
    path.write_text(json.dumps([{"kind": "ticket", "pattern": r"TK-\d+"}]), encoding="utf-8")
    monkeypatch.setenv(config.REDACT_RULES_ENV, str(path))
    redact.clear_cache()

    assert redact.describe().startswith("redact=custom")
    assert str(path) in redact.describe()
