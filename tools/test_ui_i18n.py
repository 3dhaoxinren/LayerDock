"""Offline browser acceptance with the real bridge; no printer network traffic."""
import json
import re
import tempfile
import threading
from pathlib import Path
from unittest.mock import Mock, patch

from playwright.sync_api import sync_playwright
from marsdesk.config import AppSettings, SettingsStore
from marsdesk.service import DeskService
from marsdesk.sdcp import PrinterInfo
from marsdesk.webapp import DesktopBridge, build_html
from marsdesk.updates import REPOSITORY_URL


def main():
    output=Path('diagnostics/i18n-acceptance');output.mkdir(parents=True,exist_ok=True)
    errors=[]
    with tempfile.TemporaryDirectory() as temp:
        store=SettingsStore(Path(temp)/'settings.json')
        service=DeskService(start_workers=False,settings_store=store,profiles=Mock())
        info=PrinterInfo('192.0.2.21','demo','sample-board','V3.0.0',
            dict(MachineName='Saturn 4 Ultra 16K',Capabilities=['FILE_TRANSFER','PRINT_CONTROL','VIDEO_STREAM'],
                 CameraStatus=1,SupportFileType=['goo','ctb']),{})
        client=Mock(info=info,printer_ip=info.printer_ip,connected=True)
        service._client=client
        service._save_printer(service._printer_record(info))
        filename='大肥鱼 <img src=x onerror=alert(1)>.goo'
        service._update(connection='online',ip=info.printer_ip,model='Saturn 4 Ultra 16K',
            firmware='Demo',protocol='V3.0.0',file_types=['.goo','.ctb'],
            files_state='ready',files_revision=1,
            status={'CurrentStatus':[0]},
            files=[dict(id='sample',name=filename,size=123456,source='内置存储',
                        can_preview=False,can_manage=False,can_delete=False,can_print=False)],
            activity=[dict(id='a',kind='info',time='12:34:56',message='已连接 测试打印机')])
        bridge=DesktopBridge(service);bridge._window=Mock()
        service._updater._fetch=lambda:dict(tag_name='v0.5.0',draft=False,prerelease=False,
            html_url=REPOSITORY_URL+'/releases/tag/v0.5.0')
        html=output/'ui.html';html.write_text(build_html(),'utf8')
        try:
            with sync_playwright() as p:
                browser=p.chromium.launch(channel='msedge',headless=True)
                context=browser.new_context(viewport={'width':1440,'height':1000})
                context.expose_function('dispatch',bridge.dispatch)
                context.add_init_script('window.pywebview={api:{dispatch:(c,p)=>window.dispatch(c,p||{})}}')
                page=context.new_page();page.on('pageerror',lambda e:errors.append(str(e)))
                page.goto(html.resolve().as_uri())
                page.wait_for_function('document.querySelector("#overview-model").textContent.includes("Saturn")')
                page.locator('#app-settings-open').click()
                page.locator('#app-language').select_option('en')
                page.wait_for_function('document.documentElement.lang==="en"')
                page.wait_for_function('document.querySelector("#breadcrumb").textContent==="Devices"')
                page.locator('#check-update').click()
                page.wait_for_function('document.querySelector("#update-status").textContent.includes("0.5.0")')
                page.locator('#check-on-startup').uncheck()
                page.wait_for_function('!document.querySelector("#check-on-startup").checked')
                for theme in ('light','dark'):
                    service.set_theme(theme)
                    page.wait_for_function('(t)=>document.documentElement.dataset.theme===t',arg=theme)
                    page.screenshot(path=str(output/f'settings-{theme}.png'))
                assert store.load().language=='en'
                page.locator('[data-close="app-settings-dialog"]').click()
                for name in ('device','files','automation','activity'):
                    page.locator(f'.nav-item[data-page={name}]').click()
                    for width in (1440,960,360):
                        page.set_viewport_size({'width':width,'height':1000})
                        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'),(name,width)
                    page.set_viewport_size({'width':1440,'height':1000})
                    page.screenshot(path=str(output/f'{name}-en.png'))
                    text=page.locator(f'#page-{name}').inner_text()
                    text=text.replace(filename,'').replace('测试打印机','')
                    assert not re.search('[\u4e00-\u9fff]',text),(name,text)
                page.locator('.nav-item[data-page=files]').click()
                assert filename in page.locator('#file-rows').inner_text()
                assert page.locator('#file-rows img').count()==0
                assert 'Internal storage' in page.locator('#file-rows').inner_text()
                page.locator('#file-search').fill('大肥鱼')
                page.locator('#app-settings-open').click()
                page.locator('#app-language').select_option('zh-CN')
                page.wait_for_function('document.documentElement.lang==="zh-CN"')
                page.locator('[data-close="app-settings-dialog"]').click()
                assert page.locator('#file-search').input_value()=='大肥鱼'
                assert filename in page.locator('#file-rows').inner_text()
                page.wait_for_function('document.querySelector("#breadcrumb").textContent==="切片文件"')
                assert not errors,errors
                browser.close()
        finally:
            service.close()
    print('PASS: en/zh switch, preferences persistence, GitHub update state, unmodified escaped Unicode filenames, all four pages at 1440/960/360, light/dark settings, no printer traffic')


if __name__=='__main__':main()
