"""UI-independent desktop operations. Only the local window owns this service."""
from __future__ import annotations

import base64
import copy
import hashlib
import ipaddress
import logging
import secrets
import struct
import threading
import time
import zlib
from contextlib import contextmanager
from collections import OrderedDict
from pathlib import Path

from .config import SettingsStore, clean_printers, is_fdm_device
from .dispatch_store import DispatchStore, delivery_key
from .pool_dispatch import PoolDispatchMixin
from . import printer_controls
from .goo_preview import decode_preview
from .sdcp import (create_printer_client, SDCPError, SDCPUnsupportedError, discover_printers,
                   is_printer_idle, printer_activity, local_ip_for, protocol_family, supported_file_extensions, validate_slice_filename)
from .printer_models import lookup_model_image
from .terminal_files import TerminalProfileStore, TerminalFilesError, list_terminal_files, read_preview_header, change_terminal_file, rename_target
from .watcher import GooFolderWatcher
from .updates import UpdateChecker

log = logging.getLogger(__name__)


class _TargetUnavailable(SDCPError):
    pass


def _upload_only(client):
    return getattr(type(client), 'upload_only', False) is True


def _flatten(raw):
    if isinstance(raw, list):
        return [entry for item in raw for entry in _flatten(item)]
    if isinstance(raw, dict):
        for key in ('FileList', 'Files', 'FileInfoList'):
            if key in raw:
                return _flatten(raw[key])
        return [raw]
    return [{'Filename': raw}] if isinstance(raw, str) else []


def _png_preview(header: bytes) -> str:
    pixels = decode_preview(header).split(b'\n', 3)[3]
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff)
    rows = b''.join(b'\0' + pixels[y*870:(y+1)*870] for y in range(290))
    png = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 290, 290, 8, 2, 0, 0, 0))
    png += chunk(b'IDAT', zlib.compress(rows)) + chunk(b'IEND', b'')
    return 'data:image/png;base64,' + base64.b64encode(png).decode('ascii')


def _can_start_file(client, entry):
    """SDCP printing is independent of how the file list was obtained."""
    if 'PRINT_CONTROL' not in (client.info.attributes.get('Capabilities') or []):
        return False
    name = entry.get('Filename', '')
    if (not isinstance(name, str) or Path(name).suffix.lower() not in supported_file_extensions(client.info)
            or any(c in '/\\' or ord(c) < 32 or ord(c) == 127 for c in name)):
        return False
    try:
        file_size = entry.get('Size', entry.get('FileSize', entry.get('usedSize')))
        if file_size is None and entry.get('ProtocolFile') and protocol_family(client.info) == 'sdcp-v3':
            return bool(entry.get('ProtocolPath')) and not entry.get('ReadOnly')
        if int(file_size or 0) <= 0:
            return False
    except (TypeError, ValueError):
        return False
    if entry.get('ReadOnly'):
        # V1 accepts the basename of an internal file. USB path mapping has not
        # been verified, so a same-named USB file must not start an internal one.
        return bool(entry.get('FileToken')) and entry.get('Path') == '/media/mmcblk0p2/' + name
    return True


