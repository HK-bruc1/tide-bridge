"""CDF1 receiver tests for CDC-test.bat (no USB hardware)."""
import contextlib
import io
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock
import zlib

from cdc_test_support import ROOT, load_cdc_tool

VECTORS = json.loads((ROOT / 'tests/host/fixtures/cdc_file_v1.json').read_text(encoding='utf-8'))
tool = load_cdc_tool('cdc_launcher')


class OpusExportTests(unittest.TestCase):
    def test_matches_existing_factory_container_without_changing_raw(self):
        with tempfile.TemporaryDirectory() as directory:
            raw = Path(directory) / 'recording.raw'
            payload = bytes(range(40)) * 3
            raw.write_bytes(payload)
            expected = Path(directory) / 'expected.opus'
            tool.write_opus(payload, expected)
            result = tool.export_opus(raw)
            self.assertEqual(result.name, 'recording.raw.opus')
            self.assertEqual(result.read_bytes(), expected.read_bytes())
            self.assertEqual(raw.read_bytes(), payload)
            self.assertFalse(Path(str(result) + '.part').exists())
            with self.assertRaises(tool.ProtocolError):
                tool.export_opus(raw)
            self.assertEqual(result.read_bytes(), expected.read_bytes())

    def test_invalid_raw_never_publishes_opus(self):
        with tempfile.TemporaryDirectory() as directory:
            raw = Path(directory) / 'recording.raw'
            for payload in (b'', b'x' * 41):
                raw.write_bytes(payload)
                with self.assertRaises(tool.ProtocolError):
                    tool.export_opus(raw)
                self.assertFalse(Path(str(raw) + '.opus').exists())


