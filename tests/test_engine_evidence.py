"""报告「结论 ↔ 证据」绑定与校验验收（看板卡 t_94a82fa1）。

依据 docs/垂直Agent开发方案.md §排查引擎：
- 四条硬约束第 1 条 **证据绑定**：每条结论必须能点回「哪条命令、哪段输出」，
  校验片段真在该步输出里，否则该结论判无效；
- **报告口径**（2026-10-26 用户定）：报告正文用模板生成（确定性、可测、省 token），不调 LLM；
  更自然的叙述由用户在对话框里按需让 LLM 生成，那份文本单独标注「AI 生成」，
  不替换模板报告、不参与证据校验。

验收点：真片段通过 / 假片段判 unverified（不静默丢弃也不当真）/ 无证据的结论不许进 sections /
report.md 里能追到证据引用。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from ops_agent import auth, db
from ops_agent.app import create_app
from ops_agent.engine import evidence

PASSWORD = "correct horse battery staple"

#: df -h 95% 的真实落库输出（工具层 format_output 的口径：stdout + [exit N]）
DF_95 = (
    "Filesystem      Size  Used Avail Use% Mounted on\n"
    "/dev/vda1        40G   38G  2.1G  95% /\n"
    "[exit 0]"
)
MEM_OK = (
    "              total        used        free      shared  buff/cache   available\n"
    "Mem:          15941        2000       13000          200        1500        13941\n"
    "[exit 0]"
)
LOAD_LINE = " 09:12:01 up 3 days, load average: 12.50, 8.00, 4.00\n[exit 0]"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _step(step_id: int, seq: int, action: str, command: str | None, output: str, *, server_id: int = 1) -> dict:
    """一条 ``task_steps`` 行（带机器信息，接口层 _load_steps_with_server 的下发形状）。"""
    return {
        "id": step_id,
        "task_id": 1,
        "seq": seq,
        "action": action,
        "command": command,
        "output": output,
        "created_at": _now(),
        "server_id": server_id,
        "server_name": "prod-web-01",
        "server_host": "10.0.0.11",
    }


def _task(status: str = "done") -> dict:
    return {
        "id": 1,
        "title": "生产机磁盘满了，日志写不进去",
        "status": status,
        "server_id": 1,
        "server_name": "prod-web-01",
        "server_host": "10.0.0.11",
        "created_at": "2026-10-26T00:00:00Z",
        "finished_at": "2026-10-26T00:01:00Z",
    }


def _df_steps() -> list[dict]:
    return [
        _step(1, 1, "plan", None, "排查计划"),
        _step(2, 2, "check", "df -h", DF_95),
        _step(3, 3, "check", "free -m", MEM_OK),
        _step(4, 4, "check", "uptime", LOAD_LINE),
    ]


# ==================================================================== 1. 片段校验


@pytest.mark.parametrize(
    ("quote", "output", "expected"),
    [
        ("95% /", DF_95, True),                      # 原样子串
        ("40G   38G  2.1G  95%", DF_95, True),       # 真片段（跨字段）
        (" 95%   / ", DF_95, True),                  # 首尾空白
        ("Use%  Mounted on", DF_95, True),           # 表头行
        ("95% /\n[exit 0]", DF_95, True),            # 跨行：去空白后仍能对上
        ("   95%   [ exit 0 ]  ", DF_95, False),     # 内容不同就不成立
        ("100% /", DF_95, False),                    # 假片段
        ("", DF_95, False),                          # 空片段一律不成立
        ("   ", DF_95, False),                       # 全空白同样不成立
        ("95% /", "", False),                        # 输出为空
    ],
)
def test_quote_in_output_matches_after_whitespace_normalization(quote, output, expected):
    """校验口径就是「去空白后子串匹配」：缩进 / 换行 / 多余空白不影响，内容对不上就不成立。"""
    assert evidence.quote_in_output(quote, output) is expected


def test_normalize_ws_collapses_tabs_newlines_and_strips_edges():
    assert evidence.normalize_ws(" a \n\t b  c ") == "a b c"
    assert evidence.normalize_ws(None) == ""


# ==================================================================== 2. 结论校验


def test_verify_claim_passes_when_the_quote_is_really_in_the_output():
    steps = _df_steps()
    ok, bad = evidence.verify_claim(
        {"conclusion": "磁盘使用率已达 95%", "evidence": [{"step_id": 2, "quote": "/dev/vda1 40G 38G 2.1G 95% /"}]},
        steps,
    )
    assert bad is None
    assert ok == {
        "conclusion": "磁盘使用率已达 95%",
        "evidence": [{"step_id": 2, "quote": "/dev/vda1 40G 38G 2.1G 95% /"}],
    }


def test_verify_claim_flags_a_fabricated_quote_as_unverified():
    """假片段必须判无效，而且给出可展示的原因（页面上标红）。"""
    steps = _df_steps()
    ok, bad = evidence.verify_claim(
        {"conclusion": "磁盘使用率已达 100%", "evidence": [{"step_id": 2, "quote": "100% /"}]},
        steps,
    )
    assert ok is None
    assert bad is not None
    assert bad["reason"] == evidence.UNVERIFIED_REASON_VALIDATION_FAILED
    assert evidence.UNVERIFIED_MARKER in bad["reason_label"]
    item = bad["evidence"][0]
    assert item["step_id"] == 2                              # 指回是哪条步骤
    assert item["reason"] == evidence.UNVERIFIED_REASON_QUOTE_NOT_FOUND   # 哪段引用对不上


def test_verify_claim_flags_a_step_id_that_does_not_exist():
    steps = _df_steps()
    ok, bad = evidence.verify_claim(
        {"conclusion": "内存爆表", "evidence": [{"step_id": 999, "quote": "Mem: ..."}]},
        steps,
    )
    assert ok is None
    assert bad["reason"] == evidence.UNVERIFIED_REASON_VALIDATION_FAILED
    assert bad["evidence"][0]["step_id"] is None
    assert bad["evidence"][0]["reason"] == evidence.UNVERIFIED_REASON_STEP_NOT_FOUND


def test_claim_without_any_evidence_is_unverified_not_silently_dropped():
    """无证据的结论不允许进 sections，但也不能被静默丢弃：进 unverified，原因写明。"""
    ok, bad = evidence.verify_claim({"conclusion": "服务已经恢复了", "evidence": []}, _df_steps())
    assert ok is None
    assert bad["reason"] == evidence.UNVERIFIED_REASON_NO_EVIDENCE
    assert evidence.UNVERIFIED_MARKER in bad["reason_label"]
    assert bad["evidence"] == []


def test_one_bad_evidence_invalidates_the_whole_claim():
    """半真半假比没有结论更危险：只要有一条证据对不上，整条结论判无效。"""
    steps = _df_steps()
    ok, bad = evidence.verify_claim(
        {
            "conclusion": "磁盘满且日志在报错",
            "evidence": [
                {"step_id": 2, "quote": "95% /"},
                {"step_id": 2, "quote": "disk full"},   # 这条是编的
            ],
        },
        steps,
    )
    assert ok is None
    assert bad["evidence"][0].get("reason") is None      # 第一条本身是对的，不带原因码
    assert bad["evidence"][1]["reason"] == evidence.UNVERIFIED_REASON_QUOTE_NOT_FOUND


def test_verify_claims_keeps_input_order_and_splits_cleanly():
    steps = _df_steps()
    claims = [
        {"conclusion": "真片段", "evidence": [{"step_id": 2, "quote": "95% /"}]},
        {"conclusion": "假片段", "evidence": [{"step_id": 2, "quote": "nope"}]},
        {"conclusion": "没证据", "evidence": []},
        {"conclusion": "又一个真片段", "evidence": [{"step_id": 3, "quote": "15941  2000"}]},
    ]
    verified, unverified = evidence.verify_claims(claims, steps)
    assert [item["conclusion"] for item in verified] == ["真片段", "又一个真片段"]
    assert [item["conclusion"] for item in unverified] == ["假片段", "没证据"]


# ==================================================================== 3. 模板报告


def test_template_claims_are_deterministic_and_bound_to_the_emitting_step():
    """模板结论：阈值越线才形成结论，证据行取自真实输出；同一输入两次跑结果一致。"""
    steps = _df_steps()
    metrics = [
        {"key": "disk", "label": "磁盘最高使用率", "value": "95%", "state": "danger"},
        {"key": "memory", "label": "内存使用率", "value": "12%（2000/15941 MB）", "state": "ok"},
        {"key": "load", "label": "1 分钟负载", "value": "12.5", "state": "danger"},
    ]
    first = evidence.template_claims(steps=steps, metrics=metrics, description="磁盘满了")
    assert evidence.template_claims(steps=steps, metrics=metrics, description="磁盘满了") == first

    claims = {claim["conclusion"]: claim for claim in first}
    disk = next(v for k, v in claims.items() if "磁盘使用率已达" in k)
    assert disk["evidence"] == [{"step_id": 2, "quote": "/dev/vda1        40G   38G  2.1G  95% /"}]

    # 内存 12%、负载 12.5 都没越线：模板不形成结论，也就没有「结论 → 证据」的绑定义务
    assert not any("内存" in k for k in claims)
    assert not any("负载" in k for k in claims)


def test_build_report_binds_conclusions_to_evidence_and_numbering_is_stable():
    report = evidence.build_report(task=_task(), steps=_df_steps(), description="磁盘满了")

    assert report["generated_by"] == evidence.GENERATED_BY_TEMPLATE
    assert report["verification"] == {
        "verified_claims": 1,
        "unverified_claims": 0,
        "evidence_items": 1,
        "all_verified": True,
    }

    by_key = {section["key"]: section for section in report["sections"]}
    # 契约向后兼容：原五段 + 证据段一个不少
    assert {"phenomenon", "process", "findings", "actions", "conclusion", "evidence"} <= set(by_key)
    for section in report["sections"]:
        assert isinstance(section["evidence"], list)      # 每段都带 evidence 字段

    findings = by_key["findings"]
    assert "[E1]" in findings["body"]
    assert findings["body"] == "- 磁盘使用率已达 95%，接近上限，随时可能写满。[E1]"
    assert findings["evidence"] == [{"step_id": 2, "quote": "/dev/vda1        40G   38G  2.1G  95% /"}]

    evidence_section = by_key["evidence"]
    assert evidence.EVIDENCE_INDEX_HEADING in evidence_section["body"]
    assert "[E1]" in evidence_section["body"]
    # 机器 + 命令 + 被引用的输出行都在证据段里（结论能点回去核对）
    assert "prod-web-01（10.0.0.11）" in evidence_section["body"]
    assert "`df -h`" in evidence_section["body"]


def test_unverified_conclusions_are_excluded_from_sections_but_not_dropped():
    """一条检查都没跑：结论没有证据可绑 → 不进 sections，进 unverified，页面/markdown 显式标红。"""
    steps = [_step(1, 1, "plan", None, "排查计划"), _step(2, 2, "report", None, "# 报告")]
    report = evidence.build_report(task=_task(), steps=steps, description="磁盘满了")

    assert report["verification"]["unverified_claims"] == 1
    assert report["unverified"][0]["reason"] == evidence.UNVERIFIED_REASON_NO_EVIDENCE

    findings = next(section for section in report["sections"] if section["key"] == "findings")
    conclusion_text = report["unverified"][0]["conclusion"]
    assert conclusion_text not in findings["body"]            # 没进 findings 正文
    assert all(conclusion_text not in section["body"] for section in report["sections"])
    assert "未核实" in report["markdown"]                     # 但 markdown 里明说了
    assert conclusion_text in report["markdown"]              # 不静默丢弃


def test_report_markdown_carries_the_evidence_references_and_quotes():
    """report.md 附件与页面同源：证据编号和被引用的输出行都得在里面。"""
    report = evidence.build_report(task=_task(), steps=_df_steps(), description="磁盘满了")
    markdown = report["markdown"]

    assert markdown.startswith("# 排查报告 · prod-web-01")
    assert "[E1]" in markdown
    assert evidence.EVIDENCE_INDEX_HEADING in markdown
    assert "/dev/vda1        40G   38G  2.1G  95% /" in markdown
    assert "生成方式：模板生成" in markdown
    assert "AI 生成" not in markdown                          # 没有模型叙述时不能出现这个标记


def test_ai_narrative_is_labelled_and_excluded_from_evidence_validation():
    """LLM 按需生成的叙述：单独标注、不替换模板结论、不参与证据校验。"""
    steps = _df_steps()
    steps.append(_step(5, 5, "report", None, "结论摘要\n\n## 模型结论\n\n磁盘被日志撑满，建议清理归档。\n\n## 说明\n\n补充"))
    report = evidence.build_report(task=_task(), steps=steps, description="磁盘满了")

    ai = next(section for section in report["sections"] if section["key"] == "ai_narrative")
    assert ai["source"] == evidence.SOURCE_AI
    assert evidence.AI_MARKER in ai["title"]
    assert ai["body"] == "磁盘被日志撑满，建议清理归档。"
    assert ai["evidence"] == []                              # 不参与证据校验

    findings = next(section for section in report["sections"] if section["key"] == "findings")
    assert findings["body"].endswith("[E1]")                 # 模板结论一个没少
    assert "AI 生成" in report["markdown"]
    # AI 叙述里的内容不能替代模板结论
    assert "模板生成" in report["markdown"]


def test_template_claim_quote_is_extracted_from_a_real_output_line():
    """指标结论的证据行必须真的能在校验里对上（quote_for_metric 不猜）。"""
    df = _step(2, 2, "check", "df -h", DF_95)
    assert evidence.quote_for_metric("disk", df["output"]) == "/dev/vda1        40G   38G  2.1G  95% /"
    assert evidence.quote_for_metric("memory", MEM_OK) == "Mem:          15941        2000       13000          200        1500        13941"
    assert evidence.quote_for_metric("load", LOAD_LINE) == "09:12:01 up 3 days, load average: 12.50, 8.00, 4.00"
    # 输出里没有对应的行 → None，调用方拿不到证据就进 unverified
    assert evidence.quote_for_metric("disk", "[exit 0]") is None


# ==================================================================== 4. 接口


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    db_file = tmp_path / "ops-agent.db"
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OPS_AGENT_SECRET", raising=False)
    monkeypatch.delenv("OPS_AGENT_ENGINE", raising=False)
    monkeypatch.delenv("OPS_AGENT_RECORD", raising=False)
    monkeypatch.delenv("OPS_AGENT_REPLAY", raising=False)

    db.init_db(db_file)
    con = sqlite3.connect(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany(
            "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)",
            [(1, "acme", _now())],
        )
        con.execute(
            "INSERT INTO users (id, username, password_hash, tenant_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (1, "alice", auth.hash_password(PASSWORD), 1, _now()),
        )
        con.execute(
            "INSERT INTO servers (id, tenant_id, name, host, port, ssh_user, created_at) VALUES (?,?,?,?,?,?,?)",
            (1, 1, "prod-web-01", "10.0.0.11", 22, "ops", _now()),
        )
        # 角色→服务器授权（卡 t_2dec723c）：member 默认看不到任何机器。本文件验的是报告
        # 与证据绑定，不是授权，所以先授权这台机器，保持既有语义
        con.execute(
            "INSERT INTO role_servers (role, server_id, created_at) VALUES (?, ?, ?)",
            ("member", 1, _now()),
        )
        con.commit()
    finally:
        con.close()
    auth.reset_caches()
    yield db_file
    auth.reset_caches()


@pytest.fixture()
def client(app_env):
    with TestClient(create_app()) as c:
        yield c


def _finish_task(
    db_file, *, title: str, steps: list[tuple[int, str, str | None, str]], status="done"
):
    """直接落一条终态任务 + 步骤（报告接口只读时间线，不需要真跑引擎）。"""
    con = sqlite3.connect(str(db_file))
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "INSERT INTO tasks (id, tenant_id, server_id, user_id, title, status, created_at, finished_at) "
            "VALUES (1, 1, 1, 1, ?, ?, ?, ?)",
            (title, status, _now(), _now()),
        )
        con.executemany(
            "INSERT INTO task_steps (task_id, seq, action, command, output, created_at, server_id) "
            "VALUES (1, ?, ?, ?, ?, ?, 1)",
            [(seq, action, command, output, _now()) for seq, action, command, output in steps],
        )
        con.execute("COMMIT")
    finally:
        con.close()


def test_report_api_returns_evidence_bindings_and_markdown_references(client, app_env):
    _login(client)
    _finish_task(
        app_env,
        title="磁盘满了",
        steps=[
            (1, "plan", None, "排查计划"),
            (2, "check", "df -h", DF_95),
            (3, "report", None, "摘要"),
        ],
    )

    resp = client.get("/opsapi/tasks/1/report")
    assert resp.status_code == 200, resp.text
    report = resp.json()["report"]

    # 新增字段
    assert report["generated_by"] == evidence.GENERATED_BY_TEMPLATE
    assert report["unverified"] == []
    assert report["verification"]["all_verified"] is True

    findings = next(section for section in report["sections"] if section["key"] == "findings")
    assert findings["evidence"] == [{"step_id": 2, "quote": "/dev/vda1        40G   38G  2.1G  95% /"}]
    assert "[E1]" in findings["body"]

    # 向后兼容：原有字段一个不少
    for key in ("task_id", "title", "headline", "status", "status_label", "server", "metrics", "sections", "markdown"):
        assert key in report, key
    assert report["markdown"].startswith("# 排查报告")
    assert any(metric["key"] == "disk" for metric in report["metrics"])

    # report.md 附件：证据编号 + 被引用的输出行都在里面
    md = client.get("/opsapi/tasks/1/report.md")
    assert md.status_code == 200
    assert "attachment; filename=" in md.headers["content-disposition"]
    body = md.text
    assert "[E1]" in body
    assert "/dev/vda1        40G   38G  2.1G  95% /" in body
    assert evidence.EVIDENCE_INDEX_HEADING in body


def test_report_api_surfaces_unverified_conclusions(client, app_env):
    """一条检查都没跑：结论没有证据 → 接口下发 unverified，markdown 显式标红，不静默丢弃。"""
    _login(client)
    _finish_task(
        app_env,
        title="帮我看看机器",
        steps=[(1, "plan", None, "排查计划"), (2, "report", None, "摘要")],
    )

    resp = client.get("/opsapi/tasks/1/report")
    assert resp.status_code == 200, resp.text
    report = resp.json()["report"]

    assert report["unverified"], "无证据的结论必须下发给前端标红"
    assert report["unverified"][0]["reason"] == evidence.UNVERIFIED_REASON_NO_EVIDENCE
    assert report["verification"]["all_verified"] is False
    for section in report["sections"]:
        assert report["unverified"][0]["conclusion"] not in section["body"]

    md = client.get("/opsapi/tasks/1/report.md").text
    assert evidence.UNVERIFIED_MARKER in md
    assert report["unverified"][0]["conclusion"] in md


def _login(client: TestClient) -> None:
    resp = client.post("/opsapi/auth/login", json={"username": "alice", "password": PASSWORD})
    assert resp.status_code == 200, resp.text