class DeskService(PoolDispatchMixin):
    def __init__(self, *, start_workers=True, settings_store=None, profiles=None, journal_path=None):
        self._store = settings_store or SettingsStore()
        self._settings = self._store.load()
        if not self._settings.printers:
            self._settings.printers = clean_printers([dict(ip=self._settings.printer_ip,
                      model='已保存的打印机', model_hint=self._settings.printer_model_hint)])
        self._profiles = profiles or TerminalProfileStore()
        self._lock = threading.RLock()
        self._connection_lock = threading.Lock()
        self._files_lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._preview_lock = threading.Lock()
        self._monitor_lock = threading.Lock()
        self._camera_lock = threading.RLock()
        self._camera_stream = None
        self._camera_client = None
        self._camera_epoch = ''
        self._history_lock = threading.Lock()
        self._discovery_lock = threading.Lock()
        self._startup_scanned = False
        self._stop = threading.Event()
        self._client = None
        self._epoch = secrets.token_hex(12)
        self._link_epoch = secrets.token_hex(12)
        self._entries = {}
        self._unsupported = None
        self._preview_cache = OrderedDict()
        self._file_size_job = None
        self._file_size_thread = None
        self._watcher = None
        if journal_path is None and isinstance(self._store, SettingsStore):
            journal_path = self._store.path.with_name('dispatch.sqlite3')
        self._journal = DispatchStore(journal_path)
        self._jobs = self._journal.restore()
        self._pool_unavailable = {}
        self._discovered = {}
        self._monitor_target = ''
        self._monitor_extensions = ()
        self._rules = {rule['id']: dict(rule) for rule in self._settings.monitor_rules}
        self._rule_watchers = {}
        self._background_transfer = False
        self._signatures = set()
        self._state = dict(revision=0, connection='offline', ip=self._settings.printer_ip,
                           model='选择打印机', model_image='', model_image_revision=0, firmware='', protocol='', status={},
                           file_types=['.goo'], protocol_family='', upload_only=False,
                           model_hint=self._settings.printer_model_hint,
                           files=[], files_state='idle', files_error='', files_mode='', files_revision=0,
                           file_sizes_state='idle', file_sizes_completed=0, file_sizes_total=0,
                           activity=[], busy='', transfer=dict(progress=0, label=''),
                           folder=self._settings.watch_folder, monitoring=False, auto_send=False,
                           include_existing=self._settings.include_existing, status_error='', theme=self._settings.theme,
                           monitor_target='')
        self._state.update(capabilities={}, telemetry={}, camera_state='stopped',
                           history=[], history_state='idle', history_error='', filtered_devices=0,
                           discovery_state='idle', discovery_error='', discovery_time='',
                           device_name='')
        self._updater = UpdateChecker(lambda value: self._update(update=value))
        self._state.update(language=self._settings.language, check_updates=self._settings.check_updates,
                           update=dict(self._updater.state))
        if start_workers:
            threading.Thread(target=self._status_loop, daemon=True, name='web-status').start()
            threading.Thread(target=self._upload_loop, daemon=True, name='web-upload').start()

    def _update(self, **fields):
        with self._lock:
            if all(self._state.get(key) == value for key, value in fields.items()):
                return
            if 'model_image' in fields and fields['model_image'] != self._state['model_image']:
                fields['model_image_revision'] = self._state['revision'] + 1
            self._state.update(fields)
            self._state['revision'] += 1

    def _activity(self, message, kind='info'):
        with self._lock:
            self._state['activity'].insert(0, dict(id=secrets.token_hex(6), time=time.strftime('%H:%M:%S'), message=message, kind=kind))
            del self._state['activity'][60:]
            self._state['revision'] += 1

    def snapshot(self, since_revision=None, model_image_revision=None):
        with self._lock:
            # The local UI acknowledges its last revision. Unchanged polls do
            # not copy/serialize the file list, images or activity history.
            if type(since_revision) is int and since_revision == self._state['revision']:
                return None
            result = copy.deepcopy(self._state)
            if type(model_image_revision) is int and model_image_revision == result['model_image_revision']:
                result.pop('model_image')
            info = self._client.info if self._client else None
            status = result['status'] if result['connection'] == 'online' and not result['status_error'] else {}
            result['printer_activity'] = printer_activity(status, info)
            result['capabilities'] = printer_controls.capabilities(info) if info else {}
            result['telemetry'] = printer_controls.telemetry(info, status) if info else {}
            result['discovered_printers'] = copy.deepcopy(list(self._discovered.values()))
            result['printers'] = [dict(row, connection=result['connection'] if row['ip'] == result['ip'] else
                                      'discovered' if row['ip'] in self._discovered else 'saved')
                                  for row in self._settings.printers]
            result['monitor_rules'] = copy.deepcopy(list(self._rules.values()))
            pending = [j for j in self._jobs if j['state'] in ('queued', 'sending', 'uncertain')]
            history = [j for j in self._jobs if j['state'] not in ('queued', 'sending', 'uncertain')][-100:]
            result['queue'] = [self._job_snapshot(job) for job in history + pending]
            return result

    def set_theme(self, theme):
        if theme not in ('light', 'dark'):
            raise ValueError('无效主题')
        with self._lock:
            self._settings.theme = theme
            self._store.save(self._settings)
            self._update(theme=theme)
        return True

    def preferences(self, language=None, check_updates=None):
        if language is not None and language not in ('zh-CN', 'en'):
            raise ValueError('Invalid language')
        if check_updates is not None and type(check_updates) is not bool:
            raise ValueError('Invalid update setting')
        with self._lock:
            if language is not None:
                self._settings.language = language
            if check_updates is not None:
                self._settings.check_updates = check_updates
            self._store.save(self._settings)
            self._update(language=self._settings.language, check_updates=self._settings.check_updates)
        return True

    def _current(self, client):
        if client is not self._client or not client.connected or self._stop.is_set():
            raise SDCPError('连接已变化，请重新连接后操作')
        return client

    def _require_client(self):
        client = self._client
        if self._stop.is_set() or not client or not client.connected or not client.info:
            raise SDCPError('请先连接打印机')
        return client

    def startup_discovery(self):
        """One discovery pass per desktop session; never opens printer controls."""
        with self._lock:
            if self._startup_scanned or self._stop.is_set():
                return
            self._startup_scanned = True
        try:
            self.discover()
        except Exception:
            log.warning('Startup discovery failed; manual retry remains available')

    def discover(self):
        if not self._discovery_lock.acquire(blocking=False):
            raise SDCPError('局域网扫描正在进行，请稍候')
        try:
            with self._lock:
                if self._stop.is_set():
                    raise SDCPError('程序正在关闭')
                self._discovered = {}
                self._update(discovery_state='scanning', discovery_error='', filtered_devices=0)
            found = discover_printers()
            visible = [p for p in found if not is_fdm_device(p.attributes)]
            rows = clean_printers([self._printer_record(p) for p in visible])
            with self._lock:
                if self._stop.is_set():
                    return []
                self._discovered = {row['ip']: row for row in rows}
                self._update(discovery_state='ready', discovery_error='', discovery_time=time.strftime('%H:%M:%S'),
                             filtered_devices=len(found) - len(visible))
                self._state['revision'] += 1
            log.info('LAN discovery completed: %d visible, %d FDM filtered', len(rows), len(found) - len(visible))
            return [dict(row, model_image=lookup_model_image(row['model'])) for row in rows]
        except Exception as exc:
            with self._lock:
                if not self._stop.is_set():
                    self._update(discovery_state='error', discovery_error=str(exc))
            raise
        finally:
            self._discovery_lock.release()

    def _printer_record(self, info, model_hint='', ip=None):
        return dict(ip=ip or info.printer_ip, model=str(info.attributes.get('MachineName') or '未知型号'),
                    board_id=info.mainboard_id, protocol=info.protocol_version,
                    firmware=str(info.attributes.get('FirmwareVersion') or ''), model_hint=model_hint,
                    file_types=list(supported_file_extensions(info)), supported=protocol_family(info) != 'unsupported')

    def printer_image(self, ip):
        """Fetch a saved/discovered device's bundled image outside status polling."""
        with self._lock:
            row = next((p for p in self._settings.printers if p['ip'] == ip), None)
            row = row or self._discovered.get(ip)
            if row is None:
                raise ValueError('打印机未保存，请先添加设备')
            model = row['model']
        return lookup_model_image(model)

    def _save_printer(self, row):
        # Caller holds _lock. IP selects the connection; board ID binds queued work.
        previous = self._settings.printers
        updated = [row if p['ip'] == row['ip'] else p for p in previous]
        if not any(p['ip'] == row['ip'] for p in previous):
            updated.append(row)
        self._settings.printers = clean_printers(updated)
        self._store.save(self._settings)
        self._state['revision'] += 1

    def add_discovered(self, ips=None):
        with self._lock:
            selected = list(self._discovered) if ips is None else ips
            if not isinstance(selected, list) or any(ip not in self._discovered for ip in selected):
                raise ValueError('请重新搜索局域网后添加设备')
            for ip in selected:
                row = self._discovered[ip]
                old = next((p for p in self._settings.printers if p['ip'] == ip), None)
                if old and old.get('board_id') == row.get('board_id'):
                    row = dict(row, model_hint=old.get('model_hint', ''),
                               file_types=old.get('file_types') or row['file_types'])
                self._save_printer(row)
            return len(selected)

    def remove_printer(self, ip):
        with self._lock:
            if self._client and self._client.connected and self._client.printer_ip == ip:
                raise ValueError('请先断开该打印机')
            if self._monitor_target == ip and self._state['monitoring']:
                raise ValueError('请先停止此设备的目录监视')
            if any(rule['target_ip'] == ip or any(m['ip'] == ip for m in rule.get('members', []))
                   for rule in self._rules.values()):
                raise ValueError('请先移除此设备的目录绑定规则')
            if any((job['target'] == ip or any(m['ip'] == ip for m in job.get('members', [])))
                   and job['state'] in ('queued', 'sending', 'uncertain') for job in self._jobs):
                raise ValueError('请先完成或取消此设备的传输任务')
            self._settings.printers = [p for p in self._settings.printers if p['ip'] != ip]
            self._store.save(self._settings)
            self._state['revision'] += 1
            return True

    def file_extensions(self):
        with self._lock:
            return tuple(self._state['file_types'])

    def connect(self, host, model_hint=''):
        address = ipaddress.IPv4Address(host)
        if not address.is_private or address.is_unspecified or address.is_multicast:
            raise ValueError('请输入局域网打印机 IPv4 地址')
        if not self._connection_lock.acquire(blocking=False):
            raise SDCPError('正在处理设备连接，请稍候')
        client = None
        epoch = None
        log.info('Connecting printer %s', host)
        try:
            self.disconnect()
            with self._lock:
                if self._stop.is_set():
                    raise SDCPError('程序正在关闭')
                epoch = self._epoch = secrets.token_hex(12)
            self._update(connection='connecting', ip=host, files_state='idle', files_error='')
            def status(value):
                with self._lock:
                    if epoch == self._epoch and not self._background_transfer:
                        self._update(status=value, status_error='')
            def transfer(progress, label):
                with self._lock:
                    if epoch == self._epoch:
                        value = dict(self._state['transfer'], progress=round(progress * 100), label=label)
                        self._update(transfer=value)
            def transfer_metrics(metrics):
                with self._lock:
                    if epoch == self._epoch:
                        self._update(transfer=dict(self._state['transfer'], **metrics))
            def connection(connected):
                with self._lock:
                    if epoch == self._epoch and not connected and not self._background_transfer:
                        self._link_epoch = secrets.token_hex(12)
                        self._entries.clear()
                        self._preview_cache.clear()
                        self._file_size_job = None
                        self._update(connection='reconnecting', status={}, files=[], files_state='idle',
                                     file_sizes_state='idle',
                                     status_error='连接暂时中断，正在等待打印机回连')
            client = create_printer_client(host, local_ip_for(host), model_hint=model_hint, on_status=status, on_transfer=transfer,
                                       on_transfer_metrics=transfer_metrics, on_connection=connection)
            with self._lock:
                if epoch != self._epoch or self._stop.is_set():
                    raise SDCPError('连接已取消')
                self._client = client
            info = client.connect()
            if is_fdm_device(info.attributes):
                raise SDCPUnsupportedError('已过滤 FDM 设备；Mars Desk 当前管理树脂打印机')
            if protocol_family(info) == 'sdcp-v3':
                # Discovery need not contain capabilities or accepted slice formats.
                # The protocol only guarantees them after a Cmd1 request.
                client.request_attributes()
                info = client.info
                if is_fdm_device(info.attributes):
                    raise SDCPUnsupportedError('已过滤 FDM 设备；层序当前管理树脂打印机')
            with self._lock:
                if epoch != self._epoch or self._stop.is_set():
                    raise SDCPError('连接已取消')
                self._current(client)
                self._settings.printer_ip = host
                self._settings.printer_model_hint = model_hint
                self._save_printer(self._printer_record(info, model_hint, host))
                model = str(info.attributes.get('MachineName') or '未知型号')
                self._update(connection='online', model=model, model_image=lookup_model_image(model),
                             firmware=info.attributes.get('FirmwareVersion', ''), protocol=info.protocol_version,
                             protocol_family=protocol_family(info), file_types=list(supported_file_extensions(info)),
                             upload_only=_upload_only(client), model_hint=model_hint,
                             device_name=str(info.attributes.get('Name') or model),
                             status=info.initial_status, status_error='')
                if _upload_only(client):
                    self._update(auto_send=False)
            self._activity(f'已连接 {info.attributes.get("MachineName", host)}')
            self.refresh_files()
            return True
        except Exception as exc:
            log.exception('Printer connection failed for %s', host)
            if client:
                try:
                    client.disconnect()
                except Exception:
                    log.exception('Printer cleanup failed for %s', host)
            with self._lock:
                if epoch is not None and epoch == self._epoch:
                    if client is self._client:
                        self._client = None
                    self._update(connection='offline', status={}, status_error='连接失败：' + str(exc))
            raise
        finally:
            self._connection_lock.release()

    def disconnect(self):
        if not self._io_lock.acquire(blocking=False):
            raise SDCPError('正在传输或操作文件，请完成后再断开')
        try:
            self.stop_camera()
            with self._lock:
                self._epoch = secrets.token_hex(12)
                self._link_epoch = secrets.token_hex(12)
                client, self._client = self._client, None
                self._entries.clear()
                self._preview_cache.clear()
                self._file_size_job = None
                self._unsupported = None
                self._update(connection='offline', files=[], files_state='idle', files_error='', status={},
                             file_sizes_state='idle', file_sizes_completed=0, file_sizes_total=0,
                             status_error='', transfer=dict(progress=0, label=''),
                             history=[], history_state='idle', history_error='', device_name='')
            if client:
                client.disconnect()
        finally:
            self._io_lock.release()

    def refresh_files(self):
        client = self._require_client()
        if _upload_only(client):
            with self._lock:
                self._current(client)
                self._entries.clear()
                self._update(files=[], files_state='unsupported', files_error='', files_mode='upload-only')
            return True
        if not self._files_lock.acquire(timeout=20):
            raise SDCPError('文件列表仍在读取，请稍后重试')
        link_epoch = self._link_epoch
        try:
            with self._lock:
                self._current(client)
                epoch = self._epoch
                self._file_size_job = None
                self._update(files_state='loading', files_error='', file_sizes_state='idle')
                terminal = self._unsupported is client
            raw = None
            if not terminal:
                try:
                    raw = client.list_files()
                except SDCPUnsupportedError:
                    terminal = True
                    with self._lock:
                        self._current(client)
                        self._unsupported = client
            if terminal:
                profile = self._profiles.load(client.printer_ip, client.info.mainboard_id)
                if not profile:
                    raise TerminalFilesError('固件不支持网络文件列表，请在连接设置中配置维护终端')
                raw = list_terminal_files(client.printer_ip, profile)
            self._current(client)
            entries, rows = {}, []
            for entry in _flatten(raw):
                name = str(entry.get('Filename') or entry.get('FileName') or entry.get('Name') or entry.get('name') or '')
                if not name:
                    continue
                # Bind selections to this connection and the observed file identity.
                # A replacement at the same path must not inherit an open dialog.
                identity = (epoch, link_epoch, client.info.mainboard_id, entry.get('ProtocolPath') or entry.get('Path', name),
                            entry.get('FileToken'), entry.get('Size', entry.get('FileSize')))
                ident = hashlib.sha256(repr(identity).encode()).hexdigest()[:24]
                entry = dict(entry, Filename=name)
                entries[ident] = entry
                rows.append(dict(id=ident, name=name, size=entry.get('Size', entry.get('FileSize', entry.get('usedSize'))),
                                 source=entry['ProtocolPath'].rsplit('/', 1)[0] or '/' if entry.get('ProtocolPath')
                                        else entry.get('Source', '打印机'), can_manage=bool(entry.get('CanManage')),
                                 can_print=_can_start_file(client, entry), can_delete=bool(entry.get('CanManage')) or not entry.get('ReadOnly', False),
                                 can_preview=(bool(entry.get('Path')) and (entry.get('Size') or 0) > 0
                                             and name.lower().endswith('.goo')) or
                                     (protocol_family(client.info) == 'sdcp-v3' and
                                      client.supports_preview(entry.get('ProtocolPath', '')) is True)))
            with self._lock:
                self._current(client)
                if link_epoch != self._link_epoch:
                    raise SDCPError('读取期间连接已变化，请等待重新读取')
                self._entries = entries
                self._preview_cache.clear()
                self._update(files=rows, files_state='ready', files_error='', files_mode='terminal' if terminal else 'sdcp',
                             files_revision=self._state['files_revision'] + 1)
                self._queue_file_sizes(client, link_epoch)
            log.info('WebUI file list loaded: %d entries', len(rows))
            return True
        except Exception as exc:
            with self._lock:
                if client is self._client and client.connected and link_epoch == self._link_epoch:
                    self._entries.clear()
                    self._update(files=[], files_state='error', files_error=str(exc))
            return False
        finally:
            self._files_lock.release()

    def _queue_file_sizes(self, client, link_epoch):
        """Caller holds _lock; one lazy worker handles the newest file list."""
        supports = getattr(client, 'supports_file_size', None)
        candidates = [(ident, entry['ProtocolPath']) for ident, entry in self._entries.items()
                      if entry.get('ProtocolPath') and callable(supports)
                      and supports(entry['ProtocolPath']) is True
                      and entry.get('Size', entry.get('FileSize')) is None]
        pending = {ident for ident, _ in candidates}
        self._update(files=[dict(row, size_pending=row['id'] in pending) for row in self._state['files']],
                     file_sizes_state='loading' if candidates else 'idle',
                     file_sizes_completed=0, file_sizes_total=len(candidates))
        if not candidates:
            return
        self._file_size_job = (client, link_epoch, self._state['files_revision'], candidates)
        if self._file_size_thread is None:
            self._file_size_thread = threading.Thread(target=self._file_sizes_loop, daemon=True, name='file-sizes')
            self._file_size_thread.start()

    def _file_size_job_current(self, job):
        client, link_epoch, revision, _ = job
        return (self._file_size_job is job and not self._stop.is_set() and client is self._client
                and client.connected and link_epoch == self._link_epoch
                and revision == self._state['files_revision'] and self._state['files_state'] == 'ready')

    def _file_sizes_loop(self):
        while True:
            with self._lock:
                job = self._file_size_job
                if job is None or not self._file_size_job_current(job):
                    self._file_size_thread = None
                    return
            try:
                self._fill_file_sizes(job)
            except Exception:
                log.exception('File-size metadata worker failed')
            finally:
                with self._lock:
                    if self._file_size_job is job:
                        if self._file_size_job_current(job):
                            self._update(files=[dict(row, size_pending=False) for row in self._state['files']],
                                         file_sizes_state='partial' if any(row['size'] is None for row in self._state['files']) else 'ready')
                            log.info('File-size metadata refreshed: %d/%d known',
                                     sum(row['size'] is not None for row in self._state['files']), len(self._state['files']))
                        self._file_size_job = None

    def _fill_file_sizes(self, job):
        client, _, _, candidates = job
        deadline, failures = time.monotonic() + 20.0, 0
        for completed, (ident, path) in enumerate(candidates, 1):
            with self._lock:
                if not self._file_size_job_current(job):
                    return
                if self._state['busy'] or self._background_transfer:
                    break
            if time.monotonic() >= deadline or failures >= 3:
                break
            try:
                size = client.read_file_size(path, timeout=min(2.0, deadline - time.monotonic()))
                if type(size) is not int or not 0 <= size <= 2**53 - 1:
                    raise SDCPError('文件大小无效')
                failures = 0
            except Exception:
                size = None
                failures += 1
            with self._lock:
                if not self._file_size_job_current(job):
                    return
                rows = [dict(row, size=size if size is not None else row['size'], size_pending=False)
                        if row['id'] == ident else row for row in self._state['files']]
                self._update(files=rows, file_sizes_completed=completed)

    def _entry(self, ident):
        with self._lock:
            entry = self._entries.get(ident)
            if entry is None:
                raise ValueError('文件列表已变化，请刷新后重新选择')
            return dict(entry)

    def preview(self, ident):
        client = self._require_client()
        entry = self._entry(ident)
        modern = protocol_family(client.info) == 'sdcp-v3'
        if not modern and (not entry.get('Path') or not entry.get('Size')):
            raise ValueError('该文件没有可用预览')
        key = (client.info.mainboard_id, ident, entry.get('FileToken'))
        files_revision = self._state['files_revision']
        with self._preview_lock:
            with self._lock:
                self._current(client)
                if key in self._preview_cache:
                    self._preview_cache.move_to_end(key)
                    return self._preview_cache[key]
            if modern:
                header, file_size = client.read_preview_header(entry.get('ProtocolPath', ''))
                image = _png_preview(header)
            else:
                profile = self._profiles.load(client.printer_ip, client.info.mainboard_id)
                if not profile:
                    raise TerminalFilesError('请先配置维护终端')
                image = _png_preview(read_preview_header(client.printer_ip, profile, entry))
            with self._lock:
                self._current(client)
                self._entry(ident)
                if files_revision != self._state['files_revision']:
                    raise SDCPError('预览读取期间文件列表已刷新，请重新选择')
                if modern:
                    rows = [dict(row, size=file_size) if row['id'] == ident else row for row in self._state['files']]
                    self._update(files=rows)
                self._preview_cache[key] = image
                while len(self._preview_cache) > 16:
                    self._preview_cache.popitem(last=False)
            log.info('WebUI preview decoded: 290x290')
            return image

    def change_file(self, ident, *, name=None, confirmed=False):
        if confirmed is not True:
            raise ValueError('需要确认文件操作')
        client, entry = self._require_client(), self._entry(ident)
        if not self._io_lock.acquire(blocking=False):
            raise SDCPError('已有文件正在传输或修改，请稍候')
        try:
            self._update(busy='file')
            self._current(client)
            if not is_printer_idle(client.request_status(), client.info):
                raise SDCPError('打印机忙碌，暂时不能修改文件')
            self._current(client)
            self._entry(ident)
            if entry.get('CanManage'):
                profile = self._profiles.load(client.printer_ip, client.info.mainboard_id)
                if not profile:
                    raise TerminalFilesError('请先配置维护终端')
                if name is not None:
                    rename_target(entry['Path'], name)
                change_terminal_file(client.printer_ip, profile, entry, new_name=name)
            elif name is None and not entry.get('ReadOnly'):
                client.delete_file(entry.get('ProtocolPath') or entry['Filename'])
            else:
                raise ValueError('当前文件不支持此操作')
            self._activity(('已重命名：' + name) if name is not None else ('已删除：' + entry['Filename']))
            return True
        finally:
            self._update(busy='')
            self._io_lock.release()
            if client is self._client and client.connected:
                try:
                    self.refresh_files()
                except SDCPError:
                    pass

    def start_camera(self):
        if not self._connection_lock.acquire(blocking=False):
            raise SDCPError('正在连接或传输，请稍后打开摄像头')
        try:
            with self._camera_lock:
                client = self._require_client()
                if not printer_controls.capabilities(client.info).get('camera'):
                    raise SDCPUnsupportedError('此设备没有可用摄像头')
                if self._camera_stream:
                    return True
                epoch = self._link_epoch
                url = client.start_camera()
                stream = None
                try:
                    from .camera import CameraStream
                    stream = CameraStream(client.printer_ip, url)
                    self._current(client)
                    if epoch != self._link_epoch:
                        raise SDCPError('打开摄像头期间连接已变化')
                    stream.start()
                    self._camera_stream, self._camera_client, self._camera_epoch = stream, client, epoch
                    self._update(camera_state='starting')
                    return True
                except Exception:
                    if stream:
                        stream.close()
                    client.stop_camera()
                    raise
        finally:
            self._connection_lock.release()

    def stop_camera(self):
        with self._camera_lock:
            stream, client = self._camera_stream, self._camera_client
            self._camera_stream = self._camera_client = None
            self._camera_epoch = ''
            try:
                if stream:
                    stream.close()
            finally:
                if client:
                    try:
                        client.stop_camera()
                    except Exception:
                        log.warning('Camera release was not acknowledged')
                self._update(camera_state='stopped')
        return True

    def camera_snapshot(self, after_revision=None):
        with self._camera_lock:
            if not self._camera_stream:
                return dict(state='stopped', revision=0, error='')
            client = self._camera_client
            stale = (client is not self._client or not client.connected
                     or self._camera_epoch != self._link_epoch or self._stop.is_set())
            if not stale:
                result = self._camera_stream.snapshot(after_revision)
                self._update(camera_state=result['state'])
            if stale:
                self.stop_camera()
                return dict(state='stopped', revision=0, error='设备连接已变化，请重新打开摄像头')
            if result['state'] in ('error', 'stopped'):
                self.stop_camera()
            return result

    def refresh_history(self):
        client = self._require_client()
        epoch = self._link_epoch
        if not self._history_lock.acquire(blocking=False):
            raise SDCPError('打印历史正在读取，请稍候')
        self._update(history_state='loading', history_error='')
        try:
            rows = printer_controls.history(client, limit=30)
            with self._lock:
                self._current(client)
                if epoch != self._link_epoch:
                    raise SDCPError('读取历史期间连接已变化')
                self._update(history=rows, history_state='ready', history_error='')
            return True
        except Exception as exc:
            with self._lock:
                if client is self._client and epoch == self._link_epoch:
                    self._update(history=[], history_state='error', history_error=str(exc))
            raise
        finally:
            self._history_lock.release()

    def device_action(self, action, *, value=None, confirmed=False, expected_client=None, expected_link_epoch=None):
        if confirmed is not True:
            raise ValueError('需要确认设备设置')
        client = self._require_client()
        if not self._io_lock.acquire(blocking=False):
            raise SDCPError('正在传输或修改文件，请稍候')
        try:
            self._update(busy='control')
            self._current(expected_client if expected_client is not None else client)
            if expected_link_epoch is not None and expected_link_epoch != self._link_epoch:
                raise SDCPError('确认期间设备连接已变化，请重新操作')
            status = client.request_status()
            self._current(client)
            if expected_link_epoch is not None and expected_link_epoch != self._link_epoch:
                raise SDCPError('设备连接已变化，请重新操作')
            if not is_printer_idle(status, client.info):
                raise SDCPError('请等设备空闲后修改设置')
            if action == 'rename':
                name = printer_controls.rename_device(client, value)
                self._current(client)
                if expected_link_epoch is not None and expected_link_epoch != self._link_epoch:
                    raise SDCPError('设置期间连接已变化，请刷新确认设备名称')
                client.info.attributes['Name'] = name
                self._update(device_name=name)
                self._activity('设备名称已更新：' + name)
            elif action == 'timelapse':
                printer_controls.set_timelapse(client, value)
                self._current(client)
                if expected_link_epoch is not None and expected_link_epoch != self._link_epoch:
                    raise SDCPError('设置期间连接已变化，请刷新确认延时摄影状态')
                self._update(status=dict(status, TimeLapseStatus=int(value)))
                self._activity('延时摄影已' + ('开启' if value else '关闭'))
            else:
                raise ValueError('不支持的设备设置')
            return True
        finally:
            self._update(busy='')
            self._io_lock.release()

    def printer_action(self, action, *, ident=None, confirmed=False, expected_client=None, expected_link_epoch=None):
        if confirmed is not True:
            raise ValueError('需要确认打印操作')
        client = self._require_client()
        methods = dict(pause='pause_print', resume='continue_print', stop='stop_print')
        if not self._io_lock.acquire(blocking=False):
            raise SDCPError('文件正在传输或修改，请稍候')
        try:
            self._update(busy='control')
            if expected_client is not None:
                self._current(expected_client)
            if expected_link_epoch is not None and expected_link_epoch != self._link_epoch:
                raise SDCPError('确认期间连接已变化，请重新确认打印操作')
            self._current(client)
            if action == 'start':
                entry = self._entry(ident)
                if not _can_start_file(client, entry):
                    raise ValueError('此文件暂不支持远程开始打印，请选择设备支持的有效切片')
                # Re-enumerate metadata only, never read back the slice. An open
                # confirmation cannot silently follow a deleted/replaced file.
                if not self.refresh_files():
                    raise SDCPError('无法确认文件仍在打印机上，请刷新列表后重试')
                self._current(client)
                entry = self._entry(ident)
                status = client.request_status()
                self._current(client)
                self._entry(ident)
                self._update(status=status, status_error='')
                if not is_printer_idle(status, client.info):
                    raise SDCPError('打印机忙碌或状态未知，不能开始新的打印')
                client.start_print(entry.get('ProtocolPath') or entry['Filename'])
                self._activity('已发送开始打印命令：' + entry['Filename'])
            elif action in methods:
                status = client.request_status()
                self._current(client)
                self._update(status=status, status_error='')
                if not printer_activity(status, client.info)['print_active']:
                    raise SDCPError('当前没有可控制的打印任务，任务可能已完成或状态尚未更新')
                getattr(client, methods[action])()
                self._activity('打印控制命令已发送')
            else:
                raise ValueError('不支持的打印操作')
            return True
        finally:
            self._update(busy='')
            self._io_lock.release()

    def terminal_config(self):
        client = self._require_client()
        profile = self._profiles.load(client.printer_ip, client.info.mainboard_id) or {}
        return dict(port=profile.get('port', 2323), username=profile.get('username', 'root'), has_password=bool(profile.get('password')))

    def save_terminal(self, port, username, password):
        client = self._require_client()
        if not password:
            password = (self._profiles.load(client.printer_ip, client.info.mainboard_id) or {}).get('password', '')
        self._profiles.save(client.printer_ip, client.info.mainboard_id, int(port), username, password)
        self._activity('文件读取设置已保存')
        return self.refresh_files()

    def configure_monitor(self, folder, enabled, automatic, include_existing):
        with self._monitor_lock:
            if self._stop.is_set():
                raise SDCPError('程序正在关闭')
            return self._configure_monitor(folder, enabled, automatic, include_existing)

    def _configure_monitor(self, folder, enabled, automatic, include_existing):
        if any(type(value) is not bool for value in (enabled, automatic, include_existing)):
            raise ValueError('无效监视设置')
        if enabled and automatic and self._client and _upload_only(self._client):
            raise ValueError('此旧协议没有可验证的空闲状态，请使用手动上传；目录仍可用于发现新切片')
        if enabled and automatic:
            self._require_client()
        path = Path(folder).expanduser() if folder else None
        if enabled and (path is None or not path.is_dir()):
            raise ValueError('请先选择有效的切片输出目录')
        if self._watcher:
            self._watcher.stop()
            self._watcher = None
        with self._lock:
            self._monitor_target = self._settings.printer_ip if enabled else ''
            self._monitor_extensions = self.file_extensions()
            self._settings.watch_folder = str(path) if path else ''
            self._settings.include_existing = include_existing
            self._store.save(self._settings)
            self._update(folder=self._settings.watch_folder, monitoring=enabled, auto_send=automatic and enabled,
                         include_existing=include_existing, monitor_target=self._monitor_target)
        if enabled:
            self._watcher = GooFolderWatcher(path, self._candidate, include_existing=include_existing,
                                            extensions=lambda: self._monitor_extensions,
                                            on_error=lambda message: self._activity(message, 'error'))
            self._watcher.start()
        self._activity('目录监视已开启' if enabled else '目录监视已关闭')
        return True

    def _candidate(self, candidate):
        with self._lock:
            if not self._state['monitoring'] or self._stop.is_set():
                return
            automatic = self._state['auto_send']
            target = self._monitor_target
        if automatic:
            self.enqueue(candidate.path, automatic=True, target_ip=target)
        else:
            self._activity('发现切片：' + candidate.path.name)

    def save_monitor_rule(self, folder, target_ip, enabled, automatic, include_existing, ident='', *, mode='single', target_ips=None):
        if any(type(value) is not bool for value in (enabled, automatic, include_existing)):
            raise ValueError('无效监视设置')
        if not folder or not folder.strip():
            raise ValueError('请选择有效的切片输出目录')
        path = Path(folder).expanduser().resolve()
        if not path.is_dir():
            raise ValueError('请选择有效的切片输出目录')
        if mode not in ('single', 'pool'):
            raise ValueError('无效目录绑定模式')
        with self._monitor_lock:
            with self._lock:
                if self._stop.is_set():
                    raise SDCPError('程序正在关闭')
                members, extensions = self._pool_members(target_ips) if mode == 'pool' else ([], ())
                if members:
                    target_ip = members[0]['ip']
                target = next((p for p in self._settings.printers if p['ip'] == target_ip), None)
                if not target or not target.get('supported'):
                    raise ValueError('请先添加支持的目标打印机')
                if automatic and not target['protocol'].upper().startswith(('V1.', 'V3.')):
                    raise ValueError('此协议没有可靠的空闲状态，请改为仅发现文件')
                if not target.get('board_id') or not target.get('file_types'):
                    raise ValueError('请先连接一次目标打印机，确认身份和切片格式')
                if ident and ident not in self._rules:
                    raise ValueError('此规则已变化，请重新选择')
                if not ident and len(self._rules) >= 16:
                    raise ValueError('最多保存 16 条目录规则')
                if any(rule['id'] != ident and rule['folder'] == str(path) and rule['target_ip'] == target_ip
                       for rule in self._rules.values()):
                    raise ValueError('此目录与打印机已经绑定，请编辑已有规则')
                if any(rule['id'] != ident and Path(rule['folder']) == path
                       and (mode == 'pool' or rule.get('mode') == 'pool') for rule in self._rules.values()):
                    raise ValueError('机器池目录只能保留一条绑定，避免重复发送；请编辑已有规则')
                previous_rule = self._rules.get(ident)
                if previous_rule and any(j.get('rule_id') == ident and j['state'] in ('queued', 'sending', 'uncertain') for j in self._jobs):
                    same = (previous_rule['folder'] == str(path) and previous_rule.get('mode', 'single') == mode
                            and previous_rule['target_ip'] == target_ip
                            and {(m['ip'], m['board_id']) for m in previous_rule.get('members', [])} ==
                                {(m['ip'], m['board_id']) for m in members})
                    if not same:
                        raise ValueError('此规则还有待处理任务，请先完成或取消，再修改接收设备/目录')
                ident = ident or secrets.token_hex(10)
            previous = self._rule_watchers.pop(ident, None)
            if previous:
                previous.stop()
            rule = dict(id=ident, folder=str(path), target_ip=target_ip, enabled=enabled,
                        automatic=automatic, include_existing=include_existing, target_board=target['board_id'],
                        mode=mode, members=members)
            with self._lock:
                self._rules[ident] = rule
                self._settings.monitor_rules = list(self._rules.values())
                self._store.save(self._settings)
                self._state['revision'] += 1
            if enabled:
                def candidate(value):
                    with self._lock:
                        if self._rules.get(ident) is not rule or not rule['enabled'] or self._stop.is_set():
                            return
                    if rule['automatic']:
                        if mode == 'pool':
                            self.enqueue_pool(value.path, ident, getattr(value, 'signature', None))
                        else:
                            self.enqueue(value.path, automatic=True, target_ip=target_ip, rule_id=ident)
                    else:
                        self._activity(f'发现切片（{target_ip}）：{value.path.name}')
                extensions = extensions or tuple(target['file_types'])
                watcher = GooFolderWatcher(path, candidate, include_existing=include_existing,
                                           poll_seconds=2, extensions=lambda: extensions,
                                           on_error=lambda message: self._activity(message, 'error'))
                self._rule_watchers[ident] = watcher
                try:
                    watcher.start()
                except Exception:
                    with self._lock:
                        rule['enabled'] = False
                        self._state['revision'] += 1
                    self._rule_watchers.pop(ident, None)
                    raise
            destination = f'{target["model"]} · {len(members)} 台机器池' if members else f'{target["model"]} ({target_ip})'
            self._activity(f'目录绑定已保存：{path.name} → {destination}')
            return ident

    def remove_monitor_rule(self, ident):
        with self._monitor_lock:
            with self._lock:
                if any(j.get('rule_id') == ident and j['state'] in ('queued', 'sending', 'uncertain') for j in self._jobs):
                    raise ValueError('请先处理此规则的待传任务与待确认结果，再移除绑定')
            watcher = self._rule_watchers.pop(ident, None)
            if watcher:
                watcher.stop()
            with self._lock:
                self._rules.pop(ident, None)
                self._settings.monitor_rules = list(self._rules.values())
                self._store.save(self._settings)
                self._state['revision'] += 1
        return True

    def _job_enabled(self, job):
        if not job['automatic']:
            return True
        if job.get('rule_id'):
            rule = self._rules.get(job['rule_id'])
            if job.get('mode') == 'pool':
                return bool(rule and rule['enabled'] and rule['automatic'] and rule.get('mode') == 'pool'
                            and rule['folder'] == str(job['path'].parent)
                            and {(m['ip'], m['board_id']) for m in rule['members']} ==
                                {(m['ip'], m['board_id']) for m in job['members']})
            return bool(rule and rule['enabled'] and rule['automatic'] and rule['target_ip'] == job['target']
                        and rule['folder'] == str(job['path'].parent))
        return self._state['auto_send']

    def enqueue(self, path, *, automatic=False, target_ip=None, expected_client=None, expected_link_epoch=None, rule_id=''):
        with self._lock:
            if expected_client is not None:
                self._current(expected_client)
                if expected_link_epoch != self._link_epoch:
                    raise SDCPError('选择文件期间连接已变化，请重新选择目标设备')
            target_ip = target_ip or self._settings.printer_ip
            target = next((p for p in self._settings.printers if p['ip'] == target_ip), None)
            extensions = tuple(target.get('file_types') or self.file_extensions()) if target else self.file_extensions()
            board_id = target.get('board_id', '') if target else ''
            model = target.get('model') or target_ip if target else target_ip
            if self._client and self._client.connected and self._client.printer_ip == target_ip:
                extensions = supported_file_extensions(self._client.info)
                board_id = self._client.info.mainboard_id
            if rule_id:
                rule = self._rules.get(rule_id)
                if not rule or rule['target_ip'] != target_ip or rule.get('mode') == 'pool':
                    raise ValueError('目录绑定已经变化，未加入队列')
                board_id = rule['target_board']
        path = Path(path).expanduser().resolve(strict=True)
        info = path.stat()
        if path.suffix.lower() not in extensions or not path.is_file() or info.st_size <= 0:
            raise ValueError('请选择已完成写入、格式受当前打印机支持的非空切片文件')
        validate_slice_filename(path.name)
        signature = (str(path), info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        with self._lock:
            if expected_client is not None:
                self._current(expected_client)
                if expected_link_epoch != self._link_epoch:
                    raise SDCPError('选择文件期间连接已变化，请重新选择目标设备')
            if self._stop.is_set():
                raise SDCPError('程序正在关闭')
            dedupe = (target_ip, signature)
            if dedupe in self._signatures:
                return False
            self._trim_job_history()
            job = dict(id=secrets.token_hex(10), name=path.name, size=info.st_size, state='queued',
                                   label='等待设备空闲', automatic=automatic, path=path, signature=signature,
                                   target=target_ip, target_ip=target_ip, target_model=model, target_board=board_id,
                                   rule_id=rule_id, retry_after=0)
            if automatic:
                import os
                scope = 'device:' + (board_id or target_ip)
                job.update(scope=scope, dedupe_key=delivery_key(scope, (os.path.normcase(str(path)), *signature[1:])))
                if not self._journal.insert(job):
                    return False
            self._signatures.add(dedupe)
            self._jobs.append(job)
            self._state['revision'] += 1
        return True

    def cancel_job(self, ident):
        with self._lock:
            if self._stop.is_set():
                raise SDCPError('程序正在关闭')
            for job in self._jobs:
                if job['id'] == ident and job['state'] == 'queued' and not job.get('dispatching'):
                    self._save_job(job, state='cancelled', label='已取消')
                    self._signatures.discard((job['target'], job['signature']))
                    self._state['revision'] += 1
                    return True
        raise ValueError('只能取消尚未开始的任务')

    def _upload_loop(self):
        while not self._stop.wait(.75):
            with self._lock:
                job = next((j for j in self._jobs if j['state'] == 'queued' and self._job_enabled(j)
                            and j.get('retry_after', 0) <= time.monotonic()), None)
            if job is None or not self._connection_lock.acquire(blocking=False):
                continue
            if not self._io_lock.acquire(blocking=False):
                self._connection_lock.release()
                continue
            try:
                with self._lock:
                    if job['state'] != 'queued' or not self._job_enabled(job):
                        continue
                    job['dispatching'] = True
                    self._state['revision'] += 1
                if job.get('mode') == 'pool':
                    self._dispatch_pool(job)
                else:
                    with self._transfer_client(job) as client:
                        if not self._send_job(client, job):
                            job['retry_after'] = time.monotonic() + 5
                            continue
            except _TargetUnavailable as exc:
                with self._lock:
                    job.update(retry_after=time.monotonic() + 20, label='目标离线，等待重连')
                    self._state['revision'] += 1
                log.info('Queued target unavailable %s (%s)', job['target'], type(exc).__name__)
            except Exception as exc:
                log.warning('Slice transfer failed: %s', exc)
                with self._lock:
                    uncertain = job['state'] == 'sending' and bool(job.get('dedupe_key'))
                    try:
                        self._save_job(job, state='uncertain' if uncertain else 'error',
                                       label='传输结果待确认，不会自动重发：' + str(exc) if uncertain else str(exc))
                    except Exception:
                        job.update(state='uncertain' if uncertain else 'error', label='任务记录写入失败，已停止此任务，请核对设备')
                        self._state['revision'] += 1
                        log.exception('Failed to persist delivery outcome')
                self._activity('传输失败：' + job['name'], 'error')
            finally:
                with self._lock:
                    job.pop('dispatching', None)
                    self._trim_job_history()
                    self._state['revision'] += 1
                self._update(busy='')
                self._io_lock.release()
                self._connection_lock.release()
                if job['state'] in ('done', 'error'):
                    with self._lock:
                        self._signatures.discard((job['target'], job['signature']))
            if job['state'] == 'done' and self._client and self._client.connected and job['target'] == self._client.printer_ip:
                try:
                    self.refresh_files()
                except SDCPError:
                    pass

    @contextmanager
    def _transfer_client(self, job):
        current = self._client
        if current and current.connected and current.printer_ip == job['target']:
            yield self._current(current)
            return
        with self._lock:
            record = next((p for p in self._settings.printers if p['ip'] == job['target']), None)
        if not record:
            raise SDCPError('目标打印机已移除，请重新选择设备')
        client, suspended = None, False
        self._background_transfer = True
        try:
            self._update(busy='target', transfer=dict(progress=0, label='连接目标打印机'))
            # V1 uses one fixed local MQTT listener. Reuse that port sequentially;
            # V3 target connections need no extra listeners or firewall changes.
            if (record['protocol'].upper().startswith('V1.') and current
                    and protocol_family(current.info) == 'sdcp-v1'):
                suspended = True
                with self._lock:
                    self._link_epoch = secrets.token_hex(12)
                    self._entries.clear()
                    self._preview_cache.clear()
                    self._update(connection='reconnecting', status={}, files=[], files_state='idle',
                                 files_error='', status_error='后台传输期间暂时让出设备连接')
                current.disconnect()
            def progress(value, label):
                with self._lock:
                    self._update(transfer=dict(self._state['transfer'], progress=round(value * 100), label=label))
            def metrics(value):
                with self._lock:
                    self._update(transfer=dict(self._state['transfer'], **value))
            try:
                client = create_printer_client(job['target'], local_ip_for(job['target']),
                           model_hint=record.get('model_hint', ''), on_transfer=progress, on_transfer_metrics=metrics)
                client.connect()
                if protocol_family(client.info) == 'sdcp-v3':
                    client.request_attributes()
            except Exception as exc:
                raise _TargetUnavailable('目标打印机暂时无法连接') from exc
            yield client
        finally:
            if client:
                try:
                    client.disconnect()
                except Exception:
                    log.exception('Transfer target disconnect failed')
            if suspended and current is self._client and not self._stop.is_set():
                try:
                    current.connect()
                    self._update(connection='online', status=current.request_status(), status_error='')
                    self.refresh_files()
                except Exception:
                    self._update(connection='reconnecting', status={}, status_error='正在恢复查看设备的连接')
            self._background_transfer = False

    def _send_job(self, client, job):
        if not client.connected or self._stop.is_set():
            raise _TargetUnavailable('目标打印机暂时离线')
        if job.get('target_board') and job['target_board'] != client.info.mainboard_id:
            raise SDCPError('此 IP 的打印机身份已变化，未发送切片，请重新选择设备')
        if job['path'].suffix.lower() not in supported_file_extensions(client.info):
            raise SDCPError('目标打印机当前不支持此切片格式，未发送')
        if _upload_only(client):
            if job['automatic']:
                raise SDCPError('此旧协议仅支持手动上传，自动任务未发送')
        else:
            try:
                if not is_printer_idle(client.request_status(), client.info):
                    return False
            except SDCPError:
                return False
        info = job['path'].stat()
        if job['signature'] != (str(job['path']), info.st_size, info.st_mtime_ns, info.st_ctime_ns):
            raise ValueError('排队期间文件已变化，请完成切片后重新上传')
        with self._lock:
            if job['state'] != 'queued' or not self._job_enabled(job):
                return False
            if not client.connected or self._stop.is_set():
                raise _TargetUnavailable('连接已变化')
            self._save_job(job, state='sending', label='正在传输')
        self._update(busy='upload', transfer=dict(progress=0, label='准备传输', bytes_sent=0,
                     total_bytes=job['size'], speed_bps=0, target_ip=job['target'], target_model=job['target_model']))
        client.upload_file(job['path'])
        with self._lock:
            self._save_job(job, state='done', label='传输完成')
        self._activity(f'传输完成 → {job["target_model"]} ({job["target"]})：{job["name"]}')
        return True

    def _status_loop(self):
        while not self._stop.wait(4):
            with self._camera_lock:
                if self._camera_stream and (self._camera_client is not self._client
                        or not self._camera_client.connected or self._camera_epoch != self._link_epoch):
                    self.stop_camera()
            if self._background_transfer:
                continue
            client = self._client
            if client and _upload_only(client):
                continue  # This protocol has no established status query; never invent idle.
            if client and client.connected:
                link_epoch = self._link_epoch
                try:
                    if self._state['connection'] == 'reconnecting' and protocol_family(client.info) == 'sdcp-v3':
                        client.request_attributes()
                    status = client.request_status()
                    with self._lock:
                        if (self._background_transfer or client is not self._client
                                or link_epoch != self._link_epoch or not client.connected):
                            continue
                        recovered = self._state['connection'] == 'reconnecting'
                        self._update(connection='online', status=status, status_error='',
                                     file_types=list(supported_file_extensions(client.info)))
                    if recovered:
                        log.info('Printer connection recovered; reloading file list')
                        self._activity('打印机连接已恢复')
                        self.refresh_files()
                except Exception:
                    with self._lock:
                        if client is self._client and link_epoch == self._link_epoch:
                            self._update(status={}, status_error='状态暂未更新，正在重试')

    def close(self):
        if not self._io_lock.acquire(blocking=False):
            return False
        try:
            self._stop.set()
            self.stop_camera()
            with self._lock:
                self._epoch = secrets.token_hex(12)
            with self._monitor_lock:
                if self._watcher:
                    self._watcher.stop()
                for watcher in self._rule_watchers.values():
                    watcher.stop()
                self._rule_watchers.clear()
            if self._client:
                self._client.disconnect()
            with self._lock:
                self._journal.close()
            return True
        finally:
            self._io_lock.release()
