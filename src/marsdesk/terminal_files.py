"""Bounded slice access through an owner-configured maintenance terminal."""

from __future__ import annotations

import base64
import ctypes
import ipaddress
import json
import os
import re
import secrets
import socket
import time
from ctypes import wintypes
from pathlib import Path, PurePosixPath
from typing import Any

from .config import app_data_dir


class TerminalFilesError(RuntimeError):
    pass


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _crypt(data: bytes, *, decrypt: bool = False) -> bytes:
    """Windows DPAPI, scoped to the current user; never fall back to plaintext."""
    if os.name != "nt":
        raise TerminalFilesError("保存维护密码需要 Windows 用户加密支持")
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    buffer = ctypes.create_string_buffer(data)
    source = _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = _Blob()
    function = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    function.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p,
                         ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
    function.restype = wintypes.BOOL
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
        raise TerminalFilesError("Windows 无法处理维护密码，请重新保存读取设置")
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        kernel.LocalFree(output.data)


class TerminalProfileStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or app_data_dir() / "terminal-profiles.json"

    def _read(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
                raise ValueError
            return value
        except (OSError, ValueError):
            raise TerminalFilesError("读取设置损坏，请重新保存维护终端设置") from None

    def load(self, host: str, board_id: str) -> dict[str, Any] | None:
        encrypted = self._read().get(f"{host}/{board_id}")
        if encrypted is None:
            return None
        try:
            profile = json.loads(_crypt(base64.b64decode(encrypted, validate=True), decrypt=True))
            _validate_profile(host, profile["port"], profile["username"], profile["password"])
            return profile
        except (ValueError, KeyError, TypeError):
            raise TerminalFilesError("读取设置无效，请重新保存维护终端设置") from None

    def save(self, host: str, board_id: str, port: int, username: str, password: str) -> None:
        _validate_profile(host, port, username, password)
        profile = {"port": port, "username": username, "password": password}
        sealed = base64.b64encode(_crypt(json.dumps(profile).encode("utf-8"))).decode("ascii")
        values = self._read()
        values[f"{host}/{board_id}"] = sealed
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(values, indent=2), encoding="utf-8")
        temporary.replace(self.path)


def _validate_profile(host: str, port: int, username: str, password: str) -> None:
    try:
        address = ipaddress.IPv4Address(host)
    except ipaddress.AddressValueError:
        raise TerminalFilesError("请输入维护终端的 IPv4 地址") from None
    if not address.is_private or address.is_unspecified or address.is_multicast:
        raise TerminalFilesError("维护终端只用于已配置的局域网打印机")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise TerminalFilesError("终端端口必须在 1–65535 之间")
    if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", username):
        raise TerminalFilesError("维护账号格式无效")
    if not isinstance(password, str) or not password or len(password.encode("utf-8")) > 256:
        raise TerminalFilesError("请输入有效的维护密码")
    if any(ch in password for ch in "\r\n\0"):
        raise TerminalFilesError("维护密码不能包含换行或 NUL")


