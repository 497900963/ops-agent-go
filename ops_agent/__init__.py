"""ops-agent：运维类垂直 agent。

包结构（后端骨架）：
- :mod:`ops_agent.cli`   —— 命令行入口，`ops-agent serve` 一条命令起服务
- :mod:`ops_agent.app`   —— FastAPI 应用，一个进程同时 serve 前端静态产物与 /opsapi 接口
- :mod:`ops_agent.api`   —— /opsapi 路由的挂载点，后续能力按模块往里加
- :mod:`ops_agent.config`—— 运行期配置（db 路径、静态目录、监听地址）

依据：docs/垂直Agent数据库-SQLite模式.md §打包（uv pip install → ops-agent serve）。
"""

try:  # 单一真源：版本只在 pyproject.toml 里写一次，这里从包元数据读
    from importlib.metadata import PackageNotFoundError as _PkgNotFound
    from importlib.metadata import version as _pkg_version

    try:
        __version__ = _pkg_version("ops-agent")
    except _PkgNotFound:  # 源码目录直接跑（没装包）时回落
        __version__ = "0.1.1"
except Exception:  # 元数据不可用（极端裁剪环境）也不能让 import 失败
    __version__ = "0.1.1"

__all__ = ["__version__"]
