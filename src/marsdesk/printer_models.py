"""Look up bundled printer photographs without external URLs or runtime imaging tools."""
from __future__ import annotations

import base64
import json
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


_ASSET_DIR = Path(__file__).with_name('web') / 'printers'
_MAX_RESOURCE_BYTES = 1024 * 1024
_PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'


@dataclass(frozen=True)
class PrinterModel:
    key: str
    display_name: str
    brand: str
    asset: str
    aliases: tuple[str, ...]


def normalize_model_name(machine_name: str) -> str:
    """Ignore casing, spacing and punctuation, but never approximate model suffixes."""
    if not isinstance(machine_name, str):
        return ''
    name = unicodedata.normalize('NFKC', machine_name).casefold()
    return ''.join(character for character in name if character.isalnum())


def _resource_path(filename: str, suffix: str) -> Path | None:
    # A manifest can only name flat local resources, never URLs, paths or NTFS streams.
    if not isinstance(filename, str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]*' + re.escape(suffix), filename):
        return None
    try:
        root = _ASSET_DIR.resolve(strict=True)
        resource = (root / filename).resolve(strict=True)
        return resource if resource.parent == root and resource.is_file() else None
    except (OSError, RuntimeError, ValueError):
        return None


def _read_resource(filename: str, suffix: str) -> bytes:
    resource = _resource_path(filename, suffix)
    if resource is None:
        return b''
    try:
        with resource.open('rb') as stream:
            content = stream.read(_MAX_RESOURCE_BYTES + 1)
        return content if len(content) <= _MAX_RESOURCE_BYTES else b''
    except OSError:
        return b''


@lru_cache(maxsize=1)
def _model_index() -> dict[str, PrinterModel | None]:
    try:
        manifest = json.loads(_read_resource('manifest.json', '.json'))
    except (UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(manifest, dict) or manifest.get('schema_version') != 1:
        return {}
    records = manifest.get('models')
    if not isinstance(records, list):
        return {}
    index: dict[str, PrinterModel | None] = {}
    for record in records:
        model = _parse_model(record)
        if model is None:
            continue
        for name in (model.key, model.display_name, *model.aliases):
            normalized = normalize_model_name(name)
            if not normalized:
                continue
            if normalized not in index:
                index[normalized] = model
            elif index[normalized] != model:
                # An ambiguous brandless alias must not choose an arbitrary printer.
                index[normalized] = None
    return index


def _parse_model(record: object) -> PrinterModel | None:
    if not isinstance(record, dict):
        return None
    values = [record.get(field) for field in ('key', 'display_name', 'brand', 'asset')]
    aliases = record.get('aliases')
    if not all(isinstance(value, str) and value for value in values):
        return None
    if not isinstance(aliases, list) or not all(isinstance(alias, str) for alias in aliases):
        return None
    key, display_name, brand, asset = values
    if key != normalize_model_name(display_name) or _resource_path(asset, '.png') is None:
        return None
    return PrinterModel(key, display_name, brand, asset, tuple(aliases))


def lookup_model(machine_name: str) -> PrinterModel | None:
    """Return an immutable catalog entry, or None for unknown/ambiguous models."""
    return _model_index().get(normalize_model_name(machine_name))


def lookup_model_display_name(machine_name: str) -> str:
    """Return the catalog's display name, or an empty string when unknown."""
    model = lookup_model(machine_name)
    return model.display_name if model is not None else ''


@lru_cache(maxsize=64)
def _image_data_uri(asset: str) -> str:
    content = _read_resource(asset, '.png')
    if not content.startswith(_PNG_SIGNATURE):
        return ''
    return 'data:image/png;base64,' + base64.b64encode(content).decode('ascii')


def lookup_model_image(machine_name: str) -> str:
    """Return only a bundled PNG data URI, or an empty string when unavailable."""
    model = lookup_model(machine_name)
    return _image_data_uri(model.asset) if model is not None else ''
