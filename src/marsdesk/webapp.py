"""Packaged WebView2 shell. No browser-facing HTTP control service."""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import json
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import app_data_dir
from .service import DeskService
from .i18n import translate, present
from .updates import RELEASES_URL, REPOSITORY_URL
from . import __version__


class DesktopBridge:
    def __init__(self, service):
        self._service = service
        self._window = None

    def dispatch(self, command, payload=None):
        """Small explicit command surface; credentials never appear in snapshots."""
        data = payload if isinstance(payload, dict) else {}
        service = self._service
        language = service._settings.language
        def confirm(title, message):
            return self._window.create_confirmation_dialog(translate(title, language), translate(message, language))
        try:
            if command == 'snapshot':
                result = service.snapshot(since_revision=data.get('revision'),
                                          model_image_revision=data.get('model_image_revision'))
            elif command == 'theme':
                result = service.set_theme(data.get('theme'))
            elif command == 'preferences':
                result = service.preferences(data.get('language'), data.get('check_updates'))
                if self._window:
                    self._window.set_title('LayerDock' if service._settings.language == 'en' else '层序 · LayerDock')
            elif command == 'check_updates':
                result = service._updater.check()
            elif command == 'open_release':
                import webbrowser
                result = webbrowser.open(RELEASES_URL)
            elif command == 'open_repository':
                import webbrowser
                result = webbrowser.open(REPOSITORY_URL)
            elif command == 'discover':
                result = service.discover()
            elif command == 'add_printers':
                result = service.add_discovered(data.get('ips'))
            elif command == 'remove_printer':
                result = service.remove_printer(str(data.get('ip', '')))
            elif command == 'printer_image':
                result = service.printer_image(str(data.get('ip', '')))
            elif command == 'connect':
                result = service.connect(str(data.get('ip', '')).strip(), str(data.get('model_hint', '')))
            elif command == 'disconnect':
                result = service.disconnect()
            elif command == 'files':
                result = service.refresh_files()
            elif command == 'preview':
                result = service.preview(str(data.get('id', '')))
            elif command == 'camera_start':
                result = service.start_camera()
            elif command == 'camera_stop':
                result = service.stop_camera()
            elif command == 'camera_frame':
                result = service.camera_snapshot(data.get('revision'))
            elif command == 'history':
                result = service.refresh_history()
            elif command == 'device_control':
                client, link_epoch = service._require_client(), service._link_epoch
                action, value = str(data.get('action', '')), data.get('value')
                if action == 'rename':
                    label = '修改设备名称'
                    message = f'将 {client.printer_ip} 的设备名称改为“{str(value)[:32]}”？'
                elif action == 'timelapse' and type(value) is bool:
                    label = '延时摄影设置'
                    message = f'对 {client.printer_ip} ' + ('开启' if value else '关闭') + '打印延时摄影？'
                else:
                    raise ValueError('不支持的设备设置')
                if action == 'timelapse' and language == 'en':
                    message = ('Enable' if value else 'Disable') + f' print timelapse on {client.printer_ip}?'
                if data.get('confirmed') is not True or not confirm(label, message):
                    return dict(ok=True, data=False)
                result = service.device_action(action, value=value, confirmed=True, expected_client=client,
                                               expected_link_epoch=link_epoch)
            elif command == 'rename':
                result = service.change_file(str(data.get('id', '')), name=str(data.get('name', '')), confirmed=data.get('confirmed') is True)
            elif command == 'delete':
                ident = str(data.get('id', ''))
                entry = service._entry(ident)
                name = entry.get('ProtocolPath') or entry['Filename']
                if data.get('confirmed') is not True or not confirm('删除切片', f'从打印机永久删除 {name}？此操作无法撤销。'):
                    return dict(ok=True, data=False)
                result = service.change_file(ident, confirmed=True)
            elif command == 'control':
                client = service._require_client()
                link_epoch = service._link_epoch
                action = str(data.get('action', ''))
                label = {'start': '开始打印', 'pause': '暂停打印', 'resume': '继续打印', 'stop': '停止打印'}.get(action)
                if not label:
                    raise ValueError('不支持的打印操作')
                ident = str(data.get('id', ''))
                message = f'确定对 {client.printer_ip} 执行“{translate(label, language)}”？'
                if action == 'start':
                    entry = service._entry(ident)
                    name = entry.get('ProtocolPath') or entry['Filename']
                    message = f'打印机：{client.printer_ip}\n切片：{name}\n\n确认开始打印？'
                if data.get('confirmed') is not True or not confirm('打印控制', message):
                    return dict(ok=True, data=False)
                result = service.printer_action(action, ident=ident, confirmed=True, expected_client=client,
                                                expected_link_epoch=link_epoch)
            elif command == 'terminal_get':
                result = service.terminal_config()
            elif command == 'terminal_save':
                result = service.save_terminal(data.get('port'), str(data.get('username', '')), str(data.get('password', '')))
            elif command == 'monitor':
                result = service.configure_monitor(str(data.get('folder', '')), data.get('enabled'), data.get('automatic'), data.get('include_existing'))
            elif command == 'monitor_rule_save':
                result = service.save_monitor_rule(str(data.get('folder', '')), str(data.get('target_ip', '')),
                         data.get('enabled'), data.get('automatic'), data.get('include_existing'), str(data.get('id', '')),
                         mode=data.get('mode', 'single'), target_ips=data.get('target_ips',
                             [m.get('ip') for m in data.get('members', []) if isinstance(m, dict)]))
            elif command == 'monitor_rule_remove':
                result = service.remove_monitor_rule(str(data.get('id', '')))
            elif command == 'choose_folder':
                import webview
                choices = self._window.create_file_dialog(webview.FileDialog.FOLDER)
                result = str(choices[0]) if choices else None
            elif command == 'upload':
                import webview
                client = service._require_client()
                link_epoch = service._link_epoch
                if data.get('target_ip') and data['target_ip'] != client.printer_ip:
                    raise ValueError('目标设备已变化，请重新选择打印机')
                extensions = service.file_extensions()
                if not extensions:
                    raise ValueError('设备没有报告可用的切片格式')
                pattern = ';'.join('*' + suffix for suffix in extensions)
                choices = self._window.create_file_dialog(webview.FileDialog.OPEN, allow_multiple=True,
                                                         file_types=(translate(f'切片文件 ({pattern})', language),))
                result = sum(bool(service.enqueue(path, target_ip=client.printer_ip, expected_client=client,
                                                 expected_link_epoch=link_epoch)) for path in (choices or []))
            elif command == 'cancel_job':
                result = service.cancel_job(str(data.get('id', '')))
            elif command == 'assign_job':
                result = service.assign_job(str(data.get('id', '')), str(data.get('target_ip', '')))
            elif command == 'resolve_job':
                delivered = data.get('delivered')
                message = ('确认已在目标打印机看到此切片，并将任务标记为已送达？' if delivered is True
                           else '结束此待确认任务，不自动重发。若需要发送，请先核对打印机文件后手动上传。')
                result = service.resolve_job(str(data.get('id', '')), delivered) if confirm('确认传输结果', message) else False
            else:
                raise ValueError('不支持的操作')
            return dict(ok=True, data=present(result, service._settings.language))
        except Exception as exc:
            # Do not log argument values, especially terminal credentials.
            logging.getLogger(__name__).warning('WebUI command failed: %s (%s)', command, type(exc).__name__)
            return dict(ok=False, error=translate(str(exc), language))


