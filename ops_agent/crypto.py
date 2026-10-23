"""凭证加密：age（X25519 + ChaCha20-Poly1305）加密，库里只有密文。

依据：
- docs/垂直Agent开发方案.md §架构要求（差异化卖点：凭证加密保管）
- docs/垂直Agent数据库-SQLite模式.md §表结构（``credentials.encrypted_blob BLOB``，
  「age 加密后的 blob，不存明文」）

硬边界（本模块的存在理由）：

1. **明文只在内存里**：:func:`encrypt` 吃 bytes、吐 age 二进制；:func:`decrypt` 反之。
   没有任何函数把明文写文件、写日志、写 db。
2. **密钥不进 db**：age 身份（私钥）来自**库文件之外**的文件，路径由
   :func:`ops_agent.config.age_identity_path` 决定（``OPS_AGENT_AGE_IDENTITY`` >
   ``~/.ops-agent/age-identity.txt``，0600）。库被拷走也解不开——这是卖点本身。
3. **用的是真 age 格式**：密文以 ``age-encryption.org/v1`` 开头，任何 age 实现
   （``age -d -i key.txt``、rage、pyrage）都能解。实现选 ``pyrage``（rage 的 Python
   绑定，Rust 实现），不自己搓密码学。
4. **解密失败要吵**：错误密钥 / 密文被截断一律抛 :class:`DecryptFailed`，绝不返回空
   或「猜」出来的明文。
"""

from __future__ import annotations

import os
from pathlib import Path

from . import config

try:  # pragma: no cover - 依赖缺失只可能是装包环境坏了
    import pyrage
except ImportError:  # pragma: no cover
    pyrage = None  # type: ignore[assignment]

__all__ = [
    "AGE_MAGIC",
    "CryptoUnavailable",
    "IdentityMissing",
    "IdentityExists",
    "DecryptFailed",
    "identity_path",
    "ensure_identity",
    "load_identity",
    "recipient",
    "encrypt",
    "decrypt",
    "is_age_blob",
]

#: age v1 密文的第一行（二进制格式，未 armor）
AGE_MAGIC = b"age-encryption.org/v1"


class CryptoUnavailable(RuntimeError):
    """没装 ``pyrage``：加密能力不可用（装包环境问题，不是用户输入问题）。"""


class IdentityMissing(RuntimeError):
    """age 身份文件不存在——提示先跑 ``ops-agent init-age-key``。"""


class IdentityExists(RuntimeError):
    """身份文件已存在，拒绝覆盖（覆盖会让已入库的凭证永久解不开）。"""


class DecryptFailed(RuntimeError):
    """解密失败：密钥不匹配（换过密钥 / 不是本机的身份）或密文损坏。"""


def _require_pyrage():
    if pyrage is None:  # pragma: no cover
        raise CryptoUnavailable("缺少 pyrage：请重新安装 ops-agent（pip install ops-agent）")
    return pyrage


def identity_path(path: str | os.PathLike[str] | None = None) -> Path:
    """age 身份文件路径（显式参数 > ``OPS_AGENT_AGE_IDENTITY`` > 数据目录）。"""
    if path is not None:
        return Path(path).expanduser()
    return config.age_identity_path()


def _write_private(path: Path, text: str) -> None:
    """以 0600 原子落盘（先写临时文件再 rename，避免读到半个密钥）。"""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.chmod(path, 0o600)


def ensure_identity(
    path: str | os.PathLike[str] | None = None,
    *,
    overwrite: bool = False,
) -> dict[str, str]:
    """确保 age 身份文件存在，返回 ``{"path", "recipient", "created"}``。

    默认**不覆盖**已有身份：覆盖等于让库里所有凭证永久解不开。确实要换密钥时
    显式 ``overwrite=True``，并且得自己负责重新录入凭证。
    只打印/返回**公钥**（recipient）；私钥只落 0600 文件，不进日志、不进 db。
    """
    rage = _require_pyrage()
    target = identity_path(path)
    if target.exists() and not overwrite:
        return {"path": str(target), "recipient": recipient(target), "created": "false"}

    identity = rage.x25519.Identity.generate()
    _write_private(target, str(identity) + "\n")
    return {"path": str(target), "recipient": str(identity.to_public()), "created": "true"}


def load_identity(path: str | os.PathLike[str] | None = None):
    """读 age 身份（私钥）——只在内存里，不缓存到模块级全局。"""
    rage = _require_pyrage()
    target = identity_path(path)
    try:
        raw = target.read_text(encoding="utf-8").strip()
    except FileNotFoundError as exc:
        raise IdentityMissing(
            f"age 身份文件不存在：{target}（先执行 ops-agent init-age-key 生成，"
            "或用 OPS_AGENT_AGE_IDENTITY 指定已有密钥）"
        ) from exc
    if not raw:
        raise IdentityMissing(f"age 身份文件是空的：{target}")
    try:
        return rage.x25519.Identity.from_str(raw)
    except Exception as exc:  # pyrage 抛的 IdentityError 不在稳定 API 里
        raise IdentityMissing(f"age 身份文件内容不是合法的 AGE-SECRET-KEY：{target}") from exc


def recipient(path: str | os.PathLike[str] | None = None) -> str:
    """当前身份的**公钥**（``age1...``），可安全展示/抄写。"""
    return str(load_identity(path).to_public())


def is_age_blob(blob: bytes) -> bool:
    """粗判：是不是 age 二进制密文（用于「写库前别把明文塞进 encrypted_blob」）。"""
    return isinstance(blob, (bytes, bytearray)) and bytes(blob[: len(AGE_MAGIC)]) == AGE_MAGIC


def encrypt(plaintext: bytes, path: str | os.PathLike[str] | None = None) -> bytes:
    """明文 → age 二进制密文（默认不 armor，直接存 BLOB）。"""
    rage = _require_pyrage()
    if isinstance(plaintext, str):  # 防止误传 str 被当成 bytes 逐字符编码
        raise TypeError("encrypt() 只接受 bytes；str 请先 .encode('utf-8')")
    if not plaintext:
        raise ValueError("明文为空，拒绝加密（空凭证没有意义，多半是上游 bug）")
    return rage.encrypt(plaintext, [load_identity(path).to_public()])


def decrypt(blob: bytes, path: str | os.PathLike[str] | None = None) -> bytes:
    """age 二进制密文 → 明文；密钥不对或密文损坏抛 :class:`DecryptFailed`。"""
    rage = _require_pyrage()
    if not is_age_blob(blob):
        raise DecryptFailed("不是 age 密文（缺少 age-encryption.org/v1 头），拒绝解密")
    try:
        return rage.decrypt(bytes(blob), [load_identity(path)])
    except IdentityMissing:
        raise
    except Exception as exc:
        raise DecryptFailed(
            f"凭证解密失败：age 密钥不匹配或密文损坏（{exc}）。"
            "换了 OPS_AGENT_AGE_IDENTITY 就会这样——凭证必须用当前密钥重新录入"
        ) from exc
