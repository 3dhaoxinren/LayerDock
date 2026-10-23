import json
import threading
import unittest
from urllib.error import HTTPError, URLError
from unittest.mock import Mock, patch

from marsdesk import __version__
from marsdesk.updates import (UpdateChecker, parse_release, stable_version, fetch_latest,
                              REPOSITORY_URL, MAX_RESPONSE, _NoRedirect)


def release(tag='v0.4.0', **extra):
    return dict(tag_name=tag, draft=False, prerelease=False,
                html_url=REPOSITORY_URL + '/releases/tag/' + tag, **extra)


class ReleaseTests(unittest.TestCase):
    def test_versions_are_numeric_and_stable(self):
        self.assertEqual(stable_version('v1.10.2'), (1, 10, 2))
        self.assertEqual(parse_release(release('v0.10.0'))['status'], 'available')
        self.assertEqual(parse_release(release())['status'], 'current')
        self.assertEqual(parse_release(release('v0.3.0'))['status'], 'current')
        for value in ('v01.0.0', 'v0.4.1-rc1', '1.0', '../0.4.1', '0.4.1?x', None, 123, '1.0.9999999'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                stable_version(value)

    def test_only_stable_release_with_exact_repository_url(self):
        for field, value in [('draft', True), ('prerelease', True), ('draft', None),
                             ('html_url','http://github.com/3dhaoxinren/LayerDock/releases/tag/v0.4.0'),
                             ('html_url','https://github.com.evil.invalid/3dhaoxinren/LayerDock/releases/tag/v0.4.0'),
                             ('html_url',REPOSITORY_URL+'/releases/tag/v0.4.0?redirect=evil')]:
            data=release();data[field]=value
            with self.subTest(field=field,value=value),self.assertRaises(ValueError):
                parse_release(data)
        for value in ([],None,{},'oops'):
            with self.assertRaises(ValueError):parse_release(value)

    def test_fetch_is_bounded_and_unauthenticated(self):
        response=Mock();response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
        response.read.return_value=json.dumps(release()).encode()
        opener=Mock();opener.open.return_value=response
        with patch('marsdesk.updates.build_opener',return_value=opener):
            self.assertEqual(fetch_latest()['tag_name'],'v'+__version__)
            request=opener.open.call_args.args[0]
            self.assertEqual(opener.open.call_args.kwargs['timeout'],8)
            self.assertFalse(any('authorization'==key.lower() for key in request.headers))
            response.read.assert_called_once_with(MAX_RESPONSE+1)
            response.read.return_value=b'X'*(MAX_RESPONSE+1)
            with self.assertRaises(ValueError):fetch_latest()
        self.assertIsNone(_NoRedirect().redirect_request(None,None,302,'',{},'https://evil.invalid'))

    def test_worker_single_flight_and_callback(self):
        gate,done=threading.Event(),threading.Event()
        fetch=Mock(side_effect=lambda:(gate.wait(2),release('v0.5.0'))[1])
        states=[]
        def callback(value):
            states.append(value)
            if value['status']!='checking':done.set()
        updater=UpdateChecker(callback,fetch)
        self.assertEqual(updater.check()['status'],'checking')
        updater.check();gate.set();self.assertTrue(done.wait(3))
        self.assertEqual(states[-1]['status'],'available')
        updater.check();self.assertEqual(fetch.call_count,1)

    def test_errors_are_actionable_without_raw_secrets(self):
        cases=[(HTTPError('x',404,'',{},None),'no_release'),
               (HTTPError('x',429,'',{},None),'rate_limit'),
               (HTTPError('x',503,'',{},None),'network'),
               (URLError('private proxy details'),'network'),(TimeoutError(),'network'),
               (ValueError('bad json'),'invalid')]
        for error,code in cases:
            with self.subTest(code=code):
                updater=UpdateChecker(lambda _:None,Mock(side_effect=error))
                updater._run()
                self.assertEqual(updater.state['error'],code)
                self.assertEqual(updater.state['status'],'error')
