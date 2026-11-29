"""Windows security helpers (ctypes only, no third-party code); docs/DESIGN.md §2 and §11.

    harden_process(chdir) -> None          never start a program from the current folder by its bare name
    system_program(name) -> str            absolute path of a Windows program (System32 / Windows folder)
    is_protected(path) -> bool             only this user, SYSTEM, Administrators or TrustedInstaller can change it
    protect(data) / unprotect(blob)        DPAPI (CryptProtectData, this Windows user only)
    signer(path, online) -> str | None     publisher of a valid Authenticode signature (WinVerifyTrust)
    signed_by(path, publishers, online)    True when ``signer(path)`` is one of ``publishers``

Every function answers safely on another OS or when a Windows call fails: ``is_protected`` and
``signed_by`` say False, ``unprotect`` raises OSError.
"""
from __future__ import annotations

import ctypes
import logging
import os
import stat
from pathlib import Path

log = logging.getLogger("familyfilter.winsec")

IS_WIN = os.name == "nt"

if IS_WIN:
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _adv = ctypes.WinDLL("advapi32", use_last_error=True)
    _k32.LocalFree.argtypes = [ctypes.c_void_p]
    _k32.LocalFree.restype = ctypes.c_void_p
    _k32.GetCurrentProcess.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    _adv.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                         ctypes.POINTER(wintypes.DWORD)]
    _adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    _adv.GetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
                                           ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
                                           ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
                                           ctypes.POINTER(ctypes.c_void_p)]
    _adv.GetNamedSecurityInfoW.restype = wintypes.DWORD
    _adv.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]


# ----------------------------------------------------------------------------- process start-up

def harden_process(chdir: bool = True) -> None:
    """Never start a program from the current folder by its bare name (``shutil.which``, cmd.exe
    and CreateProcess honour ``NoDefaultCurrentDirectoryInExePath``, also in child processes) and,
    with ``chdir``, work from the user's own settings folder: a double-clicked FamilyFilm.exe starts
    in Downloads, where other downloaded files (a ``powershell.exe``, a DLL) may lie."""
    os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"
    if chdir:
        from . import config
        try:
            os.chdir(config.config_dir())
        except OSError as exc:
            log.warning("cannot change to the settings folder: %r", exc)


def _windows_folder(system: bool) -> Path:
    if IS_WIN:
        buf = ctypes.create_unicode_buffer(300)
        fn = _k32.GetSystemDirectoryW if system else _k32.GetSystemWindowsDirectoryW
        n = fn(buf, 300)
        if 0 < n < 300:
            return Path(buf.value)
    root = Path(os.environ.get("SystemRoot") or r"C:\Windows")
    return root / "System32" if system else root


def system_program(name: str) -> str:
    """Absolute path of a Windows program: ``explorer.exe`` in the Windows folder, ``powershell.exe``
    in System32\\WindowsPowerShell\\v1.0, anything else in System32 (the bare name off Windows)."""
    if not IS_WIN:
        return name
    low = name.lower()
    if low == "explorer.exe":
        return str(_windows_folder(False) / name)
    if low == "powershell.exe":
        return str(_windows_folder(True) / "WindowsPowerShell" / "v1.0" / name)
    return str(_windows_folder(True) / name)


# ----------------------------------------------------------------------------- file permissions

_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x1
_DACL_SECURITY_INFORMATION = 0x4
_INHERIT_ONLY_ACE = 0x08
_ALLOW_TYPES = {0x0: False, 0x9: False, 0x5: True, 0xB: True}     # allowed ACE type -> object ACE layout
# rights that let a trustee change a program, put another one next to it or take the file over:
# FILE_WRITE_DATA / ADD_FILE, FILE_APPEND_DATA / ADD_SUBDIRECTORY, FILE_DELETE_CHILD, DELETE,
# WRITE_DAC, WRITE_OWNER, GENERIC_ALL, GENERIC_WRITE
_WRITE_RIGHTS = 0x0002 | 0x0004 | 0x0040 | 0x00010000 | 0x00040000 | 0x00080000 | 0x10000000 | 0x40000000
_TRUSTED_SIDS = frozenset({
    "S-1-5-18",                                                      # SYSTEM
    "S-1-5-32-544",                                                  # Administrators
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",   # TrustedInstaller
    "S-1-3-0", "S-1-3-4",          # CREATOR OWNER (only a template) / OWNER RIGHTS (= the owner, checked)
})
_user_sid: str | None = None


