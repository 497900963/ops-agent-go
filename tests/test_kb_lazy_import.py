"""惰性导入验收（卡 t_321f4af1）：核心安装不拉 torch / sentence-transformers / numpy。

依据看板卡 t_321f4af1：
- ``pyproject.toml`` 把知识库重依赖挪进 ``[kb]`` extra，主依赖只剩运行必需项；
- ``ops_agent/kb.py`` 顶层**不得** ``import numpy`` / ``import torch`` /
  ``import sentence_transformers``——缺依赖时 ``import ops_agent`` 也不能炸；
- 真正做向量运算（入库 / 检索 / 编码）时才延迟导入，缺了就抛
  :class:`ops_agent.kb.KnowledgeBaseUnavailable`（带 :data:`KB_INSTALL_HINT`）；
- CLI 转退出码 2 + 可读提示，``/opsapi/kb/search`` 转 503，不影响其它接口。

测试策略：子进程里把 numpy / torch / sentence_transformers / transformers 从导入路径
屏蔽掉，模拟「只装了核心（没装 [kb] extra）」的真实环境——比 monkeypatch 模块属性更
接近用户拿到手的交付形态（顶层 import 是否干净只有真缺依赖才暴露得出来）。
"""

from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest

from ops_agent import kb

#: 知识库 embedding 栈的根模块（顶层出现任何一个都算没做干净）
KB_DEPENDENCIES = ("numpy", "torch", "sentence_transformers", "transformers", "huggingface_hub")

#: 子进程里的探针脚本：屏蔽依赖后走一遍「导入 → 缺依赖报错」路径
#: 注意脚本内所有其它花括号都要转义成 {{ }}，只留 BLOCKED 一个 .format 占位。
_PROBE = textwrap.dedent(
    """
    import builtins
    import sys

    BLOCKED = {!r}
    for mod in BLOCKED:
        sys.modules.pop(mod, None)
    _real_import = builtins.__import__

    def _blocked_import(name, *args, **kwargs):
        if name.split(".")[0] in BLOCKED:
            raise ImportError("{{0}} 被屏蔽（模拟核心安装无 [kb] extra）".format(name))
        return _real_import(name, *args, **kwargs)

    builtins.__import__ = _blocked_import

    import ops_agent  # noqa: F401  缺知识库依赖也必须能 import
    import ops_agent.kb as kb

    print("IMPORT_OK")
    print("HINT=" + kb.KB_INSTALL_HINT)

    # 三条真正要向量运算的入口都必须抛带可读提示的异常，而不是裸 ImportError
    for fn, args in ((kb.search, ("nginx",)), (kb.ingest, (["x"],)), (kb.embed_texts, (["x"],))):
        try:
            fn(*args)
        except kb.KnowledgeBaseUnavailable as exc:
            print("{{0}}->KBU:{{1}}".format(fn.__name__, exc))
        except Exception as exc:  # noqa: BLE001 - 探针里统一归类
            print("{{0}}->WRONG:{{1}}:{{2}}".format(fn.__name__, type(exc).__name__, exc))
        else:
            print("{{0}}->NO_ERROR".format(fn.__name__))
    """
).format(tuple(KB_DEPENDENCIES))


def _run_core_only_probe() -> subprocess.CompletedProcess[str]:
    """起一个子进程，在屏蔽知识库重依赖的环境里跑探针。"""
    return subprocess.run(
        [sys.executable, "-c", _PROBE],
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_import_ops_agent_without_kb_deps_does_not_crash():
    """核心安装（无 torch/numpy/sentence-transformers）下 ``import ops_agent`` 不炸。"""
    result = _run_core_only_probe()
    assert result.returncode == 0, f"stderr={result.stderr}\nstdout={result.stdout}"
    assert "IMPORT_OK" in result.stdout
    assert kb.KB_INSTALL_HINT in result.stdout


def test_kb_functions_raise_readable_error_without_deps():
    """缺依赖时 kb.search / kb.ingest / kb.embed_texts 都抛 KnowledgeBaseUnavailable 带提示。"""
    result = _run_core_only_probe()
    assert result.returncode == 0, result.stderr
    for fn_name in ("search", "ingest", "embed_texts"):
        assert f"{fn_name}->KBU:" in result.stdout, f"{fn_name} 没抛 KnowledgeBaseUnavailable"
        assert f"{fn_name}->WRONG:" not in result.stdout
        assert f"{fn_name}->NO_ERROR" not in result.stdout
    # 提示文本要原样透传（CLI / 接口都靠它给用户可读信息）
    assert result.stdout.count(f"KBU:{kb.KB_INSTALL_HINT}") == 3


def test_kb_module_has_no_top_level_heavy_import():
    """ops_agent/kb.py 顶层不能 import numpy / torch / sentence_transformers（静态扫描）。

    这是对「惰性导入」最直接的守护：万一以后有人在顶层加回 ``import numpy``，
    核心安装会重新炸在 import 期，子进程用例（上面两条）不一定跑得到。
    """
    import ast
    from pathlib import Path

    source = Path(kb.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    offenders: list[str] = []
    # 只在模块顶层找 import：函数体内的延迟导入才是允许的位置，
    # 所以不用 ast.walk（它不分作用域），直接遍历 tree.body 的顶层语句。
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in KB_DEPENDENCIES:
                    offenders.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module and node.module.split(".")[0] in KB_DEPENDENCIES:
                offenders.append(node.module)
    assert offenders == [], f"ops_agent/kb.py 顶层不得 import 知识库重依赖：{offenders}"


@pytest.mark.parametrize(
    "func_name",
    ["search", "ingest", "embed_texts"],
)
def test_kb_functions_raise_knowledge_base_unavailable(func_name):
    """同一进程里也验证一遍（不依赖子进程）：三个入口都抛 KnowledgeBaseUnavailable。

    直接断言异常类型与提示文本——这是 CLI / 接口层转译的契约，子进程用例是交付形态
    层面的，这里是行为层面的，两条都要过。
    """
    # 把全局模型与 numpy 屏蔽，模拟缺依赖：直接替换 import 钩子最稳（不动已导入的模块表）
    import builtins

    real_import = builtins.__import__

    def blocked_import(name, *args, **kwargs):
        if name.split(".")[0] in KB_DEPENDENCIES:
            raise ImportError(f"{name} 被屏蔽")
        return real_import(name, *args, **kwargs)

    builtins.__import__ = blocked_import
    try:
        func = getattr(kb, func_name)
        args = ("nginx",) if func_name == "search" else (["x"],)
        with pytest.raises(kb.KnowledgeBaseUnavailable) as excinfo:
            func(*args)
        assert str(excinfo.value) == kb.KB_INSTALL_HINT
    finally:
        builtins.__import__ = real_import