class MenuTests(unittest.TestCase):
    def test_standalone_file_cli_help(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'CDC-test.bat'
            script.write_bytes((ROOT / 'CDC-test.bat').read_bytes())
            result = subprocess.run(
                [sys.executable, '-X', 'utf8', '-x', str(script), '--file-cli', '--help'],
                cwd=directory, capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('download', result.stdout)
            self.assertIn('bench', result.stdout)

    def test_four_daily_paths(self):
        for kind, mode in (('1', 'file-download'), ('2', 'file-bench')):
            for choice, repeat in (('1', '1'), ('2', '10')):
                with self.subTest(kind=kind, choice=choice), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(tool.file_test_menu(mock.Mock(side_effect=[kind, choice])),
                                     (mode, ['--bench-repeat', repeat]))

    def test_defaults_back_and_invalid_input(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tool.file_test_menu(mock.Mock(side_effect=['', ''])),
                             ('file-download', ['--bench-repeat', '1']))
            self.assertIsNone(tool.file_test_menu(mock.Mock(side_effect=['1', 'q', 'q'])))
            self.assertEqual(tool.file_test_menu(mock.Mock(side_effect=['bad', '2', 'bad', '2'])),
                             ('file-bench', ['--bench-repeat', '10']))


def frame(kind, offset, payload, transfer_id=1):
    header = tool.HEADER.pack(b'CDF1', 1, kind, 20, transfer_id, offset, len(payload))
    return header + payload + struct.pack('<I', zlib.crc32(header + payload))


class Port:
    def __init__(self, data=b'', chunk=16384, responses=None):
        self.data = bytearray(data)
        self.chunk = chunk
        self.writes = []
        self.responses = responses

    @property
    def in_waiting(self):
        return len(self.data)

    def read(self, count):
        count = min(count, self.chunk)
        data = bytes(self.data[:count])
        del self.data[:count]
        if not data:
            raise tool.ProtocolError('mock EOF')
        return data

    def write(self, data):
        if self.responses is not None:
            self.data.extend(self.responses[data])
        self.writes.append(data)
        return len(data)

    def serial_module(self):
        return types.SimpleNamespace(
            __version__='mock', Serial=mock.Mock(return_value=contextlib.nullcontext(self)))


class ReceiverTests(unittest.TestCase):
    def entry(self, **fields):
        return dict(dict(sn=7, name='abc123.raw', size=4000, start_time=100,
                         end_time=102, frame_size=40, opus=1084752896), **fields)

    def test_list_stream_and_validation(self):
        for entries in ([], [self.entry()]):
            payload = json.dumps(entries).encode()
            port = Port(self.recording_wire(payload), chunk=1)
            self.assertEqual(tool.receive_list(port), entries)
            self.assertEqual(port.writes, [b'*APP#file#list#\r\n'])
        for entries in ({}, [self.entry(), self.entry()], [self.entry(name='../abc.raw')],
                        [self.entry(size=-1)], [self.entry(sn=True)], [None]):
            with self.subTest(entries=entries), self.assertRaises(tool.ProtocolError):
                tool.receive_list(Port(self.recording_wire(json.dumps(entries).encode())))
        wire = self.recording_wire(b'[]')
        with self.assertRaises(tool.ProtocolError):
            tool.receive_list(Port(wire[:-1] + bytes([wire[-1] ^ 1])))

    def test_list_selection_refresh_and_unavailable(self):
        entries = [self.entry(size=tool.MAX_SIZE + 40), self.entry(sn=8, name='def.raw')]
        report = {}
        with mock.patch.object(tool, 'receive_list', side_effect=[[], entries]) as listing, \
                mock.patch('builtins.input', side_effect=['r', 'invalid', '1', '2']), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tool.select_recording(None, report), entries[1])
        self.assertEqual(listing.call_count, 2)
        with mock.patch.object(tool, 'receive_list', return_value=[]), \
                mock.patch('builtins.input', return_value='q'), contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(tool.select_recording(None, {}))

    def test_large_recording_selection_and_legacy_caps(self):
        entry = self.entry(size=143340000, end_time=71770)
        self.assertEqual(tool.recording_unavailable(entry), '')
        self.assertIn('16,777,216', tool.recording_unavailable(entry, 16777216))
        self.assertNotIn('16,777,216', tool.recording_unavailable(self.entry(size=0), 16777216))
        with mock.patch.object(tool, 'receive_list', return_value=[entry]), \
                mock.patch('builtins.input', return_value='1'), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tool.select_recording(None, {}, tool.MAX_SIZE), entry)
        with mock.patch.object(tool, 'receive_list', return_value=[entry]), \
                mock.patch('builtins.input', side_effect=['1', 'q']), contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(tool.select_recording(None, {}, 16777216))

    def test_interactive_download_on_same_port(self):
        payload = b'x' * 4000
        listing = json.dumps([self.entry()]).encode()
        for selection in ('1', 'q'):
            port = Port(chunk=63, responses={
                b'*APP#file#caps#\r\n': b'*DEV#file#caps#1#8192#16777216#IDLE#\r\n',
                b'*APP#file#list#\r\n': self.recording_wire(listing),
                b'*APP#file#get#7#abc123.raw#\r\n': self.recording_wire(payload),
            })
            serial = port.serial_module()
            with tempfile.TemporaryDirectory() as directory, \
                    mock.patch.dict('sys.modules', {'serial': serial}), \
                    mock.patch('builtins.input', return_value=selection), \
                    contextlib.redirect_stdout(io.StringIO()):
                output = Path(directory) / 'record.raw'
                report_path = Path(directory) / 'report.json'
                result = tool.file_transfer_main(['--port', 'COM6', '--report', str(report_path),
                                    'download', '--output', str(output)])
                report = json.loads(report_path.read_text(encoding='utf-8'))
                serial.Serial.assert_called_once()
                self.assertTrue(report['list_requests'][0]['crc_ok'])
                if selection == '1':
                    self.assertEqual(result, 0)
                    self.assertEqual(output.read_bytes(), payload)
                    self.assertEqual(report['selected_recording']['sn'], 7)
                    self.assertTrue(report['runs'][0]['complete'])
                    self.assertEqual(len(port.writes), 3)
                else:
                    self.assertEqual(result, 3)
                    self.assertFalse(output.exists())
                    self.assertTrue(report['selection_cancelled'])
                    self.assertEqual(len(port.writes), 2)

    def recording_wire(self, payload, block=4096):
        wire = b'*DEV#file#accepted#1#1#\r\n'
        for offset in range(0, len(payload), block):
            wire += frame(1, offset, payload[offset:offset + block])
        return wire + frame(2, len(payload), struct.pack('<II', len(payload), zlib.crc32(payload)))

    def test_recording_fragmentation_and_reference(self):
        payload = bytes((index * 19 + 7) & 255 for index in range(10000))
        with tempfile.TemporaryDirectory() as directory:
            reference = Path(directory) / 'reference.raw'
            reference.write_bytes(payload)
            for block, chunk in ((4096, 1), (1024, 63), (8192, 16384)):
                with self.subTest(block=block, chunk=chunk):
                    output = Path(directory) / f'{block}-{chunk}.raw'
                    port = Port(self.recording_wire(payload, block), chunk)
                    report = tool.receive_download(port, 7, 'abc123.raw', output, reference=reference)
                    self.assertEqual(port.writes, [b'*APP#file#get#7#abc123.raw#\r\n'])
                    self.assertEqual(output.read_bytes(), payload)
                    self.assertEqual(report['sha256'], tool.hashlib.sha256(payload).hexdigest())
                    self.assertTrue(report['complete'] and report['crc_ok'] and report['reference_match'])
                    self.assertIsNone(report['pattern_ok'])
                    self.assertFalse(report['passes_600KBps'])
                    self.assertEqual(report['max_payload'], block)

    def test_large_recording_stream_past_old_size_and_time_limits(self):
        total = 143340000
        clock = [0.0]
        expected_hash = tool.hashlib.sha256()

        def wire():
            yield b'*DEV#file#accepted#1#1#\r\n'
            crc = 0
            for offset in range(0, total, 4096):
                payload = bytes(range(256)) * 16
                payload = payload[:min(4096, total - offset)]
                expected_hash.update(payload)
                crc = zlib.crc32(payload, crc)
                yield frame(1, offset, payload)
            yield frame(2, total, struct.pack('<II', total, crc))

        class StreamingPort(Port):
            def __init__(self):
                super().__init__()
                self.frames = wire()
                self.peak_buffer = 0

            def read(self, count):
                if not self.data:
                    self.data.extend(next(self.frames))
                    self.peak_buffer = max(self.peak_buffer, len(self.data))
                clock[0] += 0.01
                return super().read(count)

        port = StreamingPort()
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(tool.time, 'monotonic', side_effect=lambda: clock[0]), \
                contextlib.redirect_stderr(io.StringIO()):
            output = Path(directory) / 'large.raw'
            result = tool.receive_download(port, 7, 'abc123.raw', output, max_size=0xffffffff)
            self.assertTrue(result['complete'] and result['crc_ok'])
            self.assertEqual(result['bytes'], total)
            self.assertGreater(result['elapsed_s'], 120)
            self.assertEqual(result['sha256'], expected_hash.hexdigest())
            self.assertEqual(output.stat().st_size, total)
            actual_hash = tool.hashlib.sha256()
            with output.open('rb') as stream:
                for block in iter(lambda: stream.read(65536), b''):
                    actual_hash.update(block)
            self.assertEqual(actual_hash.hexdigest(), expected_hash.hexdigest())
            self.assertLessEqual(port.peak_buffer, 4096 + 24)
            self.assertFalse(output.with_suffix('.raw.part').exists())

    def test_stalled_recording_keeps_idle_timeout(self):
        clock = [0.0]

        class StalledPort(Port):
            def read(self, count):
                if self.data:
                    return super().read(count)
                clock[0] += 1
                return b''

        port = StalledPort(b'*DEV#file#accepted#1#1#\r\n' + frame(1, 0, b'x' * 40))
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(tool.time, 'monotonic', side_effect=lambda: clock[0]):
            output = Path(directory) / 'stalled.raw'
            report = {}
            with self.assertRaisesRegex(tool.ProtocolError, 'receive timeout'):
                tool.receive_download(port, 7, 'abc123.raw', output, report=report)
            self.assertEqual(clock[0], 5)
            self.assertEqual(report['bytes'], 40)
            self.assertFalse(output.exists() or report['complete'])

    def test_negotiated_limit_and_u32_offsets(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'over-caps.raw'
            with self.assertRaisesRegex(tool.ProtocolError, 'size limit'):
                tool.receive_download(Port(self.recording_wire(b'x' * 80)), 7, 'abc123.raw',
                                      output, max_size=40)
            self.assertFalse(output.exists())
        for offset in (16777216, 0x80000000, 0xfffffff0):
            kind, payload = tool.Reader(Port(frame(2, offset, struct.pack('<II', offset, 0)))).frame(1, offset)
            self.assertEqual((kind, struct.unpack('<II', payload)[0]), (2, offset))
        with self.assertRaises(tool.ProtocolError):
            tool.receive_bench(Port(), tool.BENCH_MAX_SIZE + 1, 4096)

    def test_recording_identity_rejected_before_send(self):
        for sn, name in ((0, 'abc.raw'), (0x7fffffff, 'abc.raw'), (7, '../abc.raw'),
                         (7, 'abc.raw#'), (7, 'ab.raw'), (7, 'abcdef0.raw'),
                         (7, 'abc.RAW'), (7, 'abc.raw\r\n*APP#file#bench#1#1024#')):
            port = Port(b'')
            with self.assertRaises(tool.ProtocolError):
                tool.receive_download(port, sn, name, 'unused.raw')
            self.assertEqual(port.writes, [])

    def test_recording_failures_do_not_publish(self):
        payload = b'x' * 80
        prefix = b'*DEV#file#accepted#1#1#\r\n'
        good = frame(1, 0, payload)
        cases = [b'*DEV#file#error#8#\r\n', self.recording_wire(payload)[:-1],
                 self.recording_wire(b'x' * 41), self.recording_wire(b''),
                 prefix + good + frame(2, 80, struct.pack('<II', 40, zlib.crc32(payload))),
                 prefix + good + frame(2, 80, struct.pack('<II', 80, 123)),
                 prefix + frame(1, 0, payload, transfer_id=2),
                 prefix + good + frame(3, 80, struct.pack('<I', 5)),
                 prefix + good[:-1] + bytes([good[-1] ^ 1])]
        with tempfile.TemporaryDirectory() as directory:
            for index, wire in enumerate(cases):
                output = Path(directory) / f'{index}.raw'
                report = {}
                with self.assertRaises(tool.ProtocolError):
                    tool.receive_download(Port(wire), 7, 'abc123.raw', output, report=report)
                self.assertFalse(output.exists())
                self.assertFalse(report['complete'] or report['passes_600KBps'])
            output = Path(directory) / 'overflow.raw'
            with mock.patch.object(tool, 'MAX_SIZE', 40), self.assertRaises(tool.ProtocolError):
                tool.receive_download(Port(self.recording_wire(payload)), 7, 'abc123.raw', output)
            self.assertFalse(output.exists())

    def test_recording_reference_mismatch_and_cancel(self):
        payload = b'x' * 80
        with tempfile.TemporaryDirectory() as directory:
            reference = Path(directory) / 'reference.raw'
            for index, content in enumerate((b'y' * 80, payload[:-1], payload + b'x')):
                reference.write_bytes(content)
                output = Path(directory) / f'mismatch-{index}.raw'
                report = {}
                with self.assertRaises(tool.ProtocolError):
                    tool.receive_download(Port(self.recording_wire(payload)), 7, 'abc123.raw',
                                          output, report=report, reference=reference)
                self.assertFalse(report['reference_match'])
                self.assertFalse(output.exists())
            output = Path(directory) / 'cancel.raw'
            port = Port(b'*DEV#file#accepted#1#1#\r\n' + frame(3, 0, struct.pack('<I', 6)))
            report = tool.receive_download(port, 7, 'abc123.raw', output, cancel_after=0)
            self.assertTrue(report['cancelled'])
            self.assertFalse(report['complete'] or output.exists())
            self.assertEqual(port.writes[-1], b'*APP#file#cancel#1#\r\n')
            output = Path(directory) / 'cancel-too-late.raw'
            with self.assertRaises(tool.ProtocolError):
                tool.receive_download(Port(self.recording_wire(payload)), 7, 'abc123.raw',
                                      output, cancel_after=1024)
            self.assertFalse(output.exists())

    def test_recording_existing_output_and_close_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'existing.raw'
            output.write_bytes(b'keep')
            port = Port(b'')
            with self.assertRaises(tool.ProtocolError):
                tool.receive_download(port, 7, 'abc123.raw', output)
            self.assertEqual(port.writes, [])
            self.assertEqual(output.read_bytes(), b'keep')
            failing = mock.Mock()
            failing.write.return_value = 40
            failing.close.side_effect = OSError('close failed')
            report = {}
            with mock.patch.object(Path, 'open', return_value=failing), self.assertRaises(OSError):
                tool.receive_download(Port(self.recording_wire(b'x' * 40)), 7, 'abc123.raw',
                                      Path(directory) / 'close.raw', report=report)
            self.assertFalse(report['complete'] or report['passes_600KBps'])
            self.assertFalse((Path(directory) / 'close.raw').exists())

    def test_recording_cli_one_port_and_repeat(self):
        payload = b'x' * 40
        port = Port(responses={
            b'*APP#file#caps#\r\n': b'*DEV#file#caps#1#8192#4294967295#IDLE#\r\n',
            b'*APP#file#get#7#abc123.raw#\r\n': self.recording_wire(payload),
        })
        serial = port.serial_module()
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict('sys.modules', {'serial': serial}), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            path = Path(directory) / 'report.json'
            output = Path(directory) / 'record.raw'
            reference = Path(directory) / 'reference.raw'
            reference.write_bytes(payload)
            status = tool.file_transfer_main(['--port', 'COM6', '--report', str(path), 'download', '--sn', '7',
                                '--name', 'abc123.raw', '--output', str(output), '--repeat', '2',
                                '--reference', str(reference)])
            self.assertEqual(status, 0)
            serial.Serial.assert_called_once()
            report = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(report['max_file_size'], 0xffffffff)
            self.assertTrue(report['independent_content_verified'])
            self.assertFalse(report['real_file_acceptance'] or report['ten_run_throughput_pass'])
            self.assertEqual(len(report['runs']), 2)
            self.assertEqual(report['summary']['validated'], 2)
            self.assertEqual(report['summary']['failed'], 0)
            self.assertEqual(report['summary']['not_started'], 0)
            self.assertIn('mean_KBps', report['summary'])
            for index in (1, 2):
                self.assertEqual(output.with_name(f'record-{index}.raw').read_bytes(), payload)

    def test_summary_stops_on_changed_content(self):
        port = Port(responses={
            b'*APP#file#caps#\r\n': b'*DEV#file#caps#1#8192#16777216#IDLE#\r\n',
        })
        def receive(port, sn, name, output, cancel_after, run, reference, **kwargs):
            run.update(complete=True, cancelled=False, bytes=40, elapsed_s=1, KBps=0.04,
                       passes_600KBps=False, sha256=str(run['iteration']))
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict('sys.modules', {'serial': port.serial_module()}), \
                mock.patch.object(tool, 'receive_download', side_effect=receive), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            path = Path(directory) / 'report.json'
            self.assertEqual(tool.file_transfer_main(['--port', 'COM6', '--report', str(path), 'download',
                                       '--sn', '7', '--name', 'abc123.raw',
                                       '--output', str(Path(directory) / 'file.raw'), '--repeat', '10']), 1)
            summary = json.loads(path.read_text(encoding='utf-8'))['summary']
            self.assertEqual((summary['validated'], summary['failed'], summary['not_started']), (1, 1, 8))
            self.assertEqual(summary['mean_KBps'], 0.04)

    def test_deferred_verification(self):
        payload = (bytes(range(256)) * 40)[:10001]
        for block in (1024, 2048, 4096, 8192):
            wire = self.recording_wire(payload, block)
            for chunk in (63, 16384):
                port = Port(wire, chunk)
                result = tool.receive_bench(port, len(payload), block, receive_mode='deferred')
                self.assertTrue(result['complete'] and result['crc_ok'] and result['pattern_ok'])
                self.assertEqual(result['bytes'], len(payload))
                self.assertEqual(len(port.writes), 1)
                self.assertLessEqual(result['receive_elapsed_s'], result['elapsed_s'])
                self.assertGreaterEqual(result['receive_KBps'], result['KBps'])
                self.assertIsNone(result['steady_s'])
            with self.assertRaises(tool.ProtocolError):
                tool.receive_bench(Port(wire[:-1]), len(payload), block, receive_mode='deferred')

    def test_deferred_still_rejects_corruption(self):
        prefix = b'*DEV#file#accepted#1#1#\r\n'
        good_data = bytes.fromhex(VECTORS['data'])
        good_end = bytes.fromhex(VECTORS['end'])
        cases = (good_data[:-1] + bytes([good_data[-1] ^ 1]) + good_end,
                 frame(1, 0, b'X') + good_end,
                 good_data + frame(2, 1, struct.pack('<II', 1, 999)),
                 frame(1, 0, b'XX') + good_end,
                 frame(1, 0, b'\0', transfer_id=2) + good_end,
                 b'X' * 20, bytes.fromhex(VECTORS['error']))
        for wire in cases:
            report = {}
            with self.assertRaises(tool.ProtocolError):
                tool.receive_bench(Port(prefix + wire), 1, 1024, report=report, receive_mode='deferred')
            self.assertFalse(report['complete'])
            self.assertFalse(report['passes_600KBps'])
        port = Port(b'')
        with self.assertRaises(tool.ProtocolError):
            tool.receive_bench(port, 10000, 1024, cancel_after=0, receive_mode='deferred')
        self.assertEqual(port.writes, [])

    def test_deferred_output_only_published_after_validation(self):
        prefix = b'*DEV#file#accepted#1#1#\r\n' + bytes.fromhex(VECTORS['data'])
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'good.bin'
            tool.receive_bench(Port(prefix + bytes.fromhex(VECTORS['end'])), 1, 1024,
                               output=output, receive_mode='deferred')
            self.assertEqual(output.read_bytes(), b'\0')
            output = Path(directory) / 'bad.bin'
            with self.assertRaises(tool.ProtocolError):
                tool.receive_bench(Port(prefix + frame(2, 1, struct.pack('<II', 1, 999))), 1, 1024,
                                   output=output, receive_mode='deferred')
            self.assertFalse(output.exists())

    def test_entry_point_owns_one_port_and_reserves_report(self):
        port = Port(responses={
            b'*APP#file#caps#\r\n': b'*DEV#file#caps#1#8192#16777216#IDLE#\r\n',
            b'*APP#file#bench#1#1024#\r\n':
                b'*DEV#file#accepted#1#1#\r\n' + bytes.fromhex(VECTORS['data'] + VECTORS['end']),
        })
        serial = port.serial_module()
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict('sys.modules', {'serial': serial}), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            path = Path(directory) / 'nested/report.json'
            arguments = ['--port', 'COM6', '--report', str(path), 'bench', '--size', '1', '--block', '1024']
            self.assertEqual(tool.file_transfer_main(arguments), 0)
            serial.Serial.assert_called_once()
            original = path.read_bytes()
            self.assertTrue(json.loads(original)['runs'][0]['complete'])
            self.assertEqual(tool.file_transfer_main(arguments), 1)
            self.assertEqual(path.read_bytes(), original)
            serial.Serial.assert_called_once()

    def test_golden(self):
        self.assertEqual(zlib.crc32(b''), int(VECTORS['crc_empty'], 16))
        self.assertEqual(zlib.crc32(b'123456789'), int(VECTORS['crc_123456789'], 16))
        self.assertEqual(frame(1, 0, b'\0').hex(), VECTORS['data'])
        self.assertEqual(frame(2, 1, struct.pack('<II', 1, zlib.crc32(b'\0'))).hex(), VECTORS['end'])
        self.assertEqual(frame(3, 0, struct.pack('<I', 6)).hex(), VECTORS['error'])

    def test_fragmentation_and_coalescing(self):
        wire = b'*DEV#file#accepted#1#1#\r\n' + bytes.fromhex(VECTORS['data'] + VECTORS['end'])
        for chunk in (1, 2, 19, 20, 24, 64, 16384):
            with self.subTest(chunk=chunk):
                report = tool.receive_bench(Port(wire, chunk), 1, 1024)
                self.assertTrue(report['complete'] and report['crc_ok'])
                self.assertFalse(report['passes_600KBps'])

    def test_bad_headers_crc_offset_and_id(self):
        golden = bytes.fromhex(VECTORS['data'])
        for index in (0, 4, 5, 6, 8, 12, 16, 20, 24):
            bad = bytearray(golden)
            bad[index] ^= 0x80
            with self.subTest(index=index), self.assertRaises(tool.ProtocolError):
                tool.Reader(Port(bad)).frame(1, 0)
        for kind, payload in ((1, b''), (2, b'1234'), (3, b'12345678')):
            with self.assertRaises(tool.ProtocolError):
                tool.Reader(Port(frame(kind, 0, payload))).frame(1, 0)

    def test_bad_header_preserves_bounded_evidence(self):
        bad = b'X' * 20
        report = {}
        with self.assertRaisesRegex(tool.ProtocolError, 'invalid binary header'):
            tool.receive_bench(Port(b'*DEV#file#accepted#1#1#\r\n' + bad + b'Y' * 80),
                               1, 1024, report=report)
        self.assertIn('header=' + bad.hex(), report['error'])
        self.assertIn('expected_id=1 expected_offset=0', report['error'])
        self.assertIn('buffered=80 next=' + (b'Y' * 32).hex(), report['error'])

    def test_caps_and_text_bounds(self):
        for maximum in (16777216, 0xffffffff):
            reply = f'*DEV#file#caps#1#8192#{maximum}#IDLE#'
            self.assertEqual(tool.caps(Port((reply + '\r\n').encode())), reply)
            self.assertEqual(tool.caps_max_size(reply), maximum)
        for maximum in ('0', '-1', '4294967296', '1.5', ''):
            with self.assertRaises(tool.ProtocolError):
                tool.caps_max_size(f'*DEV#file#caps#1#8192#{maximum}#IDLE#')
        for data in (b'x' * 130, b'x\n', b'\xff\r\n'):
            with self.assertRaises(tool.ProtocolError):
                tool.Reader(Port(data)).line()

    def test_cancellation(self):
        port = Port(b'*DEV#file#accepted#1#1#\r\n' + bytes.fromhex(VECTORS['error']))
        report = tool.receive_bench(port, 10000, 1024, cancel_after=0)
        self.assertTrue(report['cancelled'])
        self.assertFalse(report['complete'])
        self.assertEqual(port.writes[-1], b'*APP#file#cancel#1#\r\n')

    def test_multiple_blocks_and_truncated_tail(self):
        payload = (bytes(range(256)) * 40)[:10001]
        for block in (1024, 2048, 4096, 8192):
            wire = self.recording_wire(payload, block)
            self.assertTrue(tool.receive_bench(Port(wire, 63), len(payload), block)['complete'])
            with self.assertRaises(tool.ProtocolError):
                tool.receive_bench(Port(wire[:-1]), len(payload), block)

    def test_output_and_failed_crc(self):
        prefix = b'*DEV#file#accepted#1#1#\r\n' + bytes.fromhex(VECTORS['data'])
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'test.bin'
            tool.receive_bench(Port(prefix + bytes.fromhex(VECTORS['end'])), 1, 1024, output)
            self.assertEqual(output.read_bytes(), b'\0')
            self.assertFalse(output.with_suffix('.bin.part').exists())
            output = Path(directory) / 'bad.bin'
            with self.assertRaises(tool.ProtocolError):
                tool.receive_bench(Port(prefix + frame(2, 1, struct.pack('<II', 1, 0))), 1, 1024, output)
            self.assertFalse(output.exists())
            self.assertEqual(output.with_suffix('.bin.part').read_bytes(), b'\0')


if __name__ == '__main__':
    unittest.main()