def _sid_string(psid) -> str:
    out = ctypes.c_void_p()
    if not _adv.ConvertSidToStringSidW(psid, ctypes.byref(out)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.wstring_at(out.value)
    finally:
        _k32.LocalFree(out.value)


def current_user_sid() -> str:
    """SID of the Windows account running this process ("S-1-5-21-..."); "" off Windows."""
    global _user_sid
    if not IS_WIN:
        return ""
    if _user_sid is None:
        token = wintypes.HANDLE()
        if not _adv.OpenProcessToken(_k32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            need = wintypes.DWORD()
            _adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(need))                    # TokenUser
            buf = ctypes.create_string_buffer(max(need.value, 64))
            if not _adv.GetTokenInformation(token, 1, buf, len(buf), ctypes.byref(need)):
                raise ctypes.WinError(ctypes.get_last_error())
            _user_sid = _sid_string(ctypes.c_void_p.from_buffer(buf).value)   # TOKEN_USER.User.Sid
        finally:
            _k32.CloseHandle(token)
    return _user_sid


def _owner_and_aces(path: str) -> tuple[str, list[tuple[int, int, int, str]] | None]:
    """(owner SID, [(ace type, ace flags, access mask, SID)]) of a file or folder; the list is None
    for a NULL DACL (everyone may do everything, e.g. a FAT32 / exFAT drive)."""
    owner, dacl, sd = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    rc = _adv.GetNamedSecurityInfoW(path, _SE_FILE_OBJECT, _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
                                    ctypes.byref(owner), None, ctypes.byref(dacl), None, ctypes.byref(sd))
    if rc != 0:
        raise ctypes.WinError(rc)
    try:
        owner_sid = _sid_string(owner) if owner.value else ""
        if not dacl.value:
            return owner_sid, None
        count = ctypes.c_uint16.from_address(dacl.value + 4).value          # ACL.AceCount
        aces = []
        for i in range(count):
            ace = ctypes.c_void_p()
            if not _adv.GetAce(dacl, i, ctypes.byref(ace)):
                raise ctypes.WinError(ctypes.get_last_error())
            base = ace.value
            typ = ctypes.c_uint8.from_address(base).value
            flags = ctypes.c_uint8.from_address(base + 1).value
            if typ not in _ALLOW_TYPES:
                continue                                                     # deny / audit: not credited
            mask = ctypes.c_uint32.from_address(base + 4).value
            sid_at = base + 8
            if _ALLOW_TYPES[typ]:                                            # object ACE: Flags + GUIDs
                oflags = ctypes.c_uint32.from_address(base + 8).value
                sid_at = base + 12 + (16 if oflags & 1 else 0) + (16 if oflags & 2 else 0)
            aces.append((typ, flags, mask, _sid_string(ctypes.c_void_p(sid_at))))
        return owner_sid, aces
    finally:
        _k32.LocalFree(sd.value)


def is_protected(path) -> bool:
    """True when ``path`` (a file or folder) is owned by this user, SYSTEM, Administrators or
    TrustedInstaller and no other account or group (Users, Authenticated Users, Everyone, another
    user) may write, delete or re-permission it. False when that cannot be read. Off Windows: owned
    by this user or root and not group/world writable."""
    p = str(path)
    if not IS_WIN:
        try:
            st = os.stat(p)
        except OSError:
            return False
        return st.st_uid in (os.getuid(), 0) and not st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    try:
        me = current_user_sid()
        owner, aces = _owner_and_aces(p)
    except OSError as exc:
        log.info("permissions of %s unreadable: %r", p, exc)
        return False
    trusted = _TRUSTED_SIDS | {me}
    if owner not in trusted or aces is None:
        return False
    for _typ, flags, mask, sid in aces:
        if flags & _INHERIT_ONLY_ACE or not mask & _WRITE_RIGHTS:
            continue
        # S-1-15-2-* / S-1-15-3-*: app packages and capabilities. An AppContainer process must pass
        # the check with its account's own SIDs as well, so these never let another account in.
        if sid not in trusted and not sid.startswith("S-1-15-"):
            return False
    return True


# ----------------------------------------------------------------------------- DPAPI

_ENTROPY = b"FamilyFilm settings v1"

if IS_WIN:
    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    for _fn in (_crypt32.CryptProtectData, _crypt32.CryptUnprotectData):
        _fn.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob), ctypes.c_void_p,
                        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]


