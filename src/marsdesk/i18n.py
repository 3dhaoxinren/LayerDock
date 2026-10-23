"""Presentation-only translation; protocol data and user names remain untouched."""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def catalog():
    return json.loads(Path(__file__).with_name('messages.en.json').read_text('utf-8'))


@lru_cache(maxsize=1)
def _patterns():
    templates, prefixes = [], []
    for source, target in catalog().items():
        if re.search(r'\{\d+\}', source):
            parts = re.split(r'(\{\d+\})', source)
            pattern = ''.join('(.*?)' if re.fullmatch(r'\{\d+\}', part) else re.escape(part) for part in parts)
            templates.append((re.compile(pattern, re.DOTALL), target, len(source)))
        elif source.endswith(('：', ' · ', '失败：')) and len(source) > 3:
            prefixes.append((source, target))
    return sorted(templates, key=lambda item: item[2], reverse=True), sorted(prefixes, key=lambda item: len(item[0]), reverse=True)


def translate(message, language='zh-CN'):
    if language != 'en' or not isinstance(message, str) or not message:
        return message
    direct = catalog().get(message)
    if direct is not None:
        return direct
    if not re.search('[\u4e00-\u9fff]', message):
        return message
    # Restrict matching to application-owned message fields, never filenames,
    # model names, paths, IDs, or arbitrary protocol values.
    templates, prefixes = _patterns()
    for pattern, target, _ in templates:
        match = pattern.fullmatch(message)
        if match:
            values = match.groups()
            return re.sub(r'\{(\d+)\}', lambda m: values[int(m[1])], target)
    for source, target in prefixes:
        if message.startswith(source):
            return target + message[len(source):]
    if message.startswith('延时摄影已'):
        return 'Timelapse ' + translate(message[5:], language)
    return message


def present(value, language):
    """Copy only known presentation fields; never mutate service/journal state."""
    if language != 'en':
        return value
    if isinstance(value, list):
        return [present(item, language) for item in value]
    if isinstance(value, dict):
        return {key: translate(item, language) if isinstance(item, str) and
                (key in ('label', 'message', 'error', 'source', 'status_label', 'timelapse_label') or key.endswith('_error'))
                else present(item, language) if isinstance(item, (list, dict)) else item
                for key, item in value.items()}
    return value
