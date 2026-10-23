"""Pool assignment, crash boundaries and restart dedupe with fake device I/O."""
import tempfile
import json
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from marsdesk.config import AppSettings, SettingsStore
from marsdesk.service import DeskService
from marsdesk.sdcp import PrinterInfo, SDCPError


def device(ip, board, model='Mars 5 Ultra', version='V3.0.0', types=None):
    return PrinterInfo(ip, board, board, version,
                       dict(MachineName=model, SupportFileType=types or ['goo', 'ctb'],
                            Capabilities=['FILE_TRANSFER', 'PRINT_CONTROL']), {})


def client(info, status=None):
    result = Mock(info=info, printer_ip=info.printer_ip, connected=True)
    result.connect.return_value = info
    result.request_status.return_value = status if status is not None else {'CurrentStatus':0}
    result.list_files.return_value = []
    return result


class PoolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.output = self.folder / 'slices'; self.output.mkdir()
        self.a = device('192.168.20.31', 'a')
        self.b = device('192.168.20.32', 'b')
        self.store = SettingsStore(self.folder / 'settings.json')
        self.service = DeskService(start_workers=False, settings_store=self.store, profiles=Mock())
        for info in (self.a, self.b):
            self.service._save_printer(self.service._printer_record(info))
        self.watcher = patch('marsdesk.service.GooFolderWatcher')
        self.watcher_mock = self.watcher.start()
        self.rule = self.service.save_monitor_rule(str(self.output), '', True, True, True,
                       mode='pool', target_ips=[self.a.printer_ip, self.b.printer_ip])
        self.clients = {self.a.printer_ip:client(self.a), self.b.printer_ip:client(self.b)}

    def tearDown(self):
        self.service.close()
        self.service._journal.close()
        self.watcher.stop()
        self.temp.cleanup()

    def add(self, name='slice.goo'):
        file = self.output / name
        file.write_bytes(b'valid-slice-fixture')
        self.assertTrue(self.service.enqueue_pool(file, self.rule))
        return file

    def loop(self, count=1):
        with patch.object(self.service._stop, 'wait', side_effect=[False]*count+[True]), \
             patch('marsdesk.service.create_printer_client', side_effect=lambda ip,*a,**kw:self.clients[ip]), \
             patch('marsdesk.service.local_ip_for', return_value='192.168.20.206'):
            self.service._upload_loop()

    def restart(self):
        self.service.close(); self.service._journal.close()
        self.service = DeskService(start_workers=False, settings_store=self.store, profiles=Mock())

    def enable(self):
        self.service.save_monitor_rule(str(self.output), '', True, True, True, self.rule,
            mode='pool', target_ips=[self.a.printer_ip,self.b.printer_ip])

    def test_multiple_files_balance_even_if_first_always_idle(self):
        for i in range(6): self.add(f'job-{i}.goo')
        self.loop(6)
        self.assertEqual([j['target_board'] for j in self.service._jobs], ['a','b','a','b','a','b'])
        self.assertTrue(all(j['state']=='done' for j in self.service._jobs))
        for c in self.clients.values():
            self.assertEqual(c.upload_file.call_count, 3)
            c.start_print.assert_not_called()

    def test_pending_manual_assignments_influence_balance(self):
        self.add('auto.goo'); self.add('pin1.goo'); self.add('pin2.goo')
        for job in self.service._jobs[1:]: self.service.assign_job(job['id'], self.a.printer_ip)
        self.loop()
        self.assertEqual(self.service._jobs[0]['target_board'], 'b')

    def test_busy_offline_unknown_wait_without_upload_then_recover(self):
        self.add()
        self.clients[self.a.printer_ip].connect.side_effect = SDCPError('offline')
        self.clients[self.b.printer_ip].request_status.return_value = {}
        self.loop()
        self.assertEqual(self.service._jobs[0]['state'], 'queued')
        for c in self.clients.values(): c.upload_file.assert_not_called()
        self.clients[self.b.printer_ip].request_status.return_value = {'CurrentStatus':0}
        self.service._pool_unavailable.clear(); self.service._jobs[0]['retry_after']=0
        self.loop()
        self.assertEqual(self.service._jobs[0]['target_board'], 'b')

    def test_busy_first_skipped_and_all_busy_wait(self):
        self.add()
        for c in self.clients.values(): c.request_status.return_value={'CurrentStatus':1}
        self.loop()
        self.assertEqual(self.service._jobs[0]['state'], 'queued')
        self.clients[self.b.printer_ip].request_status.return_value={'CurrentStatus':0}
        self.service._pool_unavailable.clear(); self.service._jobs[0]['retry_after']=0
        self.loop()
        self.assertEqual(self.service._jobs[0]['target_board'], 'b')

    def test_manual_pin_never_falls_back_and_can_be_cleared(self):
        self.add(); job=self.service._jobs[0]
        self.service.assign_job(job['id'], self.b.printer_ip)
        self.clients[self.b.printer_ip].request_status.return_value={}
        self.loop()
        self.clients[self.a.printer_ip].upload_file.assert_not_called()
        self.assertEqual(job['state'], 'queued')
        self.service.assign_job(job['id'], '')
        self.loop()
        self.assertEqual(job['target_board'], 'a')

    def test_identity_model_format_mismatch_never_sends(self):
        self.add()
        self.clients[self.a.printer_ip].info=device(self.a.printer_ip, 'replacement')
        self.clients[self.b.printer_ip].info=device(self.b.printer_ip, 'b', model='Saturn 4 Ultra')
        self.loop()
        for c in self.clients.values(): c.upload_file.assert_not_called()
        self.assertEqual(self.service._jobs[0]['state'], 'queued')

    def test_same_candidate_only_once_after_rescan_and_restart(self):
        file=self.add()
        self.assertFalse(self.service.enqueue_pool(file, self.rule))
        self.loop()
        self.restart(); self.enable()
        self.assertFalse(self.service.enqueue_pool(file, self.rule))
        self.loop()
        self.assertEqual(sum(c.upload_file.call_count for c in self.clients.values()),1)

    def test_pending_survives_restart_but_rules_stay_paused(self):
        self.add(); self.restart()
        self.assertFalse(self.service._job_enabled(self.service._jobs[0]))
        self.loop()
        self.enable(); self.loop()
        self.assertEqual(self.service._jobs[0]['state'],'done')

    def test_upload_exception_is_uncertain_keeps_target_and_never_falls_back(self):
        file=self.add()
        self.clients[self.a.printer_ip].upload_file.side_effect=SDCPError('connection lost')
        self.loop(2)
        self.assertEqual(self.service._jobs[0]['state'],'uncertain')
        self.assertEqual(self.service._jobs[0]['target_board'],'a')
        self.clients[self.b.printer_ip].upload_file.assert_not_called()
        self.restart(); self.enable(); self.loop()
        self.assertFalse(self.service.enqueue_pool(file,self.rule))
        self.assertEqual(self.clients[self.a.printer_ip].upload_file.call_count,1)
        self.service.resolve_job(self.service._jobs[0]['id'],False)
        self.assertFalse(self.service.enqueue_pool(file,self.rule))

    def test_crash_after_sending_intent_becomes_uncertain(self):
        self.add(); job=self.service._jobs[0]
        self.service.assign_job(job['id'],self.a.printer_ip)
        self.service._save_job(job,state='sending')
        self.restart()
        self.assertEqual(self.service._jobs[0]['state'],'uncertain')
        self.assertEqual(self.service._jobs[0]['target_board'],'a')

    def test_journal_failure_before_upload_prevents_side_effect(self):
        self.add()
        with patch.object(self.service._journal,'update',side_effect=OSError('disk full')):
            self.loop()
        for c in self.clients.values(): c.upload_file.assert_not_called()

    def test_cancel_is_durable_and_rule_change_cannot_orphan_jobs(self):
        file=self.add(); job=self.service._jobs[0]
        with self.assertRaises(ValueError): self.service.remove_monitor_rule(self.rule)
        with self.assertRaises(ValueError):
            self.service.save_monitor_rule(str(self.output),self.a.printer_ip,True,True,True,self.rule)
        self.service.cancel_job(job['id'])
        self.restart(); self.enable()
        self.assertFalse(self.service.enqueue_pool(file,self.rule))

    def test_file_change_does_not_send_old_job(self):
        file=self.add(); file.write_bytes(b'changed-after-queue')
        self.loop()
        for c in self.clients.values(): c.upload_file.assert_not_called()
        self.assertEqual(self.service._jobs[0]['state'],'error')

    def test_file_changed_between_stability_observation_and_enqueue_waits(self):
        file=self.output/'changing.goo';file.write_bytes(b'old')
        stat=file.stat();observed=(stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns)
        file.write_bytes(b'new-but-not-yet-stable')
        with self.assertRaises(ValueError):self.service.enqueue_pool(file,self.rule,observed)
        self.assertFalse(self.service._jobs)

    def test_pool_validation_and_directory_overlap(self):
        different=device('192.168.20.33','c',model='Saturn 4 Ultra')
        self.service._save_printer(self.service._printer_record(different))
        with self.assertRaises(ValueError):
            self.service.save_monitor_rule(str(self.output),'',True,True,True,
                mode='pool',target_ips=[self.a.printer_ip,different.printer_ip])
        with self.assertRaises(ValueError):
            self.service.save_monitor_rule(str(self.output),self.b.printer_ip,True,True,True)
        with self.assertRaises(ValueError):
            self.service.save_monitor_rule(str(self.output),'',True,True,True,
                mode='pool',target_ips=[self.a.printer_ip,self.a.printer_ip])

    def test_completed_print_state_is_eligible(self):
        self.add()
        self.clients[self.a.printer_ip].request_status.return_value={'CurrentStatus':1,'PrintInfo':{'Status':9}}
        self.loop()
        self.assertEqual(self.service._jobs[0]['target_board'],'a')

    def test_cannot_change_target_during_check_or_after_upload(self):
        self.add(); job=self.service._jobs[0]
        job['dispatching']=True
        with self.assertRaises(ValueError):self.service.assign_job(job['id'],self.b.printer_ip)
        job.pop('dispatching');self.loop()
        with self.assertRaises(ValueError):self.service.assign_job(job['id'],self.b.printer_ip)

    def test_committed_sending_intent_exists_before_upload(self):
        self.add()
        def on_upload(path):
            with sqlite3.connect(self.folder/'dispatch.sqlite3') as db:
                state,payload=db.execute('SELECT state,payload FROM deliveries').fetchone()
            db.close()
            self.assertEqual(state,'sending')
            self.assertEqual(json.loads(payload)['target_board'],'a')
        self.clients[self.a.printer_ip].upload_file.side_effect=on_upload
        self.loop()

    def test_pause_during_probe_stops_before_upload(self):
        self.add()
        def during_status():
            self.service._rules[self.rule]['enabled']=False
            return {'CurrentStatus':0}
        self.clients[self.a.printer_ip].request_status.side_effect=during_status
        self.loop()
        for c in self.clients.values(): c.upload_file.assert_not_called()
        self.assertEqual(self.service._jobs[0]['state'],'queued')

    def test_nonoverlapping_formats_and_duplicate_board_are_rejected(self):
        different=device('192.168.20.34','other',types=['prz'])
        same_board=device('192.168.20.35','a')
        for info in (different,same_board):
            self.service._save_printer(self.service._printer_record(info))
            with self.assertRaises(ValueError):
                self.service._pool_members([self.a.printer_ip,info.printer_ip])

    def test_success_reply_persistence_failure_keeps_unknown_result(self):
        self.add()
        original=self.service._journal.update
        def fail_done(job):
            if job['state']=='done': raise OSError('disk full after acknowledgement')
            return original(job)
        with patch.object(self.service._journal,'update',side_effect=fail_done):self.loop()
        self.assertEqual(self.service._jobs[0]['state'],'uncertain')
        self.restart(); self.enable(); self.loop()
        self.assertEqual(self.clients[self.a.printer_ip].upload_file.call_count,1)
        self.clients[self.b.printer_ip].upload_file.assert_not_called()


if __name__ == '__main__': unittest.main()
