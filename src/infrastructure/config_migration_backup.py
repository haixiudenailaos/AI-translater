"""Protected migration recovery points, built from disk rather than runtime keys.

Windows backups use current-user DPAPI without UI. POSIX backups use mode 0600
inside a mode 0700 directory. Credential fields are omitted on both platforms;
credentials continue to belong to SecretStore, never to a JSON recovery point.
"""

from __future__ import annotations

import ctypes
import json
import os
import tempfile
from pathlib import Path
from typing import Any

_SECRET_FIELDS = frozenset(
    {
        "api_key",
        "api_keys",
        "provider_keys",
        "apikey",
        "api-key",
        "authorization",
        "password",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "ark_api_key",
    }
)
_DPAPI_PREFIX = b"AI-TRANSLATOR-CONFIG-DPAPI-v1\n"


def _without_credentials(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _without_credentials(item)
            for key, item in value.items()
            if str(key).lower() not in _SECRET_FIELDS
        }
    if isinstance(value, list):
        return [_without_credentials(item) for item in value]
    return value


def _dpapi(data: bytes, *, decrypt: bool = False) -> bytes:
    """Protect/unprotect with the logged-in Windows user; fail closed."""
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)  # type: ignore[attr-defined]  # 仅 Windows
    function = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    function.argtypes = [
        ctypes.POINTER(Blob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(Blob),
    ]
    function.restype = wintypes.BOOL
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
        raise OSError("无法建立或读取当前用户受保护的配置备份")
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        free = ctypes.WinDLL(  # type: ignore[attr-defined]  # 仅 Windows
            "kernel32", use_last_error=True
        ).LocalFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = ctypes.c_void_p
        free(output.data)


def create_config_migration_backup(path: Path) -> Path:
    """Durably back up pre-migration metadata, or fail before replacing it."""
    try:
        old_config = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise OSError("原配置无法解析，未执行迁移覆盖") from exc
    payload = json.dumps(_without_credentials(old_config), ensure_ascii=False, indent=2).encode(
        "utf-8"
    )
    if os.name == "nt":
        payload = _DPAPI_PREFIX + _dpapi(payload)
    directory = path.parent / ".translation_runtime_backups"
    directory.mkdir(mode=0o700, exist_ok=True)
    if os.name != "nt":
        directory.chmod(0o700)
    descriptor, name = tempfile.mkstemp(
        prefix=f"{path.name}.before-v1-", suffix=".backup", dir=directory
    )
    backup = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        # Readback also verifies DPAPI availability before the caller commits.
        if read_config_migration_backup(backup) != _without_credentials(old_config):
            raise OSError("配置迁移备份回读校验失败")
    except BaseException:
        backup.unlink(missing_ok=True)
        raise
    return backup


def read_config_migration_backup(path: Path) -> Any:
    """Read a recovery point (DPAPI requires the Windows user who created it)."""
    payload = path.read_bytes()
    if payload.startswith(_DPAPI_PREFIX):
        if os.name != "nt":
            raise OSError("此配置备份需要在原 Windows 用户下读取")
        payload = _dpapi(payload[len(_DPAPI_PREFIX) :], decrypt=True)
    return json.loads(payload.decode("utf-8"))