def build_html(page='device', language='zh-CN'):
    folder = Path(__file__).with_name('web')
    html = (folder / 'index.html').read_text(encoding='utf-8')
    icon = base64.b64encode((folder / 'brand' / 'layerdock-128.png').read_bytes()).decode('ascii')
    html = html.replace('__BRAND_ICON__', 'data:image/png;base64,' + icon)
    html = html.replace('/*__STYLE__*/', (folder / 'app.css').read_text(encoding='utf-8'))
    html = html.replace('/*__SCRIPT__*/', (folder / 'i18n.js').read_text(encoding='utf-8') + '\n' +
                        (folder / 'app.js').read_text(encoding='utf-8'))
    config = dict(page=page, language='en' if language == 'en' else 'zh-CN', version=__version__,
                  translations=json.loads((folder / 'en.json').read_text(encoding='utf-8')))
    return html.replace('/*__CONFIG__*/', 'window.MARS_CONFIG=' + json.dumps(config).replace('<', '\\u003c') + ';')


@contextmanager
def _desktop_instance():
    """Keep one desktop window per Windows session; OS releases on exit."""
    if sys.platform != 'win32':
        yield True
        return
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateMutexW(None, False, 'Local\\MarsDesk.Desktop')
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    duplicate = ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS
    try:
        yield not duplicate
    finally:
        kernel.CloseHandle(handle)