class _Terminal:
    """Bounded Telnet reader, supporting split negotiation frames."""
    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.raw = b""
        self.cooked = b""

    def write(self, data: bytes) -> None:
        self.sock.sendall(data.replace(b"\xff", b"\xff\xff"))

    def _feed(self, chunk: bytes) -> None:
        self.raw += chunk
        offset = 0
        cooked = bytearray()
        while offset < len(self.raw):
            if self.raw[offset] != 255:
                cooked.append(self.raw[offset])
                offset += 1
                continue
            if offset + 1 >= len(self.raw):
                break
            command = self.raw[offset + 1]
            if command == 255:
                cooked.append(255)
                offset += 2
            elif command in (251, 252, 253, 254):
                if offset + 2 >= len(self.raw):
                    break
                option = self.raw[offset + 2]
                if command in (251, 253):
                    self.sock.sendall(bytes((255, 254 if command == 251 else 252, option)))
                offset += 3
            elif command == 250:
                end = self.raw.find(b"\xff\xf0", offset + 2)
                if end < 0:
                    break
                offset = end + 2
            else:
                offset += 2
        self.raw = self.raw[offset:]
        self.cooked += bytes(cooked)
        if len(self.raw) + len(self.cooked) > 2 * 1024 * 1024:
            raise TerminalFilesError("维护终端响应过大，已停止读取")

    def read_until(self, marker: bytes, timeout: float = 8.0) -> bytes:
        deadline = time.monotonic() + timeout
        while marker not in self.cooked:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TerminalFilesError("维护终端响应超时，请检查账号、密码和连接")
            self.sock.settimeout(remaining)
            chunk = self.sock.recv(16384)
            if not chunk:
                raise TerminalFilesError("维护终端已断开")
            self._feed(chunk)
        end = self.cooked.index(marker) + len(marker)
        result, self.cooked = self.cooked[:end], self.cooked[end:]
        return result


# Only fixed directories and metadata commands. Names returned by the printer
# never become commands or arguments in a subsequent shell invocation.
_LIST_SCRIPT = r'''
test -d /media/mmcblk0p2 || exit 2
printf '\nMD_LIST_V1\n'
md_count=0
for directory in /media/mmcblk0p2 /media/sd[a-z][0-9]* /media/usb* /mnt/usb*; do
    [ -d "$directory" ] && [ ! -L "$directory" ] || continue
    [ -r "$directory" ] && [ -x "$directory" ] || exit 3
    source=usb
    [ "$directory" = /media/mmcblk0p2 ] && source=local
    for slice in "$directory"/*; do
        [ -f "$slice" ] && [ ! -L "$slice" ] || continue
        case "$slice" in *.[gG][oO][oO]) ;; *) continue ;; esac
        metadata=$(LC_ALL=C ls -lind --full-time --color=never "$slice")
        size=$(printf '%s\n' "$metadata" | awk 'NR == 1 {print $6}')
        token=$(printf '%s\n' "$metadata" | awk 'NR == 1 {print $1 ":" $6 ":" $7 ":" $8 ":" $9}')
        encoded=$(printf '%s' "$slice" | base64 | tr -d '\n')
        printf 'MD_FILE|%s|%s|%s|%s\n' "$source" "$size" "$encoded" "$token"
        md_count=$((md_count + 1))
    done
done
printf 'MD_COUNT|%s\n' "$md_count"
'''


def _parse_listing(output: bytes) -> list[dict[str, Any]]:
    entries = []
    seen = set()
    header = False
    expected_count = None
    records = 0
    for line in output.replace(b"\r", b"").splitlines():
        if line == b"MD_LIST_V1":
            if header:
                raise TerminalFilesError("文件列表重复，已停止读取")
            header = True
            continue
        if line.startswith(b"MD_COUNT|"):
            count = line.split(b"|", 1)[1]
            if not count.isdigit() or expected_count is not None:
                raise TerminalFilesError("文件列表计数无效")
            expected_count = int(count)
            continue
        if not line.startswith(b"MD_FILE"):
            continue
        try:
            fields = line.split(b"|")
            tag, source, raw_size, encoded = fields[:4]
            token = fields[4].decode("ascii") if len(fields) == 5 else ""
            if len(fields) not in (4, 5) or (token and not re.fullmatch(r"[0-9:.+\-]{1,120}", token)):
                raise ValueError
            if tag != b"MD_FILE" or not header or expected_count is not None or not raw_size.isdigit():
                raise ValueError
            raw_path = base64.b64decode(encoded, validate=True)
            path = raw_path.decode("utf-8", "strict")
            size = int(raw_size)
            posix = PurePosixPath(path)
            if source not in (b"local", b"usb") or size < 0 or "\0" in path:
                raise ValueError
            parent = str(posix.parent)
            valid_parent = parent == "/media/mmcblk0p2" if source == b"local" else bool(
                re.fullmatch(r"/media/sd[a-z][0-9]+|/(?:media|mnt)/usb[^/]*", parent))
            if not valid_parent or ".." in posix.parts or posix.suffix.lower() != ".goo":
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            raise TerminalFilesError("文件列表格式异常，未将它当成空目录") from None
        records += 1
        if path in seen:
            continue
        seen.add(path)
        entries.append({"Filename": posix.name, "Size": size, "Path": path,
                        "Source": "内置存储" if source == b"local" else "U 盘",
                        "ReadOnly": True, "FileToken": token,
                        "CanManage": bool(token)})
    if not header or expected_count != records:
        raise TerminalFilesError("文件列表不完整，未将它当成空目录")
    return sorted(entries, key=lambda item: (item["Source"], item["Filename"].casefold()))


