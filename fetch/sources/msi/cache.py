"""MSI 增量缓存：仅保存命中的航天/火箭海警，常规轮次无变化时不写盘。"""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

CACHE_VERSION = 1
_PENDING = None


def empty_cache():
    return {
        'version': CACHE_VERSION,
        'last_full_sync': '',
        'items': {},
    }


def _parse_iso_utc(value):
    text = str(value or '').strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def load_cache(path):
    file_path = Path(path)
    if not file_path.exists():
        return empty_cache()
    try:
        payload = json.loads(file_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return empty_cache()
    if not isinstance(payload, dict) or not isinstance(payload.get('items'), dict):
        return empty_cache()
    return {
        'version': CACHE_VERSION,
        'last_full_sync': str(payload.get('last_full_sync') or ''),
        'items': {str(k): v for k, v in payload['items'].items() if isinstance(v, dict)},
    }


def needs_full_sync(cache, now=None, interval_hours=24.0):
    """首次无缓存、无全量时间，或距上次全量校对超过设定间隔时执行全量同步。"""
    last_sync = _parse_iso_utc((cache or {}).get('last_full_sync'))
    if last_sync is None:
        return True
    current = now or datetime.now(timezone.utc).replace(tzinfo=None)
    if current.tzinfo is not None:
        current = current.astimezone(timezone.utc).replace(tzinfo=None)
    return (current - last_sync) >= timedelta(hours=float(interval_hours))


def _canonical_json(payload):
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)


def reset_pending():
    global _PENDING
    _PENDING = None


def stage_cache(path, cache_payload):
    global _PENDING
    normalized = {
        'version': CACHE_VERSION,
        'last_full_sync': str(cache_payload.get('last_full_sync') or ''),
        'items': dict(sorted((cache_payload.get('items') or {}).items())),
    }
    _PENDING = (str(path), normalized)


def commit_pending():
    """仅当缓存内容相对磁盘发生变化时原子写入，避免每 15 分钟产生无效 git diff。"""
    global _PENDING
    if not _PENDING:
        return False
    path_str, payload = _PENDING
    file_path = Path(path_str)
    serialized = _canonical_json(payload)
    if file_path.exists():
        try:
            existing = json.loads(file_path.read_text(encoding='utf-8'))
            if _canonical_json(existing) == serialized:
                _PENDING = None
                return False
        except (OSError, ValueError):
            pass
    file_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = file_path.with_suffix(file_path.suffix + '.tmp')
    tmp_path.write_text(serialized + '\n', encoding='utf-8')
    os.replace(tmp_path, file_path)
    _PENDING = None
    return True
