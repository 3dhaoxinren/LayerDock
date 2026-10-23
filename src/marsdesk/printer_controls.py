"""Bounded SDCP V3 device settings and read-only print history.

Contracts come from the installed ChituManager command enum/call sites and
research/sdcp-official-v3.md. The service owns confirmations, idle checks and
connection-generation locking. These helpers never retry a command or print.
"""
from __future__ import annotations

import math
import re
import unicodedata
from typing import Any

from .sdcp import PrinterInfo, SDCPError, SDCPUnsupportedError, protocol_family


_TASK_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_TASK_LABELS = {0: "其他", 1: "已完成", 2: "异常", 3: "已停止"}
_VIDEO_LABELS = {0: "未拍摄", 1: "已生成", 2: "已删除", 3: "生成中", 4: "生成失败"}


def capabilities(info: PrinterInfo | None) -> dict[str, bool]:
    """Expose only V3 contracts; hardware presence gates both camera controls."""
    modern = bool(info and protocol_family(info) == "sdcp-v3")
    attrs = info.attributes if info else {}
    declared = attrs.get("Capabilities", [])
    video = bool(modern and isinstance(declared, list) and "VIDEO_STREAM" in declared
                 and type(attrs.get("CameraStatus")) is int and attrs["CameraStatus"] == 1)
    return {"rename": modern, "history": modern, "timelapse": video, "camera": video}


def _require(client: Any, feature: str) -> PrinterInfo:
    info = getattr(client, "info", None)
    if not capabilities(info).get(feature):
        raise SDCPUnsupportedError("这台打印机未提供此功能的协议或硬件能力")
    if not getattr(client, "connected", False):
        raise SDCPError("打印机尚未连接")
    return info


def _send(client: Any, command: int, data: dict[str, Any]) -> dict[str, Any]:
    """Transport matches RequestID; also refuse absent/ambiguous acknowledgments."""
    response = client.send_command(command, data, timeout=6.0)
    envelope = response.get("Data") if isinstance(response, dict) else None
    body = envelope.get("Data") if isinstance(envelope, dict) else None
    if (not isinstance(body, dict) or type(envelope.get("Cmd")) is not int
            or envelope["Cmd"] != command or envelope.get("MainboardID") != client.info.mainboard_id
            or type(body.get("Ack")) not in (int, str) or str(body["Ack"]) != "0"):
        raise SDCPError("打印机未明确确认命令成功；请刷新状态，程序不会自动重试")
    return body


def rename_device(client: Any, name: str) -> str:
    """Rename the device (not a slice file); ChituManager limits input to 32 UTF-16 units."""
    _require(client, "rename")
    if not isinstance(name, str):
        raise SDCPError("设备名称必须是文本")
    if any(unicodedata.category(c).startswith("C") for c in name):
        raise SDCPError("设备名称不能包含控制字符")
    name = name.strip()
    if not name or len(name.encode("utf-16-le")) // 2 > 32:
        raise SDCPError("设备名称须为 1–32 个字符，不能包含控制字符")
    _send(client, 192, {"Name": name})
    return name


def set_timelapse(client: Any, enabled: bool) -> bool:
    _require(client, "timelapse")
    if type(enabled) is not bool:
        raise SDCPError("延时摄影开关必须为布尔值")
    _send(client, 387, {"Enable": int(enabled)})
    return enabled


def _number(value: Any, *, maximum: float = 1e15) -> int | float | None:
    if type(value) not in (int, float) or not 0 <= value <= maximum or not math.isfinite(value):
        return None
    return value


def _plain(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value[:limit] if not unicodedata.category(c).startswith("C"))


def _history_row(item: dict[str, Any]) -> dict[str, Any]:
    sliced = item.get("SliceInformation")
    sliced = sliced if isinstance(sliced, dict) else {}
    status = item.get("TaskStatus")
    video = item.get("TimeLapseVideoStatus")
    status = status if type(status) is int else None
    video = video if type(video) is int else None
    return {
        "id": item["TaskId"],
        "name": _plain(item.get("TaskName"), 2048).replace("\\", "/").rsplit("/", 1)[-1][:512],
        "begin_time": _number(item.get("BeginTime"), maximum=4102444800),
        "end_time": _number(item.get("EndTime"), maximum=4102444800),
        "status": status, "status_label": _TASK_LABELS.get(status, "未知"),
        "layers": _number(item.get("AlreadyPrintLayer"), maximum=10000000),
        "total_layers": _number(sliced.get("total_layer_numbers"), maximum=10000000),
        "volume_ml": _number(sliced.get("volume"), maximum=10000000),
        "error_code": _number(item.get("ErrorStatusReason"), maximum=65535),
        "timelapse_status": video, "timelapse_label": _VIDEO_LABELS.get(video, "未知"),
    }


def history(client: Any, limit: int = 30) -> list[dict[str, Any]]:
    """Read the newest bounded tasks in batches without media downloads or cache writes."""
    _require(client, "history")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise SDCPError("历史记录数量须在 1–100 之间")
    listing = _send(client, 320, {}).get("HistoryData")
    if not isinstance(listing, list) or len(listing) > 10000:
        raise SDCPError("打印机返回的历史记录列表无效或过大")
    ids = []
    for value in listing:
        if not isinstance(value, str) or not _TASK_ID.fullmatch(value):
            raise SDCPError("打印机返回的历史任务编号无效")
        if value not in ids:
            ids.append(value)
        if len(ids) >= limit:
            break
    rows = {}
    for offset in range(0, len(ids), 10):
        batch = ids[offset:offset + 10]
        details = _send(client, 321, {"Id": batch}).get("HistoryDetailList")
        if not isinstance(details, list) or len(details) > len(batch):
            raise SDCPError("打印机返回的历史任务详情无效")
        for item in details:
            if (not isinstance(item, dict) or not isinstance(item.get("TaskId"), str)
                    or item["TaskId"] not in batch or item["TaskId"] in rows):
                raise SDCPError("打印机返回了不匹配的历史任务详情")
            rows[item["TaskId"]] = _history_row(item)
    return [rows[task] for task in ids if task in rows]


def telemetry(info: PrinterInfo | None, status: dict[str, Any]) -> dict[str, Any]:
    """Return declared sensor values only, never inferred heater or movement controls."""
    attrs = info.attributes if info else {}
    result = {}
    mapping = {
        "uv_temperature": status.get("TempOfUVLED"),
        "tank_temperature": status.get("TempOfTank"),
        "tank_target": status.get("TempTargetTank"),
        "heat_status": status.get("HeatStatus"),
        "release_film": status.get("ReleaseFilm"),
        "release_film_max": attrs.get("ReleaseFilmMax"),
        "remaining_memory": attrs.get("RemainingMemory"),
    }
    for key, value in mapping.items():
        safe = _number(value)
        if safe is not None:
            result[key] = safe
    declared = attrs.get("DevicesStatus")
    if isinstance(declared, dict):
        result["devices"] = {key: declared[key] for key in (
            "TempSensorStatusOfUVLED", "TankStatus", "LCDStatus", "SgStatus",
            "ZMotorStatus", "RotateMotorStatus", "RelaseFilmState")
            if type(declared.get(key)) is int and declared[key] in (0, 1, 2)}
    return result
