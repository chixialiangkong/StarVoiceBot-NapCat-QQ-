#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Create the desktop shortcut for Star Voice Bot WITHOUT COM.

Some machines block WScript.Shell COM instantiation and PowerShell script
execution, so this writes a valid MS-SHLLINK (.lnk) binary directly:

  ShellLinkHeader -> LinkInfo -> StringData -> TerminalBlock

The link target is resolved from LinkInfo.LocalBasePath (valid when no
LinkTargetIDList is present, per MS-SHLLINK 2.1), and the icon uses
star_geometric.ico (star pattern).

Run:  python make_shortcut.py
"""
from __future__ import annotations

import ctypes
import os
import struct
from ctypes import wintypes
from pathlib import Path

BASE = Path(r"D:\NapCatQQ")
EXE = BASE / "dist" / "StarVoiceBot" / "StarVoiceBot.exe"
ICON = BASE / "star_geometric.ico"  # star-pattern version for the shortcut
DESKTOP = Path(r"C:\Users\34570\Desktop")
LNK = DESKTOP / "Star Voice Bot.lnk"

CLSID = bytes.fromhex("0114020000000000C000000000000046")

# LinkFlags
HAS_LINK_TARGET_ID_LIST = 0x00000001
HAS_LINK_INFO = 0x00000002
HAS_NAME = 0x00000004
HAS_RELATIVE_PATH = 0x00000008
HAS_WORKING_DIR = 0x00000010
HAS_ARGUMENTS = 0x00000020
HAS_ICON_LOCATION = 0x00000040
IS_UNICODE = 0x00000080
FLAGS = (HAS_LINK_TARGET_ID_LIST | HAS_LINK_INFO | HAS_NAME | HAS_RELATIVE_PATH
         | HAS_WORKING_DIR | HAS_ARGUMENTS | HAS_ICON_LOCATION | IS_UNICODE)


def string_data(text: str) -> bytes:
    """Unicode StringData: character count (no NUL) + UTF-16LE bytes."""
    return struct.pack("<H", len(text)) + text.encode("utf-16-le")


def build_link_info(target: str) -> bytes:
    """LinkInfo with VolumeID + LocalBasePath + empty CommonPathSuffix."""
    volume = struct.pack("<IIII", 17, 3, 0, 0x10) + b"\x00"  # fixed drive, empty label
    local = target.encode("ascii") + b"\x00"
    suffix = b"\x00"
    header_size = 28
    vol_off = header_size
    local_off = vol_off + len(volume)
    suffix_off = local_off + len(local)
    total = suffix_off + len(suffix)
    header = struct.pack(
        "<IIIIIII",
        total, header_size, 0x00000001,  # VolumeIDAndLocalBasePath
        vol_off, local_off, 0, suffix_off,
    )
    return header + volume + local + suffix


def _short_path(path: str) -> str:
    """8.3 short path via kernel32 (no COM): what shell items store."""
    k32 = ctypes.windll.kernel32
    k32.GetShortPathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    k32.GetShortPathNameW.restype = wintypes.DWORD
    n = k32.GetShortPathNameW(path, None, 0)
    buf = ctypes.create_unicode_buffer(max(n, 260))
    k32.GetShortPathNameW(path, buf, len(buf))
    return buf.value or path


def _shell_item(kind: int, name: str) -> bytes:
    """Minimal file-system SHITEMID: type, size/date/attrs, 8.3 name."""
    data = (bytes([kind, 0x00]) + struct.pack("<I", 0) + struct.pack("<I", 0)
            + struct.pack("<H", 0x10 if kind == 0x31 else 0x20)
            + name.encode("ascii") + b"\x00")
    if len(data) % 2:
        data += b"\x00"
    return struct.pack("<H", len(data) + 2) + data


def build_id_list(target: str) -> bytes:
    """LinkTargetIDList: MyComputer CLSID + drive + folder items + file item."""
    short = _short_path(target)
    drive, rest = os.path.splitdrive(short)
    parts = [p for p in rest.split("\\") if p]
    root = struct.pack("<H", 20) + bytes.fromhex(
        "1f50e04fd020ea3a6910a2d808002b30309d")  # CLSID_MyComputer
    drv = bytes([0x2F]) + (drive + "\\").encode("ascii") + b"\x00"
    drv += b"\x00" * (23 - len(drv))
    items = [root, struct.pack("<H", 2 + len(drv)) + drv]
    items += [_shell_item(0x31, p) for p in parts[:-1]]   # folders
    items.append(_shell_item(0x32, parts[-1]))             # file
    return b"".join(items) + b"\x00\x00"


def build_lnk() -> bytes:
    header = struct.pack(
        "<I16sIIQQQIIIhhII",
        0x0000004C, CLSID, FLAGS, 0,
        0, 0, 0,           # creation / access / write time
        0,                  # file size
        0,                  # icon index (star_portrait.ico, frame 0)
        1,                  # SW_SHOWNORMAL
        0, 0, 0, 0,
    )
    # second resolution path for the target, relative to the Desktop folder
    relative = r"..\NapCatQQ\dist\StarVoiceBot\StarVoiceBot.exe"
    strings = b"".join([
        string_data("Star Voice Bot"),
        string_data(relative),
        string_data(str(EXE.parent)),
        string_data(""),
        string_data(str(ICON)),
    ])
    idl = build_id_list(str(EXE))
    return (header + struct.pack("<H", len(idl)) + idl
            + build_link_info(str(EXE)) + strings + struct.pack("<I", 0))


class SHFILEINFOW(ctypes.Structure):
    _fields_ = [
        ("hIcon", wintypes.HICON),
        ("iIcon", ctypes.c_int),
        ("dwAttributes", wintypes.DWORD),
        ("szDisplayName", ctypes.c_wchar * 260),
        ("szTypeName", ctypes.c_wchar * 80),
    ]


def verify_with_shell(path: Path) -> tuple[str, int, int]:
    """Ask shell32 (not COM) to resolve the link's icon location."""
    shell32 = ctypes.windll.shell32
    shell32.SHGetFileInfoW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(SHFILEINFOW),
        ctypes.c_uint, ctypes.c_uint,
    ]
    shell32.SHGetFileInfoW.restype = ctypes.c_size_t
    info = SHFILEINFOW()
    SHGFI_ICONLOCATION = 0x000001000
    SHGFI_LARGEICON = 0x000000000
    SHGFI_ICON = 0x000000100
    res = shell32.SHGetFileInfoW(
        str(path), 0, ctypes.byref(info), ctypes.sizeof(info),
        SHGFI_ICONLOCATION | SHGFI_ICON | SHGFI_LARGEICON,
    )
    if info.hIcon:
        ctypes.windll.user32.DestroyIcon(info.hIcon)
    return info.szDisplayName, info.iIcon, res


