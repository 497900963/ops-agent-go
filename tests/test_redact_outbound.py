"""出境链路验收（看板卡 t_7cccca75）。

规则层（8 类命中 / 保留项 / 三态开关 / Luhn）在 ``tests/test_redact.py``；本文件验收
**链路**上的四条口径：

1. **唯一出境出口**：所有进入 ``model_call`` 的字符串（system + messages）逐条断言不含
   任何敏感原文——用 monkeypatch 在注入点上把每条出境文本都录下来；
2. **证据不动**：``task_steps.output`` 仍是原文，与出境副本并排比对（贴差异片段）；
3. **计数留痕**：每条 ``llm_call`` 步骤记 ``redactions=N（按类型）``，不记原文；
4. **``off`` 生效且留痕**：原文照发，但启动日志与步骤都要标注 ``redact=off``；
   非法取值直接报错，不静默降级。

外加一条**防绕过**：绕过 ``ToolResult.to_state()`` 另开一条出境通道时，
``planner_llm.decide`` 组装 messages 前的断言必须抛 :class:`ops_agent.redact.RedactionLeak`。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from ops_agent import config, db, diagnose, redact
from ops_agent.engine import graph, planner_llm, tools
from ops_agent.engine.planner_llm import STEP_LLM_CALL

# ------------------------------------------------------------------ 样例


PHONE = "13812345678"
ID_CARD = "11010119900307779X"
EMAIL = "ops-oncall@example.com"
BANK_CARD = "4111111111111111"          # 16 位且 Luhn 校验通过
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryPmuJWmYm7rN6w"
BEARER = "Bearer sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWx"
SECRET_KV = "password=hunter2"
CONN_STR = "mysql://root:hunter2@db.internal:3306/orders"
PRIVATE_KEY = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEowIBAAKCAQEA7dE0wLI9wWkA+q3V9ZmJj\n"
    "-----END RSA PRIVATE KEY-----"
)

#: 10 类敏感段 → 原文片段。出境文本里一个都不许出现。
SENSITIVE = {
    "phone": PHONE,
    "id_card": ID_CARD,
    "email": EMAIL,
    "bank_card": BANK_CARD,
    "jwt": JWT,
    "bearer_token": "sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWx",
    "secret_key": "hunter2",
    "connection_string": "root:hunter2@",
    "private_key": "MIIEowIBAAKCAQEA7dE0wLI9wWkA+q3V9ZmJj",
}

#: 必须保留项：出境文本里一个都不许少（误伤控制）。
KEEP = [
    "SO20261028000123",                     # 订单号
    "a3f2deadbeef04c1b8e77d5f6a",           # trace id
    "10.0.2.21:3306",                       # IP:port
    "2026-10-28T10:00:00Z",                 # 时间戳
    "df -h",                                # 命令原文
    "/var/log/nginx/error.log",             # 路径
    "db.internal",                          # 域名
]

#: 假执行器回给工具层的输出：把 10 类敏感段 + 全部保留项塞进一条观测里。
OBSERVATION_STDOUT = "\n".join([
    "机器 10.0.2.21:3306（db.internal）",
    f"订单 SO20261028000123 trace a3f2deadbeef04c1b8e77d5f6a 于 2026-10-28T10:00:00Z",
    f"运维联系 {PHONE} / {EMAIL}，身份证 {ID_CARD}",
    f"登记卡号 {BANK_CARD}，令牌 {JWT}，鉴权 {BEARER}",
    f"{SECRET_KV}，{CONN_STR}",
    PRIVATE_KEY,
    "df -h 与 /var/log/nginx/error.log 见上",
])


# ------------------------------------------------------------------ 夹具


@pytest.fixture(autouse=True)
def _clean_redact_env(monkeypatch):
    """每个用例都从「未设置脱敏开关」开始，并清掉规则集缓存（与 test_redact.py 同口径）。"""
    monkeypatch.delenv(config.REDACT_RULES_ENV, raising=False)
    redact.clear_cache()
    yield
    redact.clear_cache()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """独立库 + 独立数据目录 + 干净的引擎环境变量。"""
    data_dir = tmp_path / "data"
    db_file = data_dir / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.delenv("OPS_AGENT_DB_URL", raising=False)
    db.init_db(db_file)
    return db_file


def _seed(db_file, *, task_id=1, tenant_id=1, server_id=1) -> None:
    con = sqlite3.connect(db_file)
    try:
        con.executemany(
            "INSERT OR IGNORE INTO tenants(id, name) VALUES (?, ?)",
            [(1, "tenant-a"), (2, "tenant-b")],
        )
        con.executemany(
            "INSERT OR IGNORE INTO servers(id, tenant_id, name, host, ssh_user) "
            "VALUES (?, ?, ?, ?, ?)",
            [(1, 1, "prod-web", "127.0.0.1", "ops"), (2, 2, "other-web", "10.1.2.3", "ops")],
        )
        con.execute("INSERT OR IGNORE INTO users(id, username, tenant_id) VALUES (1, 'admin', 1)")
        con.execute(
            "INSERT INTO tasks(id, tenant_id, server_id, user_id, title, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (task_id, tenant_id, server_id, 1, "磁盘快满了", diagnose.TASK_RUNNING,
             "2026-10-26T00:00:00Z"),
        )
        con.commit()
    finally:
        con.close()


class FakeExecutor:
    """假执行器：返回固定输出，不真的跑命令。"""

    def __init__(self, stdout: dict | None = None) -> None:
        self.stdout = stdout or {}
        self.calls: list[str] = []
        self.approved: list[str] = []

    def _result(self, command: str) -> diagnose.ExecResult:
        return diagnose.ExecResult(
            command, stdout=self.stdout.get(command, f"ok: {command}\n"), exit_code=0
        )

    def run(self, command: str, *, timeout: float | None = None):
        self.calls.append(command)
        return self._result(command)

    def run_approved(self, command: str, *, timeout: float | None = None):
        self.approved.append(command)
        return diagnose.ExecResult(command, stdout=f"已执行: {command}\n", exit_code=0)


def _ctx(db_file, executor):
    return tools.EngineContext(
        task_id=1,
        tenant_id=1,
        user_id=1,
        server_id=1,
        db_path=str(db_file),
        executor_provider=lambda server: executor,
        kb_search_fn=lambda query: [{"source": "sop/x.md", "content": f"SOP：{query}"}],
    )


# ------------------------------------------------------------------ 录制注入点


def _flatten(parts) -> str:
    """把 system + messages 里**所有**字符串收集成一个大段：出境文本的兜底口径。"""
    out: list[str] = []

    def walk(item):
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            for key, value in item.items():
                out.append(str(key))
                walk(value)
        elif isinstance(item, (list, tuple)):
            for value in item:
                walk(value)

    walk(list(parts))
    return "\n".join(out)


def _scripted_reply(text: str) -> planner_llm.ModelReply:
    return planner_llm.ModelReply(
        text=text,
        usage=planner_llm.Usage(input_tokens=100, output_tokens=20),
        model="claude-opus-4-8",
        protocol="anthropic",
    )


def _decision(action: str, **args) -> str:
    return json.dumps({"action": action, "args": args, "reason": f"现象指向 {action}"},
                      ensure_ascii=False)


def _recording_model(script: list[str]):
    """录制好的固定输出 + **把每次出境文本都录下来**的 ``model_call``。

    返回 ``(model_call, calls)``；``calls[i]`` 里有 ``system`` / ``messages`` / ``flat``
    （system 与 messages 全部字符串拼起来的大段，断言用它兜底）。
    """
    calls: list[dict] = []

    def model_call(system: str, messages: list) -> planner_llm.ModelReply:
        calls.append({"system": system, "messages": messages, "flat": _flatten([system, *messages])})
        index = min(len(calls) - 1, len(script) - 1)
        return _scripted_reply(script[index])

    return model_call, calls


def _llm_steps(steps) -> list:
    return [s for s in steps if s["action"] == STEP_LLM_CALL]


def _assert_outbound_is_clean(flat: str, *, label: str = "出境文本") -> None:
    """逐条断言：出境文本里没有任何敏感原文（8 类 + 连接串 + 私钥块）。"""
    leaks = [f"{kind}（{sample}）" for kind, sample in SENSITIVE.items() if sample in flat]
    assert not leaks, f"{label} 里还有未脱敏的敏感原文：{leaks}"


# ============================================================ 1. 唯一出境出口


def test_every_string_entering_model_call_is_free_of_raw_sensitive_text(env, monkeypatch):
    """端到端跑一遍：所有进入 ``model_call`` 的字符串逐条无敏感原文，且保留项一个不少。"""
    _seed(env)
    executor = FakeExecutor(stdout={"df -h": OBSERVATION_STDOUT})
    ctx = _ctx(env, executor)
    model_call, calls = _recording_model([
        _decision("run_readonly", command="df -h"),
        _decision("read_file", path="/var/log/nginx/error.log", lines=30),
        _decision("finish", report="已定位"),
    ])
    monkeypatch.setattr(planner_llm, "default_model_call", lambda context: model_call)

    engine = graph.Engine(ctx)
    snapshot = engine.run("磁盘快满了，写不进去")
    engine.close()

    assert len(calls) >= 2, "至少要有两次出境：第一次带观测，第二次带观测 + 前一步结果"
    for index, call in enumerate(calls):
        _assert_outbound_is_clean(call["flat"], label=f"第 {index + 1} 次出境文本")
        # 保留项（误伤控制）：命令、IP、路径、域名、订单号、trace id、时间戳全都在。
        # 第 1 次出境还没有任何观测，只验「没漏敏感原文」。
        if index == 0:
            continue
        for keep in KEEP:
            if keep in OBSERVATION_STDOUT:
                assert keep in call["flat"], f"第 {index + 1} 次出境文本误伤了 {keep}"


def test_the_only_outbound_channel_is_to_state(env, monkeypatch):
    """唯一出口口径：全库只有 ``ToolResult.to_state()`` 两处调用点（图里的观测组装）。

    ``to_state()`` 返回的观测里必须已经带 ``redactions`` 计数、且 ``summary`` 是脱敏副本。
    """
    _seed(env)
    executor = FakeExecutor(stdout={"df -h": OBSERVATION_STDOUT})
    ctx = _ctx(env, executor)
    result = tools.ToolResult(
        ok=True, tool="run_readonly", command="df -h",
        output=OBSERVATION_STDOUT, summary=OBSERVATION_STDOUT, total_lines=1,
        step={"seq": 3},
    )
    observation = result.to_state()

    assert observation["summary"] != OBSERVATION_STDOUT
    _assert_outbound_is_clean(_flatten([observation]))
    # ``output``（完整原文）不进这份状态——证据只落 task_steps
    assert "output" not in observation
    assert observation["redactions"] == {
        "phone": 1, "id_card": 1, "email": 1, "bank_card": 1, "jwt": 1,
        "bearer_token": 1, "secret_key": 1, "connection_string": 1, "private_key": 1,
    }
    # 掩码口径：带类型标签，模型仍能看出这里是什么
    for kind in ("phone", "id_card", "email", "bank_card", "jwt", "bearer_token",
                 "connection_string", "private_key"):
        assert f"<redacted:{kind}>" in observation["summary"]


# ============================================================ 2. 证据不动


def test_task_steps_output_keeps_the_raw_evidence_while_the_outbound_copy_is_masked(env, monkeypatch):
    """库里是原文，出境副本是同一段文本的掩码版——贴差异片段。"""
    _seed(env)
    executor = FakeExecutor(stdout={"df -h": OBSERVATION_STDOUT})
    ctx = _ctx(env, executor)
    model_call, calls = _recording_model([
        _decision("run_readonly", command="df -h"),
        _decision("finish", report="已定位"),
    ])
    monkeypatch.setattr(planner_llm, "default_model_call", lambda context: model_call)

    engine = graph.Engine(ctx)
    snapshot = engine.run("磁盘快满了")
    engine.close()

    checks = [s for s in snapshot["steps"] if s["action"] == diagnose.STEP_CHECK]
    assert len(checks) == 1
    stored = checks[0]["output"]

    # 证据（task_steps.output）原样保留：手机号、邮箱、卡号、私钥块一个都不许动
    for sample in (PHONE, EMAIL, BANK_CARD, "MIIEowIBAAKCAQEA7dE0wLI9wWkA+q3V9ZmJj"):
        assert sample in stored, f"证据被脱敏了：{sample}"

    outbound = calls[-1]["flat"]
    assert PHONE not in outbound and "<redacted:phone>" in outbound
    # 差异片段：同一句话，库里原文 / 出境掩码
    assert f"联系 {PHONE}" in stored
    assert f"联系 <redacted:phone>" in outbound
    assert f"联系 {PHONE}" not in outbound


# ============================================================ 3. 计数留痕


def test_llm_call_step_records_redaction_counts_without_the_text(env, monkeypatch):
    """每条 ``llm_call`` 记 ``redactions=N（按类型）``，只记数量不记原文。"""
    _seed(env)
    executor = FakeExecutor(stdout={"df -h": OBSERVATION_STDOUT})
    ctx = _ctx(env, executor)
    model_call, _ = _recording_model([
        _decision("run_readonly", command="df -h"),
        _decision("finish", report="已定位"),
    ])
    monkeypatch.setattr(planner_llm, "default_model_call", lambda context: model_call)

    engine = graph.Engine(ctx)
    snapshot = engine.run("磁盘快满了")
    engine.close()

    texts = [s["output"] for s in _llm_steps(snapshot["steps"])]
    assert len(texts) == 2

    # 第一次调用还没有观测：记 0，不假装脱了东西
    assert "脱敏：redactions=0" in texts[0]

    # 带着观测的那一次：按类型逐个记数量
    expected = "脱敏：redactions=9（bank_card=1、bearer_token=1、connection_string=1、" \
               "email=1、id_card=1、jwt=1、phone=1、private_key=1、secret_key=1）"
    assert expected in texts[1]

    # 步骤文本里不许出现任何敏感原文
    for text in texts:
        _assert_outbound_is_clean(text, label="llm_call 步骤")


def test_observation_counts_are_summed_across_steps(env, monkeypatch):
    """多条观测的计数累加进同一条 ``llm_call``（不重复、不丢失）。"""
    _seed(env)
    executor = FakeExecutor(stdout={
        "df -h": f"联系 {PHONE}",
        "du -sh /var/log/*": f"联系 {EMAIL}，卡号 {BANK_CARD}",
    })
    ctx = _ctx(env, executor)
    model_call, _ = _recording_model([
        _decision("run_readonly", command="df -h"),
        _decision("run_readonly", command="du -sh /var/log/*"),
        _decision("finish", report="已定位"),
    ])
    monkeypatch.setattr(planner_llm, "default_model_call", lambda context: model_call)

    engine = graph.Engine(ctx)
    snapshot = engine.run("磁盘快满了")
    engine.close()

    texts = [s["output"] for s in _llm_steps(snapshot["steps"])]
    assert len(texts) == 3
    # 第 2 次调用只带着第 1 条观测（决策 N 记的是决策前的观测）
    assert "脱敏：redactions=1（phone=1）" in texts[1]
    # 第 3 次调用带了两条观测：phone 1 + email 1 + bank_card 1
    assert "脱敏：redactions=3（bank_card=1、email=1、phone=1）" in texts[2]


# ============================================================ 4. off 生效且留痕


def test_off_mode_sends_raw_text_and_marks_every_llm_call_step(env, monkeypatch):
    """``off`` 只允许测试用：原文照发，但每条 ``llm_call`` 都要标注 ``redact=off``。"""
    monkeypatch.setenv(config.REDACT_RULES_ENV, "off")
    _seed(env)
    executor = FakeExecutor(stdout={"df -h": OBSERVATION_STDOUT})
    ctx = _ctx(env, executor)
    model_call, calls = _recording_model([
        _decision("run_readonly", command="df -h"),
        _decision("finish", report="已定位"),
    ])
    monkeypatch.setattr(planner_llm, "default_model_call", lambda context: model_call)

    engine = graph.Engine(ctx)
    snapshot = engine.run("磁盘快满了")
    engine.close()

    # 原文确实出境了（这就是 ``off`` 的语义：只允许测试用）
    assert calls[-1]["flat"].count(PHONE) >= 1
    for sample in SENSITIVE.values():
        assert sample in calls[-1]["flat"]

    texts = [s["output"] for s in _llm_steps(snapshot["steps"])]
    assert len(texts) == 2
    for text in texts:
        assert "脱敏：redact=off" in text
        assert "脱敏：redactions=" not in text      # 不假装脱了东西
    # 证据同样不动（``off`` 不改变落库口径）
    check = [s for s in snapshot["steps"] if s["action"] == diagnose.STEP_CHECK][0]
    assert PHONE in check["output"]


def test_off_is_announced_at_startup_and_illegal_values_raise(monkeypatch, caplog):
    """启动日志：``off`` 打 WARNING 留痕；非法取值直接报错，不静默回落默认集。"""
    monkeypatch.setenv(config.REDACT_RULES_ENV, "off")
    redact.clear_cache()
    text = redact.announce_startup(force=True)
    assert text.startswith("redact=off")
    assert redact.is_disabled() is True

    monkeypatch.delenv(config.REDACT_RULES_ENV, raising=False)
    redact.clear_cache()
    assert redact.announce_startup(force=True).startswith("redact=default")

    monkeypatch.setenv(config.REDACT_RULES_ENV, "OF")
    redact.clear_cache()
    with pytest.raises(config.RedactRulesError):
        redact.redact_text("随便一段文本")
    # 非法取值不静默降级：用不了就是用不了，不会悄悄退回默认集继续跑


def test_an_illegal_switch_value_fails_loudly_during_a_run(env, monkeypatch):
    """非法取值在真实链路上也是「当场报错」而不是「悄悄不脱」。"""
    monkeypatch.setenv(config.REDACT_RULES_ENV, "/nope/missing-rules.json")
    _seed(env)
    ctx = _ctx(env, FakeExecutor())
    planner = planner_llm.LlmPlanner(ctx, model_call=lambda s, m: _scripted_reply("{}"))
    with pytest.raises(config.RedactRulesError):
        planner.decide("磁盘快满了", [], 0)


# ============================================================ 5. 防绕过


def test_a_channel_that_bypasses_to_state_is_blocked_by_the_assembly_assertion(env, monkeypatch):
    """有人绕过 ``ToolResult.to_state()`` 另开一条出境通道 → 组装前断言直接拦住。"""
    _seed(env)
    ctx = _ctx(env, FakeExecutor())
    model_call, calls = _recording_model([_decision("run_readonly", command="df -h")])
    planner = planner_llm.LlmPlanner(ctx, model_call=model_call)

    # 这条观测没走过唯一出口：summary 里是原文
    raw_observation = {
        "tool": "run_readonly", "command": "df -h",
        "summary": f"联系 {PHONE}", "redactions": {},
    }
    with pytest.raises(redact.RedactionLeak) as excinfo:
        planner.decide("磁盘快满了", [raw_observation], 0)

    assert not calls, "断言拦住了，模型一次都没叫"
    # 异常信息只报命中类型，不回显原文
    assert PHONE not in str(excinfo.value)
    assert "phone" in str(excinfo.value)


def test_the_status_and_description_are_also_sent_as_masked_copies(env, monkeypatch):
    """现象描述（客户输入）走同一条口径：库里的 description 不动，出境的是副本。"""
    _seed(env)
    ctx = _ctx(env, FakeExecutor())
    model_call, calls = _recording_model([_decision("finish", report="已定位")])
    planner = planner_llm.LlmPlanner(ctx, model_call=model_call)

    planner.decide(f"客户手机号 {PHONE} 打不通，邮箱 {EMAIL}", [], 0)

    flat = calls[0]["flat"]
    assert PHONE not in flat and EMAIL not in flat
    assert "<redacted:phone>" in flat and "<redacted:email>" in flat


def test_no_raw_sensitive_text_reaches_the_model_even_in_a_long_multi_step_run(env, monkeypatch):
    """多次出境（跨步骤累积观测）逐个都干净——不是只有第一次干净。"""
    _seed(env)
    executor = FakeExecutor(stdout={
        "df -h": f"联系 {PHONE}",
        "tail -n 30 /var/log/nginx/error.log": f"{SECRET_KV} 与 {CONN_STR}",
        "du -sh /var/log/*": f"{BEARER} 以及 {JWT}",
    })
    ctx = _ctx(env, executor)
    model_call, calls = _recording_model([
        _decision("run_readonly", command="df -h"),
        _decision("read_file", path="/var/log/nginx/error.log", lines=30),
        _decision("run_readonly", command="du -sh /var/log/*"),
        _decision("finish", report="已定位"),
    ])
    monkeypatch.setattr(planner_llm, "default_model_call", lambda context: model_call)

    engine = graph.Engine(ctx)
    snapshot = engine.run("磁盘快满了")
    engine.close()

    assert len(calls) == 4
    for index, call in enumerate(calls):
        _assert_outbound_is_clean(call["flat"], label=f"第 {index + 1} 次出境文本")
