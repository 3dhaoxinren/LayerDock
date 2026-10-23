"""Camera tests use fake video and local child processes, never a printer."""
import io
import multiprocessing
import queue
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from marsdesk.camera import (CameraStream, MAX_FRAME_BYTES, _RTSPFilter, _CameraRelay,
                             _camera_worker, _offer_latest, validate_camera_url)


def _idle_worker(ip, url, output, stop, local_authority=None):
    output.put(dict(state='streaming', frame=b'jpeg', width=320, height=180))
    stop.wait(15)


def _stuck_worker(ip, url, output, stop, local_authority=None):
    output.put(dict(state='streaming', frame=b'jpeg', width=320, height=180))
    threading.Event().wait(15)


class _TestContext:
    def __init__(self, worker):
        self.real = multiprocessing.get_context('spawn')
        self.worker = worker

    def Queue(self, **kwargs):
        return self.real.Queue(**kwargs)

    def Event(self):
        return self.real.Event()

    def Process(self, *, target, **kwargs):
        return self.real.Process(target=self.worker, **kwargs)


class _LocalQueue(queue.Queue):
    def cancel_join_thread(self):
        pass


class CameraTests(unittest.TestCase):
    def make_stream(self):
        return CameraStream('192.168.20.21', 'rtsp://192.168.20.21:554/video')

    def test_only_current_printer_camera_url_is_accepted(self):
        self.assertEqual(validate_camera_url('192.168.20.21', 'rtsp://192.168.20.21/video'),
                         'rtsp://192.168.20.21:554/video')
        for url in ('http://192.168.20.21/video', 'rtsp://192.168.20.22/video',
                    'rtsp://example.com/video', 'rtsp://192.168.20.21:8554/video',
                    'rtsp://secret:password@192.168.20.21/video',
                    'rtsp://192.168.20.21/video?redirect=external',
                    'rtsp://192.168.20.21/video#fragment',
                    'rtsp://192.168.20.21/other', 'rtsp://192.168.20.21/vi\ndeo'):
            with self.subTest(url=url), self.assertRaises(ValueError) as error:
                validate_camera_url('192.168.20.21', url)
            self.assertNotIn('password', str(error.exception))
        with self.assertRaises(ValueError):
            validate_camera_url('127.0.0.1', 'rtsp://127.0.0.1/video')

    def test_slow_consumer_only_keeps_latest_frame(self):
        output = queue.Queue(maxsize=1)
        for index in range(1000):
            _offer_latest(output, {'frame': index})
        self.assertEqual(output.qsize(), 1)
        self.assertEqual(output.get_nowait(), {'frame': 999})

    def test_snapshot_omits_already_delivered_frame_and_rejects_oversize(self):
        stream = self.make_stream()
        stream._queue = _LocalQueue()
        stream._queue.put(dict(state='streaming', frame=b'jpeg', width=320, height=180))
        first = stream.snapshot()
        self.assertTrue(first['frame'].startswith('data:image/jpeg;base64,'))
        self.assertNotIn('frame', stream.snapshot(first['revision']))
        stream._queue.put(dict(state='streaming', frame=b'x' * (MAX_FRAME_BYTES + 1),
                               width=320, height=180))
        self.assertEqual(stream.snapshot()['revision'], first['revision'])
        stream._queue = None
        stream.close()
        self.assertEqual(stream.snapshot()['state'], 'stopped')
        self.assertNotIn('frame', stream.snapshot())

    def _wait_frame(self, stream):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if stream.snapshot()['state'] == 'streaming':
                return
            time.sleep(0.03)
        self.fail('fake spawned worker did not publish a frame')

    def test_spawned_decoder_is_single_and_cleaned_up(self):
        stream = self.make_stream()
        stream._context = _TestContext(_idle_worker)
        try:
            stream.start()
            process = stream._process
            child_pid = process.pid
            stream.start()
            self.assertIs(process, stream._process)
            self._wait_frame(stream)
        finally:
            stream.close()
        self.assertNotIn(child_pid, [p.pid for p in multiprocessing.active_children()])
        self.assertNotIn('frame', stream.snapshot())
        stream.close()
        with self.assertRaises(RuntimeError):
            stream.start()

    def test_stuck_decoder_can_be_closed_within_bound(self):
        stream = self.make_stream()
        stream._context = _TestContext(_stuck_worker)
        try:
            stream.start()
            self._wait_frame(stream)
            child_pid = stream._process.pid
            started = time.monotonic()
            stream.close()
            self.assertLess(time.monotonic() - started, 2)
            self.assertNotIn(child_pid, [p.pid for p in multiprocessing.active_children()])
        finally:
            stream.close()

    def test_decode_errors_do_not_expose_native_urls(self):
        output = _LocalQueue(maxsize=1)
        fake_av = SimpleNamespace(logging=SimpleNamespace(PANIC=0, set_level=Mock()),
                                  open=Mock(side_effect=RuntimeError('rtsp://user:secret@other/video')))
        relay = Mock(authority='127.0.0.1:1234')
        with patch.dict(sys.modules, {'av': fake_av}), \
             patch('marsdesk.camera._CameraRelay', return_value=relay):
            _camera_worker('192.168.20.21', 'rtsp://192.168.20.21/video', output, threading.Event())
        response = output.get_nowait()
        self.assertEqual(response['state'], 'error')
        self.assertNotIn('secret', response['error'])
        self.assertNotIn('rtsp', response['error'])
        self.assertEqual(fake_av.open.call_args.kwargs['timeout'], (5.0, 5.0))
        relay.close.assert_called_once()

    def test_worker_resizes_and_throttles_without_audio(self):
        from PIL import Image
        output = _LocalQueue(maxsize=1)
        stop = threading.Event()
        frame = Mock(width=1280, height=720)
        frame.to_image.side_effect = lambda: Image.new('RGB', (1280, 720), '#336699')
        video = SimpleNamespace(width=1280, height=720, codec_context=SimpleNamespace())

        class Container:
            streams = SimpleNamespace(video=[video])

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def decode(self, selected):
                self_selected = selected
                if self_selected is not video:
                    raise AssertionError('only the video stream may be decoded')
                yield frame
                yield frame
                yield frame
                stop.set()
                yield frame

        fake_av = SimpleNamespace(logging=SimpleNamespace(PANIC=0, set_level=Mock()),
                                  open=Mock(return_value=Container()))
        relay = Mock(authority='127.0.0.1:1234')
        with patch.dict(sys.modules, {'av': fake_av}), \
             patch('marsdesk.camera._CameraRelay', return_value=relay), \
             patch('marsdesk.camera.time.monotonic', side_effect=[0.0, 0.1, 0.3]):
            _camera_worker('192.168.20.21', 'rtsp://192.168.20.21/video', output, stop)
        result = output.get_nowait()
        self.assertEqual(result['state'], 'streaming')
        self.assertEqual((result['width'], result['height']), (640, 360))
        self.assertEqual(frame.to_image.call_count, 2)
        self.assertEqual(Image.open(io.BytesIO(result['frame'])).size, (640, 360))
        self.assertEqual(video.codec_context.thread_count, 2)
        self.assertEqual(fake_av.open.call_args.kwargs['options']['allowed_media_types'], 'video')

    def test_redirects_and_external_sdp_controls_are_rejected(self):
        for data in (
            b'RTSP/1.0 302 Redirect\r\nLocation: rtsp://other/video\r\n\r\n',
            b'RTSP/1.0 200 OK\r\nContent-Base: rtsp://other/video\r\n\r\n',
            b'REDIRECT rtsp://other/video RTSP/1.0\r\n\r\n',
        ):
            filter_ = _RTSPFilter('192.168.20.21', True, '127.0.0.1:1234')
            with self.assertRaises(ValueError):
                filter_.feed(data)
        body = b'v=0\r\na=control:rtsp://other/video\r\n'
        response = (b'RTSP/1.0 200 OK\r\nContent-Type: application/sdp\r\nContent-Length: '
                    + str(len(body)).encode() + b'\r\n\r\n' + body)
        with self.assertRaises(ValueError):
            _RTSPFilter('192.168.20.21', True, '127.0.0.1:1234').feed(response)

    def test_fragmented_rtsp_rtp_and_local_authority_rewrite(self):
        filter_ = _RTSPFilter('192.168.20.21', True, '127.0.0.1:1234')
        header = b'RTSP/1.0 200 OK\r\nCSeq: 1\r\n\r\n'
        rtp = b'$\x00\x00\x05hello'
        self.assertEqual(filter_.feed(header[:15]), [])
        self.assertEqual(filter_.feed(header[15:] + rtp[:6]), [header])
        self.assertEqual(filter_.feed(rtp[6:]), [rtp])
        outgoing = _RTSPFilter('192.168.20.21', False, '127.0.0.1:1234')
        request = b'OPTIONS rtsp://127.0.0.1:1234/video RTSP/1.0\r\nCSeq: 1\r\n\r\n'
        self.assertEqual(outgoing.feed(request), [request.replace(b'127.0.0.1:1234', b'192.168.20.21:554')])

    def test_udp_only_camera_transport_is_bridged_to_tcp(self):
        relay = _CameraRelay.__new__(_CameraRelay)
        relay.printer_ip = '192.168.20.21'
        relay.udp = []
        relay.setup_cseq = relay.session = None
        relay.teardown_sent = False
        sockets = [Mock(), Mock()]
        def allocate():
            relay.udp = sockets
            return 55400
        request = b'SETUP rtsp://192.168.20.21:554/video/track0 RTSP/1.0\r\nCSeq: 3\r\nTransport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n\r\n'
        with patch.object(relay, '_udp_pair', side_effect=allocate):
            rewritten = relay._client_packet(request)
        self.assertIn(b'RTP/AVP/UDP;unicast;client_port=55400-55401', rewritten)
        response = b'RTSP/1.0 200 OK\r\nCSeq: 3\r\nTransport: RTP/AVP;unicast;client_port=55400-55401;server_port=55532-55533\r\nSession: 123456;timeout=60\r\nContent-Length: 0\r\n\r\n'
        self.assertIn(b'RTP/AVP/TCP;unicast;interleaved=0-1', relay._server_packet(response))
        sockets[0].connect.assert_called_once_with(('192.168.20.21', 55532))
        sockets[1].connect.assert_called_once_with(('192.168.20.21', 55533))
        self.assertEqual(relay.session, b'123456')
        self.assertIsNone(relay.setup_cseq)
        self.assertEqual(relay._client_packet(b'$\x01\x00\x04test'), b'')
        sockets[1].send.assert_called_with(b'test')

    def test_media_relay_is_parent_owned_and_closed_even_for_stuck_worker(self):
        stream = self.make_stream()
        stream._context = _TestContext(_stuck_worker)
        relay = Mock(authority='127.0.0.1:1234')
        with patch('marsdesk.camera._CameraRelay', return_value=relay):
            try:
                stream.start()
                self._wait_frame(stream)
            finally:
                stream.close()
        relay.close.assert_called_once()


if __name__ == '__main__':
    unittest.main()