def main():
    import multiprocessing
    multiprocessing.freeze_support()
    parser = argparse.ArgumentParser(description='层序 · LayerDock')
    parser.add_argument('--connect', action='store_true')
    parser.add_argument('--page', choices=['device', 'files', 'automation', 'activity'], default='device')
    parser.add_argument('--debug-port', type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    directory = app_data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s',
                        handlers=[RotatingFileHandler(directory / 'marsdesk.log', maxBytes=512000, backupCount=2, encoding='utf-8')])
    with _desktop_instance() as primary:
        if not primary:
            logging.getLogger(__name__).info('Mars Desk is already running; duplicate window skipped')
            return
        _run_window(args)


def _run_window(args):
    import webview
    webview.settings['ALLOW_DOWNLOADS'] = False
    webview.settings['ALLOW_FILE_URLS'] = False
    webview.settings['OPEN_DEVTOOLS_IN_DEBUG'] = False
    if args.debug_port:
        webview.settings['REMOTE_DEBUGGING_PORT'] = args.debug_port
    service = DeskService()
    bridge = DesktopBridge(service)
    window = webview.create_window('LayerDock' if service._settings.language == 'en' else '层序 · LayerDock',
                                   html=build_html(args.page, service._settings.language), js_api=bridge,
                                   width=1360, height=900, min_size=(960, 680), background_color='#F6F7F8',
                                   text_select=True, zoomable=True)
    bridge._window = window

    def closing():
        if not service.close():
            message = translate('正在传输或修改文件，请完成后再关闭', service._settings.language)
            window.evaluate_js('window.MarsUI.notify(' + json.dumps(message) + ', true)')
            return False
        logging.getLogger(__name__).info('Mars Desk normal window close requested')
        return True

    def started():
        logging.getLogger(__name__).info('Mars Desk WebUI started (WebView2)')
        service.startup_discovery()
        if service._settings.check_updates:
            service._updater.check()
        if args.connect:
            try:
                saved = service.snapshot()
                service.connect(saved['ip'], saved.get('model_hint', ''))
            except Exception as exc:
                service._activity(str(exc), 'error')

    window.events.closing += closing
    def visibility(value):
        try:
            if not value:
                service.stop_camera()
            window.evaluate_js('window.MarsUI?.setVisible(' + ('true' if value else 'false') + ')')
        except Exception:
            pass  # A closed/not-yet-loaded window needs no UI refresh.
    window.events.minimized += lambda: visibility(False)
    window.events.restored += lambda: visibility(True)
    webview.start(started, gui='edgechromium', debug=False, private_mode=True,
                  icon=str(Path(__file__).with_name('web') / 'brand' / 'layerdock.ico'))


if __name__ == '__main__':
    main()