def list_terminal_files(host: str, profile: dict[str, Any]) -> list[dict[str, Any]]:
    """Authenticate, read slice names/sizes, close; no printer files are written."""
    return _parse_listing(_run_terminal_script(host, profile, _LIST_SCRIPT))


def _run_terminal_script(host: str, profile: dict[str, Any], script: str, *, mutation: bool = False) -> bytes:
    _validate_profile(host, profile["port"], profile["username"], profile["password"])
    dispatched = False
    try:
        with socket.create_connection((host, profile["port"]), timeout=5) as sock:
            terminal = _Terminal(sock)
            terminal.read_until(b"login:")
            terminal.write(profile["username"].encode("ascii") + b"\n")
            terminal.read_until(b"Password:")
            terminal.write(profile["password"].encode("utf-8") + b"\n")
            marker = "MD_AUTH_" + secrets.token_hex(12)
            terminal.write(f"stty -echo; PS1= PS2=; export PS1 PS2; printf '\\n{marker}\\n'\n".encode("ascii"))
            terminal.read_until(b"\n" + marker.encode("ascii"))
            begin, end = "MD_BEGIN_" + secrets.token_hex(12), "MD_END_" + secrets.token_hex(12)
            command = f"printf '\\n{begin}\\n'\n(\n{script}\n)\nmd_result=$?\nprintf '\\n{end}:%d\\n' \"$md_result\"\n"
            dispatched = True
            terminal.write(command.encode("ascii"))
            terminal.read_until(b"\n" + begin.encode("ascii"))
            raw = terminal.read_until(b"\n" + end.encode("ascii") + b":", timeout=20)
            status = terminal.read_until(b"\n").strip()
            if status != b"0":
                errors = {b"10": "文件已不存在或路径不允许操作，请刷新列表",
                          b"11": "文件在读取列表后已变化，请刷新列表后重试",
                          b"12": "同名文件已存在，请使用其他名称",
                          b"13": "文件操作未完成，请刷新列表确认当前状态"}
                raise TerminalFilesError(errors.get(status, "打印机文件访问失败，请检查存储和账号权限"))
            return raw.rsplit(b"\n" + end.encode("ascii") + b":", 1)[0]
    except (OSError, EOFError, TerminalFilesError) as exc:
        if mutation and dispatched and not isinstance(exc, TerminalFilesError):
            raise TerminalFilesError("文件操作结果未确认。请先刷新列表，勿重复操作。") from None
        if isinstance(exc, TerminalFilesError):
            if mutation and dispatched and any(word in str(exc) for word in ("超时", "断开", "过大")):
                raise TerminalFilesError("文件操作结果未确认。请先刷新列表，勿重复操作。") from None
            raise
        raise TerminalFilesError("无法读取维护终端，请检查已开启的终端端口和局域网连接") from None