def _blob(data: bytes):
    buf = ctypes.create_string_buffer(bytes(data), max(1, len(data)))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _dpapi(fn, data: bytes) -> bytes:
    if not IS_WIN:
        raise OSError("DPAPI is only available on Windows")
    (src, _keep1), (ent, _keep2) = _blob(data), _blob(_ENTROPY)
    out = _Blob()
    if not fn(ctypes.byref(src), None, ctypes.byref(ent), None, None, 0x1, ctypes.byref(out)):  # UI_FORBIDDEN
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        _k32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def protect(data: bytes) -> bytes:
    """Encrypt for this Windows user only (CryptProtectData, user scope). Raises OSError."""
    return _dpapi(_crypt32.CryptProtectData if IS_WIN else None, data)


def unprotect(blob: bytes) -> bytes:
    """Decrypt :func:`protect` output (only the same Windows user can). Raises OSError."""
    return _dpapi(_crypt32.CryptUnprotectData if IS_WIN else None, blob)


# ----------------------------------------------------------------------------- Authenticode

if IS_WIN:
    class _Guid(ctypes.Structure):
        _fields_ = [("d1", wintypes.DWORD), ("d2", wintypes.WORD), ("d3", wintypes.WORD), ("d4", ctypes.c_ubyte * 8)]

    class _FileInfo(ctypes.Structure):
        _fields_ = [("cbStruct", wintypes.DWORD), ("pcwszFilePath", wintypes.LPCWSTR), ("hFile", wintypes.HANDLE),
                    ("pgKnownSubject", ctypes.c_void_p)]

    class _TrustData(ctypes.Structure):
        _fields_ = [("cbStruct", wintypes.DWORD), ("pPolicyCallbackData", ctypes.c_void_p),
                    ("pSIPClientData", ctypes.c_void_p), ("dwUIChoice", wintypes.DWORD),
                    ("fdwRevocationChecks", wintypes.DWORD), ("dwUnionChoice", wintypes.DWORD),
                    ("pFile", ctypes.POINTER(_FileInfo)), ("dwStateAction", wintypes.DWORD),
                    ("hWVTStateData", wintypes.HANDLE), ("pwszURLReference", wintypes.LPCWSTR),
                    ("dwProvFlags", wintypes.DWORD), ("dwUIContext", wintypes.DWORD),
                    ("pSignatureSettings", ctypes.c_void_p)]

    class _ProvCert(ctypes.Structure):                 # CRYPT_PROVIDER_CERT (first two fields)
        _fields_ = [("cbStruct", wintypes.DWORD), ("pCert", ctypes.c_void_p)]

    _wt = ctypes.WinDLL("wintrust", use_last_error=True)
    _wt.WinVerifyTrust.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Guid), ctypes.c_void_p]
    _wt.WinVerifyTrust.restype = ctypes.c_long
    _wt.WTHelperProvDataFromStateData.argtypes = [wintypes.HANDLE]
    _wt.WTHelperProvDataFromStateData.restype = ctypes.c_void_p
    _wt.WTHelperGetProvSignerFromChain.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _wt.WTHelperGetProvSignerFromChain.restype = ctypes.c_void_p
    _wt.WTHelperGetProvCertFromChain.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    _wt.WTHelperGetProvCertFromChain.restype = ctypes.POINTER(_ProvCert)
    _crypt32.CertGetNameStringW.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                            wintypes.LPWSTR, wintypes.DWORD]
    _GENERIC_VERIFY_V2 = _Guid(0x00AAC56B, 0xCD44, 0x11D0, (ctypes.c_ubyte * 8)(0x8C, 0xC2, 0x00, 0xC0, 0x4F,
                                                                                0xC2, 0x95, 0xEE))


