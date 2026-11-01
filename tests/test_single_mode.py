"""单机版补齐验收（看板卡 t_586205e6）：客户页 + 隐藏用户 + 模型全局一份 + 安装器默认 single。

装完就能用（用户 2026-10-26 定）：安装器一条命令搞定 init-db + 建 admin + 提示设密码，
不加任何新的初始化命令。本文件守的是「单机版补齐」这几件事：

- **客户视图**：`single` 下 `/tenants` 是「客户」页，列表多一个 ``last_diagnose_at``；
  `server` 下租户是内部隔离单元，响应体与既有契约逐字节一致（不加字段）。
- **导航**：`single` 只显示 总览 / 服务器 / 客户 / 智能排查 / 审计日志 / 模型配置，**没有用户**；
  模型配置两条产品线都显示、文案一致（全局模型池，不分租户）。
- **服务器页**：可选「当前客户」筛选、按客户分组、新增服务器必须选客户（下拉，不是手填 id）。
- **模型配置页**：全局模型池，可配多套、单选启用；不再出现「本租户模型配置」。
- **安装器**：默认 `OPS_AGENT_MODE=single` 并落到数据目录的 env 文件；可选 `--reset-password`；
  库里没有账号时当场喊出来，不让人启动 serve 之后才收到一串 401。
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ops_agent import auth, config, db
from ops_agent.app import create_app

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
STATIC = config.static_dir()

PASSWORD = "single-mode-password"
HASH_ITERATIONS = 1000

#: `server` 版租户响应体的既有契约（tests/test_api_tenants.py 也锁这份，逐字节一致）
TENANT_FIELDS_SERVER = {"id", "name", "created_at", "servers", "users"}


def _hash() -> str:
    return auth.hash_password(PASSWORD, iterations=HASH_ITERATIONS)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def nav_item_block(nav_source: str, href: str) -> str | None:
    """把 NAV_ITEMS 里指向 ``href`` 的那一个对象字面量抠出来（从 ``{`` 到配对的 ``}``）。

    不用「往前找 300 个字符」这种粗办法：那会越过对象边界读到下一段注释里，
    于是「模型配置没有 serverOnly」被注释里的 ``serverOnly`` 三个字冤枉掉。
    """
    marker = f'href: "{href}"'
    start = nav_source.find(marker)
    if start == -1:
        return None
    brace = nav_source.rfind("{", 0, start)
    if brace == -1:
        return None
    depth = 0
    for index in range(brace, len(nav_source)):
        char = nav_source[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return nav_source[brace : index + 1]
    return None


@pytest.fixture()
def single_world(tmp_path, monkeypatch):
    """一份 single 模式的独立环境：临时库 + 全局租户 0 + 两个客户 + 一个内置账号。

    账号 ``solo`` 绑在客户 1 上（install.sh 建 admin 的默认形态），role=member——
    单机版「登录即 admin」不看 role，这个用例顺便证明它没被 role 卡住。
    """
    db_file = tmp_path / "ops-agent-single.db"
    monkeypatch.setenv(config.MODE_ENV, config.MODE_SINGLE)
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path))
    for key in ("OPS_AGENT_SECRET", "OPS_AGENT_SESSION_TTL_SECONDS", "OPS_AGENT_COOKIE_SECURE"):
        monkeypatch.delenv(key, raising=False)

    db.init_db(db_file)
    con = sqlite3.connect(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.executemany(
            "INSERT INTO tenants (id, name) VALUES (?, ?)",
            [(config.GLOBAL_TENANT_ID, "global"), (1, "客户 A"), (2, "客户 B")],
        )
        con.execute(
            "INSERT INTO users (id, username, password_hash, tenant_id, role) "
            "VALUES (?, ?, ?, ?, ?)",
            (1, "solo", _hash(), 1, auth.ROLE_MEMBER),
        )
        con.commit()
    finally:
        con.close()

    auth.reset_caches()
    yield {"db": db_file, "client": TestClient(create_app())}
    auth.reset_caches()


# ---------------------------------------------------------- 1. 后端：客户视图字段


def test_tenant_list_carries_the_customer_view_in_single_mode(single_world):
    """single：租户行多出 ``last_diagnose_at``（客户页要显示最近排查时间）。"""
    client = single_world["client"]
    resp = client.post("/opsapi/auth/login", json={"username": "solo", "password": PASSWORD})
    assert resp.status_code == 200, resp.text

    listing = client.get("/opsapi/tenants")
    assert listing.status_code == 200
    rows = listing.json()["tenants"]
    assert [row["id"] for row in rows] == [0, 1, 2]
    for row in rows:
        assert "last_diagnose_at" in row
        assert row["last_diagnose_at"] is None  # 还没排查过
    # 既有的计数字段不动
    assert {"id", "name", "created_at", "servers", "users"} <= set(rows[0])


def test_tenant_list_keeps_the_server_contract_in_server_mode(tmp_path, monkeypatch):
    """server：契约逐字节一致，**不加** last_diagnose_at——客户视图只属于单机版。"""
    db_file = tmp_path / "ops-agent-server.db"
    monkeypatch.setenv(config.MODE_ENV, config.MODE_SERVER)
    monkeypatch.setenv("OPS_AGENT_DB", str(db_file))
    monkeypatch.setenv("OPS_AGENT_DATA_DIR", str(tmp_path))
    db.init_db(db_file)
    con = sqlite3.connect(db_file)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("INSERT INTO tenants (id, name) VALUES (?, ?)", (1, "acme"))
        con.execute(
            "INSERT INTO users (id, username, password_hash, tenant_id, role) "
            "VALUES (?, ?, ?, ?, ?)",
            (1, "boss", _hash(), 1, auth.ROLE_ADMIN),
        )
        con.commit()
    finally:
        con.close()
    auth.reset_caches()
    try:
        client = TestClient(create_app())
        resp = client.post("/opsapi/auth/login", json={"username": "boss", "password": PASSWORD})
        assert resp.status_code == 200, resp.text

        listing = client.get("/opsapi/tenants")
        assert listing.status_code == 200
        row = listing.json()["tenants"][0]
        assert set(row) == TENANT_FIELDS_SERVER, f"server 契约被改了：{sorted(row)}"

        detail = client.get("/opsapi/tenants/1")
        assert detail.status_code == 200
        assert set(detail.json()["tenant"]) == TENANT_FIELDS_SERVER
    finally:
        auth.reset_caches()


def test_last_diagnose_at_tracks_the_newest_task(single_world):
    """最近排查时间来自 tasks.created_at 的最大值，按客户各自聚，不是全表一个。"""
    db = single_world["db"]
    con = sqlite3.connect(db)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute(
            "INSERT INTO servers (name, host, port, ssh_user, tenant_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("box-a", "10.0.1.1", 22, "ops", 1, "2026-01-01T00:00:00+00:00"),
        )
        con.execute(
            "INSERT INTO tasks (tenant_id, server_id, user_id, title, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (1, 1, 1, "磁盘满了", "done", "2026-02-01T08:00:00+00:00"),
        )
        con.execute(
            "INSERT INTO tasks (tenant_id, server_id, user_id, title, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (1, 1, 1, "又满了", "done", "2026-03-01T08:00:00+00:00"),
        )
        con.commit()
    finally:
        con.close()

    client = single_world["client"]
    client.post("/opsapi/auth/login", json={"username": "solo", "password": PASSWORD})
    rows = {row["id"]: row for row in client.get("/opsapi/tenants").json()["tenants"]}
    assert rows[1]["last_diagnose_at"] == "2026-03-01T08:00:00+00:00"
    assert rows[2]["last_diagnose_at"] is None  # 客户 B 没排查过
    assert rows[1]["servers"] == 1


# ------------------------------------------------------------- 2. 前端：导航与文案


def test_nav_hides_users_and_adds_model_config_in_single_mode():
    """single 导航 = 总览 / 服务器 / 客户 / 智能排查 / 审计日志 / 模型，没有用户。"""
    nav = _read(WEB / "components" / "Nav.tsx")

    # 「用户」是 serverOnly：单机版后端压根没注册 /opsapi/users*，导航连入口都不给
    users_block = nav_item_block(nav, "/users/")
    assert users_block, "导航里缺少「用户」"
    assert "serverOnly: true" in users_block

    # 模型配置：两条产品线都显示（全局模型池），既不是 serverOnly 也没有 singleLabel
    settings_block = nav_item_block(nav, "/settings/")
    assert settings_block, "导航里缺少「模型」"
    # 2026-10-26 口径：导航项文案定为「模型」（hint 是「全局模型池」），不再叫「模型配置」
    assert 'label: "模型"' in settings_block
    assert 'hint: "全局模型池"' in settings_block
    assert "serverOnly" not in settings_block, "模型配置不该是 serverOnly（两版都是全局模型池）"
    assert "singleLabel" not in settings_block, "模型配置文案两版一致，不该有 singleLabel"

    # 口径变更（2026-10-31 拍板）：租户两条产品线都叫「租户」，singleLabel 机制移除，
    # 单机版不再有「客户」叫法。
    tenants_block = nav_item_block(nav, "/tenants/")
    assert tenants_block, "导航里缺少「租户」"
    assert 'label: "租户"' in tenants_block
    assert "singleLabel" not in tenants_block, "租户文案两版一致，不该再有 singleLabel"


def test_settings_page_carries_its_own_title():
    """顶栏眉标定义在 web/app/(app)/layout.tsx 的 KICKERS 里，而那个文件不在本卡的文件域内
    （domain-guard 拒提交），所以 /settings/ 的顶栏眉标暂时落回兜底值「SYSTEM OVERVIEW / 总览」。

    这是留给卡负责人补一行 KICKERS 的口子；在补上之前，页面自己必须有完整的标题与说明，
    不能靠顶栏兜底让人以为走错了页。
    """
    view = _read(WEB / "app" / "(app)" / "settings" / "SettingsView.tsx")
    assert 'className="page-title">模型配置<' in view
    assert "全局模型池" in view


def test_customer_page_is_mode_aware():
    """single 下租户页：表单只有 name 一个字段，列表显示服务器数 / 最近排查时间。"""
    view = _read(WEB / "app" / "(app)" / "tenants" / "TenantsView.tsx")

    assert "租户" in view and "客户" not in view, "口径变更后不再有「客户」叫法"
    assert "mode === \"single\"" in view or "SCOPE_WORD" in view
    # 租户视图的两列
    assert "服务器数" in view
    assert "最近排查时间" in view
    assert "last_diagnose_at" in view
    # 表单只有 name：POST / PATCH 的请求体只带 name，没有第二个人可填的字段
    for method in ("POST", "PATCH"):
        assert re.search(r'method:\s*"%s"[\s\S]{0,120}name: name\.trim\(\)' % method, view), method
    # server 版那套列还在
    assert "用户数" in view and "建租户时间" in view


def test_servers_page_groups_by_customer_and_requires_one():
    """服务器页：环境分区（页内筛选）+ 新增必须选租户（下拉，不是手填 id）。

    口径变更（2026-10-31 拍板）：单机版也把租户叫「租户」；**租户切换统一在顶栏
    切换器**（卡 t_139f5317），/servers 不再重复放租户下拉——只保留环境分组筛选
    （卡 t_f0e519d0）与订阅会话租户变化后整体重拉。
    """
    view = _read(WEB / "app" / "(app)" / "servers" / "ServersView.tsx")

    # 租户筛选已上移顶栏：页内不再渲染「当前租户」下拉标签（只剩注释提到概念），只按环境分区
    assert not re.search(r'>当前租户<', view), "租户下拉标签已统一到顶栏（t_139f5317）"
    assert "全部租户" not in view
    assert "tenant_id === activeCustomer" in view  # 仍按会话租户过滤显示

    # 新增弹窗里有租户下拉（required），而不是一个手填 id 的输入框
    assert 'required' in view
    assert re.search(r'选择租户', view)
    assert "placeholder=\"22\"" in view  # 原有表单还在
    assert not re.search(r'name="tenant_id"\s+type="number"', view), "租户不能是手填 id"

    # 提交时才带 tenant_id，且只在 single 下带（server 版后端 extra="forbid" 会 422）
    assert "payload.tenant_id" in view
    assert "isCustomerScope" in view

    # 会话租户上下文来自共享状态（切换由顶栏切换器触发，本页订阅后整体重拉）
    for symbol in ("activeCustomerId", "onActiveCustomerChange"):
        assert symbol in view, f"服务器页没有接入 {symbol}"
    assert "setActiveCustomerId" not in view, "切换动作由顶栏 EnvSwitcher 统一持有"


def test_customer_context_lives_in_one_place():
    """客户上下文收在 lib/api.ts：本地记忆 + best-effort 会话切换，业务接口不接受 tenant_id。"""
    api_ts = _read(WEB / "lib" / "api.ts")

    for symbol in ("Customer", "listCustomers", "activeCustomerId", "setActiveCustomerId",
                   "onActiveCustomerChange"):
        assert symbol in api_ts, f"lib/api.ts 缺少 {symbol}"
    # 会话切换走专门的一个接口，不落业务请求体
    assert "/session/tenant" in api_ts
    assert "localStorage" in api_ts


def test_model_page_is_a_global_pool_not_a_tenant_setting():
    """模型配置页：全局模型池，可配多套、单选启用；不再出现「本租户模型配置」。"""
    page = _read(WEB / "app" / "(app)" / "settings" / "page.tsx")
    view = _read(WEB / "app" / "(app)" / "settings" / "SettingsView.tsx")

    assert "模型配置" in page and "全局模型池" in page
    assert "全局模型池" in view
    assert "本租户" not in view, "模型配置不该再叫「本租户模型配置」"

    # 多套 + 单选启用：走 activate/deactivate 接口（后端同事务让位），不是 checkbox 多选
    assert "/activate" in view and "/deactivate" in view
    assert 'type="checkbox"' not in view, "启用是单选，不该用 checkbox"
    assert "添加模型" in view and "启用" in view
    # 密钥只收明文、只回元数据（指纹/有无），页面不回显
    assert "api_key_set" in view and "api_key_fingerprint" in view
    assert not re.search(r"value=\{[^}]*api_key\}", view.replace("form.api_key", ""))

    # 连通性测试 + 池/单条两种后端形态都能读
    assert "/opsapi/models" in view, "模型池接口应统一走 /opsapi/models"


# ------------------------------------------------------------- 3. 构建产物


def test_settings_route_is_in_the_static_bundle():
    """trailingSlash 导出：/settings/index.html 要在，刷新不 404。"""
    assert (STATIC / "settings" / "index.html").is_file(), "缺少 /settings/ 产物（构建：./scripts/build_web.sh）"


def test_bundle_ships_the_customer_view_and_model_pool():
    """前端改动必须真的编进产物：源码守「逻辑在」，产物守「构建没漏」。

    只挑**字符串字面量**做标记：函数名会被压缩掉，字符串不会。
    """
    chunks = STATIC / "_next" / "static" / "chunks"
    bundle = "".join(p.read_text(encoding="utf-8", errors="ignore") for p in chunks.glob("*.js"))

    for marker in (
        "当前租户",        # 服务器页的租户筛选（口径变更：租户仍叫租户）
        "全部租户",        # 筛选的默认值
        "选择租户",        # 新增服务器的必选下拉
        "模型配置",        # 导航与页标题
        "全局模型池",      # 模型配置页的口径
        "最近排查时间",    # 租户页的租户视图列
        "ops_agent.active_tenant",  # 租户上下文在 localStorage 里的键
        "/session/tenant",          # 会话切租户的接口
        "tenant-switcher",          # 顶栏租户切换器（卡 t_139f5317）
    ):
        assert marker in bundle, f"产物里缺少 {marker}（改动没重跑 scripts/build_web.sh）"


def test_every_app_route_is_served():
    """新增的 /settings/ 路由也能由同一个 FastAPI 进程取到。"""
    with TestClient(create_app()) as client:
        resp = client.get("/settings/")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]


# ------------------------------------------------------------- 4. 安装器


INSTALL = ROOT / "install.sh"


def test_installer_defaults_to_single_mode():
    """装完默认单机版：默认值 + 写进数据目录的 env 文件，不需要任何初始化子命令。"""
    script = _read(INSTALL)
    assert 'MODE="${OPS_AGENT_MODE:-single}"' in script
    assert "OPS_AGENT_MODE=%s" in script
    assert "env" in script and "chmod 600" in script
    # 产品线只认 single / server，拼错直接 die，不静默降级
    assert re.search(r"case \"\$MODE\".*single\|server", script, re.DOTALL)


def test_installer_offers_reset_password_without_a_new_cli_command():
    """--reset-password 是安装器的一个开关，不是新的 CLI 子命令。"""
    script = _read(INSTALL)
    assert "--reset-password" in script
    assert "RESET_PASSWORD" in script
    # 走 create-user 的哈希口径，只改 password_hash（users 表没有 updated_at 列）
    assert "UPDATE users SET password_hash" in script
    assert "updated_at = ?" not in script


def test_installer_shouts_when_no_admin_exists():
    """库里没有账号就要当场喊出来：装完打开页面只能登不进去，不该让人启动后才撞到 401。"""
    script = _read(INSTALL)
    assert "count_users" in script
    assert "还没有任何账号" in script
    assert re.search(r"先跑 install\.sh|create-user", script)
