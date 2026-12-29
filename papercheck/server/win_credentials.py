"""Windows 当前用户的 DPAPI。只在显式存取有密钥的模型时加载系统库。"""

from __future__ import annotations

import ctypes as ct

_CRYPTPROTECT_UI_FORBIDDEN = 1
MAX_BLOB = 64 * 1024


class _Blob(ct.Structure):
    _fields_ = [("cbData", ct.c_uint32), ("pbData", ct.c_void_p)]


def transform(value: bytes, account: bytes, *, decrypt: bool = False) -> bytes:
    """以当前账户和模型标识绑定密文。省略机器范围标志，关闭交互式提示。"""
    if not 0 < len(value) <= MAX_BLOB:
        raise ValueError("Invalid credential size")
    crypt = ct.WinDLL("crypt32.dll", use_last_error=True, winmode=0x800)
    kernel = ct.WinDLL("kernel32.dll", use_last_error=True, winmode=0x800)
    operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    blob_ptr = ct.POINTER(_Blob)
    # Both APIs accept NULL in the optional description parameter.
    operation.argtypes = [blob_ptr, ct.c_void_p, blob_ptr, ct.c_void_p, ct.c_void_p,
                          ct.c_uint32, blob_ptr]
    operation.restype = ct.c_int
    kernel.LocalFree.argtypes = [ct.c_void_p]
    kernel.LocalFree.restype = ct.c_void_p
    # Use a separate entropy value per account so two blobs cannot be swapped.
    context = ct.create_string_buffer(account, len(account))
    entropy = _Blob(len(account), ct.addressof(context))
    data = ct.create_string_buffer(value, len(value))
    source = _Blob(len(value), ct.addressof(data))
    target = _Blob()
    try:
        if not operation(ct.byref(source), None, ct.byref(entropy), None, None,
                         _CRYPTPROTECT_UI_FORBIDDEN, ct.byref(target)):
            raise ct.WinError(ct.get_last_error())
        if not target.pbData or not 0 < target.cbData <= MAX_BLOB:
            raise ValueError("Invalid DPAPI output")
        return ct.string_at(target.pbData, target.cbData)
    finally:
        ct.memset(data, 0, len(data))
        if target.pbData:
            ct.memset(target.pbData, 0, target.cbData)
            kernel.LocalFree(target.pbData)