def signer(path, online: bool = True) -> str | None:
    """Publisher (the signing certificate's simple name, e.g. "Microsoft Corporation") of the valid
    Authenticode signature embedded in ``path``; None when the file is unsigned, the signature or its
    chain is invalid, or (``online``) a certificate of the chain is revoked or its revocation cannot
    be checked. ``online=False`` uses only cached revocation data (no network)."""
    if not IS_WIN:
        return None
    info = _FileInfo(ctypes.sizeof(_FileInfo), str(path), None, None)
    data = _TrustData()
    data.cbStruct = ctypes.sizeof(_TrustData)
    data.dwUIChoice = 2                                    # WTD_UI_NONE
    data.fdwRevocationChecks = 1 if online else 0          # WTD_REVOKE_WHOLECHAIN / WTD_REVOKE_NONE
    data.dwUnionChoice = 1                                 # WTD_CHOICE_FILE
    data.pFile = ctypes.pointer(info)
    data.dwStateAction = 1                                 # WTD_STATEACTION_VERIFY
    # WTD_REVOCATION_CHECK_CHAIN_EXCLUDE_ROOT (online) or WTD_CACHE_ONLY_URL_RETRIEVAL (offline)
    data.dwProvFlags = 0x80 if online else 0x1000
    no_ui = wintypes.HANDLE(-1)                            # INVALID_HANDLE_VALUE: never a window
    try:
        rc = _wt.WinVerifyTrust(no_ui, ctypes.byref(_GENERIC_VERIFY_V2), ctypes.byref(data))
        if rc != 0:
            log.info("Authenticode of %s: 0x%08X", path, rc & 0xFFFFFFFF)
            return None
        prov = _wt.WTHelperProvDataFromStateData(data.hWVTStateData)
        sgnr = _wt.WTHelperGetProvSignerFromChain(prov, 0, False, 0) if prov else None
        cert = _wt.WTHelperGetProvCertFromChain(sgnr, 0) if sgnr else None
        if not cert or not cert.contents.pCert:
            return None
        buf = ctypes.create_unicode_buffer(512)
        _crypt32.CertGetNameStringW(cert.contents.pCert, 4, 0, None, buf, 512)   # CERT_NAME_SIMPLE_DISPLAY_TYPE
        return buf.value or None
    except OSError as exc:
        log.warning("WinVerifyTrust failed for %s: %r", path, exc)
        return None
    finally:
        data.dwStateAction = 2                             # WTD_STATEACTION_CLOSE
        try:
            _wt.WinVerifyTrust(no_ui, ctypes.byref(_GENERIC_VERIFY_V2), ctypes.byref(data))
        except OSError:
            pass


def signed_by(path, publishers, online: bool = True) -> bool:
    """True when ``path`` carries a valid Authenticode signature of one of ``publishers``."""
    name = signer(path, online=online)
    return bool(name) and name in set(publishers)


__all__ = ["harden_process", "system_program", "is_protected", "current_user_sid", "protect", "unprotect",
           "signer", "signed_by"]
