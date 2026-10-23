"""Pool validation, durable job transitions and serial dispatch. No print commands."""
from __future__ import annotations

import copy
import os
import secrets
import time
from pathlib import Path

from .dispatch_store import delivery_key, model_key
from .sdcp import SDCPError, is_printer_idle, supported_file_extensions, validate_slice_filename


class PoolDispatchMixin:
    def _trim_job_history(self):
        history = [j for j in self._jobs if j['state'] in ('done', 'error', 'cancelled')]
        expired = {j['id'] for j in history[:-99]}
        if expired:
            self._jobs[:] = [j for j in self._jobs if j['id'] not in expired]

    def _job_snapshot(self, job):
        result = {k: copy.deepcopy(v) for k, v in job.items()
                  if k not in ('path', 'signature', 'target', 'dedupe_key', 'scope', 'retry_after')}
        if job['state'] == 'queued' and not self._job_enabled(job):
            result['label'] = '规则已暂停或变化，等待启用原绑定'
        return result

    def _save_job(self, job, **changes):
        """Caller holds service lock. Commit before exposing the transition."""
        updated = dict(job, **changes)
        if job.get('dedupe_key'):
            self._journal.update(updated)
        job.update(changes)
        self._state['revision'] += 1

    def _pool_members(self, target_ips):
        if (not isinstance(target_ips, list) or not 2 <= len(target_ips) <= 16
                or any(not isinstance(ip, str) for ip in target_ips)
                or len(set(target_ips)) != len(target_ips)):
            raise ValueError('机器池请选择 2–16 台不同的同型号设备')
        members = []
        for ip in target_ips:
            row = next((p for p in self._settings.printers if p['ip'] == ip), None)
            if (not row or not row.get('supported') or not row.get('board_id')
                    or not row.get('file_types') or not row.get('protocol', '').upper().startswith(('V1.', 'V3.'))):
                raise ValueError('机器池仅支持已确认身份和格式、可查询状态的 SDCP 设备')
            members.append(dict(row))
        keys = {model_key(m['model']) for m in members}
        if len(keys) != 1 or not next(iter(keys)) or len({m['board_id'] for m in members}) != len(members):
            raise ValueError('请选择相同型号且主板 ID 不同的打印机')
        extensions = set(members[0]['file_types'])
        for member in members[1:]:
            extensions.intersection_update(member['file_types'])
        if not extensions:
            raise ValueError('这些设备没有共同支持的切片格式')
        return members, tuple(sorted(extensions))

    def enqueue_pool(self, path, rule_id, expected_signature=None):
        path = Path(path).expanduser().resolve(strict=True)
        stat = path.stat()
        if expected_signature is not None and expected_signature != (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns):
            raise ValueError('目录文件刚发生变化，等待下一次稳定扫描')
        validate_slice_filename(path.name)
        with self._lock:
            rule = self._rules.get(rule_id)
            if (not rule or rule.get('mode') != 'pool' or not rule['enabled']
                    or not rule['automatic'] or self._stop.is_set()
                    or os.path.normcase(rule['folder']) != os.path.normcase(str(path.parent))):
                raise ValueError('机器池目录绑定已变化，未加入队列')
            members, extensions = self._pool_members([m['ip'] for m in rule['members']])
            if any(a['board_id'] != b['board_id'] for a, b in zip(members, rule['members'])):
                raise ValueError('机器池成员身份已变化，请重新确认绑定')
            if not path.is_file() or stat.st_size <= 0 or path.suffix.lower() not in extensions:
                raise ValueError('切片为空或不兼容此机器池')
            if sum(j['state'] in ('queued', 'sending', 'uncertain') for j in self._jobs) >= 1000:
                raise ValueError('待处理任务已达 1000 条，请处理后重新启用目录')
            signature = (str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            scope = 'pool:' + os.path.normcase(str(path.parent))
            job = dict(id=secrets.token_hex(10), name=path.name, size=stat.st_size,
                       state='queued', label='等待机器池空闲设备', automatic=True,
                       path=path, signature=signature, target='', target_ip='', target_board='',
                       target_model=members[0]['model'], rule_id=rule_id, retry_after=0,
                       mode='pool', members=copy.deepcopy(rule['members']), pinned_target='',
                       scope=scope, dedupe_key=delivery_key(scope, (os.path.normcase(str(path)), *signature[1:])))
            if not self._journal.insert(job):
                return False
            self._trim_job_history()
            self._jobs.append(job)
            self._state['revision'] += 1
            return True

    def assign_job(self, ident, target_ip):
        with self._lock:
            job = next((j for j in self._jobs if j['id'] == ident), None)
            if self._stop.is_set():
                raise SDCPError('程序正在关闭')
            if not job or job['state'] != 'queued' or job.get('dispatching'):
                raise ValueError('仅能在检查/发送开始前指定目标')
            if job.get('mode') != 'pool':
                raise ValueError('固定设备任务保留原目标；请使用机器池任务指定目标')
            member = next((m for m in job['members'] if m['ip'] == target_ip), None)
            if target_ip and not member:
                raise ValueError('只能选择此任务所属机器池中的设备')
            member = member or dict(ip='', board_id='', model=job['members'][0]['model'])
            self._save_job(job, pinned_target=target_ip, target=target_ip, target_ip=target_ip,
                           target_board=member['board_id'], target_model=member['model'], retry_after=0,
                           label='等待指定设备空闲' if target_ip else '等待机器池空闲设备')
        return True

    def resolve_job(self, ident, delivered):
        if type(delivered) is not bool:
            raise ValueError('无效的确认结果')
        with self._lock:
            if self._stop.is_set():
                raise SDCPError('程序正在关闭')
            job = next((j for j in self._jobs if j['id'] == ident), None)
            if not job or job['state'] != 'uncertain':
                raise ValueError('任务已变化，请刷新后重试')
            self._save_job(job, state='done' if delivered else 'cancelled',
                           label='已人工确认送达' if delivered else '已结束；需要重发请手动上传')
        return True

    def _pool_order(self, job):
        members = job['members']
        if job.get('pinned_target'):
            return [m for m in members if m['ip'] == job['pinned_target']]
        counts = self._journal.allocation_counts(job['scope'])
        def rank(member):
            pending = sum(j is not job and j.get('target_board') == member['board_id']
                          and j['state'] in ('queued', 'sending', 'uncertain') for j in self._jobs)
            return pending, counts.get(member['board_id'], 0), members.index(member)
        return sorted(members, key=rank)

    def _dispatch_pool(self, job):
        """Reuse serial transfer context and validate fresh idle status before claiming."""
        with self._lock:
            ordered = self._pool_order(job)
        outcomes = []
        for member in ordered:
            with self._lock:
                if self._stop.is_set() or job['state'] != 'queued' or not self._job_enabled(job):
                    return False
            cache_key = (member['ip'], member['board_id'])
            cached = self._pool_unavailable.get(cache_key)
            if cached and cached[0] > time.monotonic():
                outcomes.append(f'{member["ip"]}：{cached[1]}')
                continue
            probe = dict(job, target=member['ip'], target_ip=member['ip'],
                         target_board=member['board_id'], target_model=member['model'])
            try:
                with self._transfer_client(probe) as client:
                    if client.info.mainboard_id != member['board_id']:
                        raise SDCPError('设备身份不符')
                    if model_key(client.info.attributes.get('MachineName')) != model_key(member['model']):
                        raise SDCPError('设备型号不符')
                    if job['path'].suffix.lower() not in supported_file_extensions(client.info):
                        raise SDCPError('格式不兼容')
                    if not is_printer_idle(client.request_status(), client.info):
                        raise SDCPError('忙碌或状态未知')
                    with self._lock:
                        if job['state'] != 'queued' or not self._job_enabled(job):
                            return False
                        self._save_job(job, target=member['ip'], target_ip=member['ip'],
                                       target_board=member['board_id'], target_model=member['model'],
                                       label='已分配，准备发送')
                    if self._send_job(client, job):
                        return True
                    raise SDCPError('忙碌或状态未知')
            except Exception as exc:
                if job['state'] != 'queued' or not isinstance(exc, SDCPError):
                    raise
                reason = str(exc)[:100]
                self._pool_unavailable[cache_key] = (time.monotonic() + 10, reason)
                outcomes.append(f'{member["ip"]}：{reason}')
        with self._lock:
            changes = dict(retry_after=time.monotonic() + 10,
                           label='等待可用设备 · ' + '；'.join(outcomes)[:300])
            if not job.get('pinned_target'):
                changes.update(target='', target_ip='', target_board='')
            self._save_job(job, **changes)
        return False