def _slice_path(path: str) -> PurePosixPath:
    if not isinstance(path, str) or any(ord(char) < 32 or ord(char) == 127 for char in path):
        raise TerminalFilesError("切片路径含无效字符")
    posix = PurePosixPath(path)
    parent = str(posix.parent)
    if (str(posix) != path or ".." in posix.parts or posix.suffix.lower() != ".goo"
            or not (parent == "/media/mmcblk0p2" or re.fullmatch(r"/media/sd[a-z][0-9]+|/(?:media|mnt)/usb[^/]*", parent))):
        raise TerminalFilesError("只能操作打印机存储根目录中的 .goo 切片")
    return posix


def rename_target(path: str, name: str) -> str:
    source = _slice_path(path)
    name = name.strip()
    if not name.lower().endswith(".goo"):
        name += ".goo"
    if (name.startswith(".") or any(char in name for char in '/\\:*?"<>|')
            or len(name.encode("utf-8")) > 240 or name.casefold() == ".goo"):
        raise TerminalFilesError("请输入有效文件名（不含路径或 / \\ : * ? \" < > |）")
    target = str(source.with_name(name))
    _slice_path(target)
    if target.casefold() == path.casefold():
        raise TerminalFilesError("新名称需要与原名称不同")
    return target


def _path_setup(path: str, token: str = "") -> str:
    _slice_path(path)
    encoded = base64.b64encode(path.encode("utf-8")).decode("ascii")
    script = f"slice=$(printf '%s' '{encoded}' | base64 -d)\n"
    script += '[ -f "$slice" ] && [ ! -L "$slice" ] && [ "$(readlink -f "$slice")" = "$slice" ] || exit 10\n'
    if token:
        if not re.fullmatch(r"[0-9:.+\-]{1,120}", token):
            raise TerminalFilesError("文件标识无效，请刷新列表")
        script += "current=$(LC_ALL=C ls -lind --full-time --color=never \"$slice\" | awk 'NR == 1 {print $1 \":\" $6 \":\" $7 \":\" $8 \":\" $9}')\n"
        script += f'[ "$current" = "{token}" ] || exit 11\n'
    return script


def read_preview_header(host: str, profile: dict[str, Any], entry: dict[str, Any]) -> bytes:
    script = _path_setup(entry["Path"], entry.get("FileToken", ""))
    script += "printf '\\nMD_IMAGE_BEGIN\\n'\n"
    script += 'dd if="$slice" bs=65536 count=3 2>/dev/null | base64\n'
    script += "printf '\\nMD_IMAGE_END\\n'\n"
    raw = _run_terminal_script(host, profile, script)
    try:
        encoded = raw.replace(b"\r", b"").split(b"MD_IMAGE_BEGIN\n", 1)[1].split(b"MD_IMAGE_END", 1)[0]
        data = base64.b64decode(b"".join(encoded.split()), validate=True)
        if len(data) > 196608:
            raise ValueError
        return data
    except (ValueError, IndexError):
        raise TerminalFilesError("预览数据不完整，请重新选择文件") from None


def change_terminal_file(host: str, profile: dict[str, Any], entry: dict[str, Any], *, new_name: str | None = None) -> None:
    """Called after explicit UI confirmation and a fresh idle-state check. No retries."""
    token = entry.get("FileToken")
    if not token:
        raise TerminalFilesError("请刷新文件列表后再操作")
    script = _path_setup(entry["Path"], token)
    if new_name is None:
        script += 'rm -- "$slice" || exit 13\n[ ! -e "$slice" ] || exit 13\n'
    else:
        target = rename_target(entry["Path"], new_name)
        encoded = base64.b64encode(target.encode("utf-8")).decode("ascii")
        script += f"target=$(printf '%s' '{encoded}' | base64 -d)\n"
        script += '[ ! -e "$target" ] && [ ! -L "$target" ] || exit 12\n'
        script += 'mv -nT -- "$slice" "$target" || exit 13\n'
        script += '[ ! -e "$slice" ] && [ -f "$target" ] || exit 13\n'
    _run_terminal_script(host, profile, script, mutation=True)
