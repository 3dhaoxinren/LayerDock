"""Small, versioned settings store for the desktop application."""

from __future__ import annotations

import json
import ipaddress
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

EPAX_MODELS = ('EPAX X10 8K/8kW', 'EPAX DX10 PRO 8K/8KW')


def is_fdm_device(values):
    """Filter explicit FDM metadata and the known ELEGOO FDM family only."""
    for field in ('technology', 'Technology', 'PrinterType', 'MachineType', 'PrintTechnology'):
        value = str(values.get(field) or '').strip().casefold()
        if value in ('fdm', 'fff', 'fused deposition modeling', 'fused filament fabrication'):
            return True
    model = str(values.get('model') or values.get('MachineName') or '')
    name = re.sub(r'[^a-z0-9]', '', model.casefold()).removeprefix('elegoo')
    return name.startswith('centauricarbon') or bool(re.fullmatch(r'neptune[234].*', name))


def clean_printers(values):
    """Persist only bounded device metadata; never discovery credentials."""
    result, seen = [], set()
    for value in values[:128] if isinstance(values, list) else []:
        if not isinstance(value, dict) or is_fdm_device(value):
            continue
        try:
            address = ipaddress.IPv4Address(value.get('ip', ''))
        except (ValueError, TypeError):
            continue
        if not address.is_private or address.is_unspecified or address.is_multicast or str(address) in seen:
            continue
        seen.add(str(address))
        row = {key: str(value.get(key) or '')[:128] for key in
               ('model', 'board_id', 'protocol', 'firmware', 'model_hint')}
        row['ip'] = str(address)
        row['supported'] = value.get('supported') is not False
        row['model_hint'] = row['model_hint'] if row['model_hint'] in EPAX_MODELS else ''
        types = value.get('file_types')
        row['file_types'] = [x for x in types[:32] if isinstance(x, str) and len(x) < 16
                             and x.startswith('.') and x[1:].isalnum()] if isinstance(types, list) else []
        result.append(row)
    return result


def clean_monitor_rules(values):
    result, seen = [], set()
    for value in values[:16] if isinstance(values, list) else []:
        if not isinstance(value, dict):
            continue
        ident, folder = value.get('id'), value.get('folder')
        if not isinstance(ident, str) or not ident.isalnum() or len(ident) > 64 or ident in seen:
            continue
        if not isinstance(folder, str) or not folder or len(folder) > 2048:
            continue
        pool = value.get('mode') == 'pool'
        members = clean_printers(value.get('members', [])) if pool else []
        if pool and (not 2 <= len(members) <= 16 or any(not m['board_id'] for m in members)):
            continue
        targets = members if pool else clean_printers([dict(ip=value.get('target_ip'))])
        if not targets:
            continue
        seen.add(ident)
        result.append(dict(id=ident, folder=folder, target_ip=targets[0]['ip'],
                           target_board=str(value.get('target_board') or '')[:128],
                           mode='pool' if pool else 'single', members=members,
                           automatic=value.get('automatic') is True,
                           include_existing=value.get('include_existing') is True, enabled=False))
    return result


def app_data_dir() -> Path:
    base = os.environ.get("APPDATA")
    root = Path(base) if base else Path.home() / ".config"
    return root / "MarsDesk"


@dataclass
class AppSettings:
    printer_ip: str = ""
    watch_folder: str = ""
    auto_send: bool = False
    include_existing: bool = False
    theme: str = 'light'
    printer_model_hint: str = ''
    printers: list[dict] = field(default_factory=list)
    monitor_rules: list[dict] = field(default_factory=list)
    language: str = 'zh-CN'
    check_updates: bool = True


class SettingsStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or app_data_dir() / "settings.json"

    def load(self) -> AppSettings:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if raw.get("version") != 1:
                return AppSettings()
            values = raw.get("settings", {})
            return AppSettings(
                printer_ip=str(values.get("printer_ip", AppSettings.printer_ip)),
                watch_folder=str(values.get("watch_folder", "")),
                auto_send=False,
                include_existing=bool(values.get("include_existing", False)),
                theme='dark' if values.get('theme') == 'dark' else 'light',
                printer_model_hint=values.get('printer_model_hint', '') if values.get('printer_model_hint') in EPAX_MODELS else '',
                printers=clean_printers(values.get('printers', [])),
                monitor_rules=clean_monitor_rules(values.get('monitor_rules', [])),
                language='en' if values.get('language') == 'en' else 'zh-CN',
                check_updates=values.get('check_updates') is not False,
            )
        except (OSError, ValueError, TypeError, AttributeError):
            return AppSettings()

    def save(self, settings: AppSettings) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "settings": {
                "printer_ip": settings.printer_ip,
                "watch_folder": settings.watch_folder,
                "include_existing": settings.include_existing,
                "theme": settings.theme,
                "printer_model_hint": settings.printer_model_hint,
                "printers": clean_printers(settings.printers),
                "monitor_rules": clean_monitor_rules(settings.monitor_rules),
                "language": settings.language,
                "check_updates": settings.check_updates,
            },
        }
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.path)