def main() -> None:
    data = build_lnk()
    LNK.write_bytes(data)
    print("created: %s (%d bytes)" % (LNK, len(data)))

    # structural read-back
    flags = struct.unpack_from("<I", data, 20)[0]
    print("LinkFlags: 0x%X (unicode=%s)" % (flags, bool(flags & IS_UNICODE)))
    off = 76
    idl_size = struct.unpack_from("<H", data, off)[0]
    print("IDList: %d bytes (short path: %s)" % (idl_size, _short_path(str(EXE))))
    off += 2 + idl_size
    li_size = struct.unpack_from("<I", data, off)[0]
    print("LinkInfo: %d bytes, target=%r" % (
        li_size, data[off + struct.unpack_from("<I", data, off + 16)[0]:].split(b"\x00")[0].decode()))
    off += li_size
    for label in ("NAME", "RELATIVE", "WORKDIR", "ARGS", "ICON"):
        n = struct.unpack_from("<H", data, off)[0]
        off += 2
        s = data[off:off + n * 2].decode("utf-16-le")
        off += n * 2
        print("  %-8s %r" % (label, s))

    display, index, res = verify_with_shell(LNK)
    print("shell32 icon location: %r index=%d res=%s" % (display, index, bool(res)))
    ok = ICON.name.lower() in display.lower() if display else False
    print("VERIFY:", "PASS - Windows resolves the shortcut to the new icon" if ok
          else "WARN - shell did not report the expected icon path")


if __name__ == "__main__":
    main()
