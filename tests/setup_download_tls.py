"""Verify the Windows Setup download fallback without downloading model weights."""

from contextlib import redirect_stdout
import hashlib
import io
from pathlib import Path
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
import traceback
import unittest
from unittest.mock import patch
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from installer import setup


PAYLOAD = b'one small pinned download fixture'
NATIVE_CURL = Path('native-curl.exe')


def certificate_error(*, wrapped=True):
    detail = ('certificate verify failed: unable to get local issuer certificate '
              'https://private-host.invalid/private-path?token=private-query')
    reason = ssl.SSLCertVerificationError(1, detail)
    reason.verify_code = 20
    reason.verify_message = detail
    return urllib.error.URLError(reason) if wrapped else reason


class Response(io.BytesIO):
    def __init__(self, data, *, offset=0):
        super().__init__(data)
        self.status = 206 if offset else 200
        self.headers = {'Content-Length': str(len(data))}
        if offset:
            self.headers['Content-Range'] = f'bytes {offset}-{len(PAYLOAD)-1}/{len(PAYLOAD)}'

    def geturl(self):
        return 'https://example.invalid/fixture'


class SetupDownloads(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix='setup-download-test-')))
        self.target = self.root / 'fixture.bin'
        self.partial = self.target.with_suffix('.bin.part')
        self.entry = dict(url='https://example.invalid/fixture', bytes=len(PAYLOAD),
                          sha256=hashlib.sha256(PAYLOAD).hexdigest())
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(setup.time, 'sleep'))

    def fetch(self):
        setup.fetch(self.entry, self.target, root=self.root)

    def test_python_download_resumes_without_switching_transport(self):
        self.partial.write_bytes(PAYLOAD[:5])
        with (patch.object(setup.urllib.request, 'urlopen', return_value=Response(PAYLOAD[5:], offset=5)) as urlopen,
              patch.object(setup, 'download_with_schannel') as native):
            self.fetch()
        self.assertEqual(urlopen.call_args.args[0].get_header('Range'), 'bytes=5-')
        self.assertEqual(self.target.read_bytes(), PAYLOAD)
        self.assertFalse(self.partial.exists())
        native.assert_not_called()

    def test_certificate_error_switches_to_native_transport_and_resumes(self):
        def resume(curl, request, partial, offset):
            self.assertEqual(curl, NATIVE_CURL)
            self.assertEqual(request.full_url, self.entry['url'])
            self.assertEqual(offset, 5)
            self.assertEqual(partial, self.partial)
            self.assertEqual(partial.read_bytes(), PAYLOAD[:offset])
            with partial.open('ab') as stream:
                stream.write(PAYLOAD[offset:])

        for wrapped in (True, False):
            with self.subTest(wrapped=wrapped):
                self.target.unlink(missing_ok=True)
                self.partial.write_bytes(PAYLOAD[:5])
                with (patch.object(setup.urllib.request, 'urlopen', side_effect=certificate_error(wrapped=wrapped)),
                      patch.object(setup, 'windows_tls_curl', return_value=NATIVE_CURL),
                      patch.object(setup, 'download_with_schannel', side_effect=resume) as native):
                    self.fetch()
                native.assert_called_once()
                self.assertEqual(self.target.read_bytes(), PAYLOAD)
                self.assertFalse(self.partial.exists())

    def test_native_transfer_still_requires_pinned_size_and_sha256(self):
        for response in (PAYLOAD[:-1], b'x' * len(PAYLOAD)):
            with self.subTest(size=len(response)):
                self.partial.unlink(missing_ok=True)
                with (patch.object(setup.urllib.request, 'urlopen', side_effect=certificate_error()),
                      patch.object(setup, 'windows_tls_curl', return_value=NATIVE_CURL),
                      patch.object(setup, 'download_with_schannel', side_effect=lambda _c, _r, p, _o: p.write_bytes(response))):
                    with self.assertRaises(RuntimeError):
                        self.fetch()
                self.assertFalse(self.target.exists())

    def test_http_and_timeout_failures_do_not_trigger_the_tls_fallback(self):
        for error in (TimeoutError('example transport timeout'),
                      urllib.error.HTTPError(self.entry['url'], 403, 'Forbidden', {}, None),
                      urllib.error.URLError(ssl.SSLError('non-certificate TLS failure'))):
            with self.subTest(error=type(error).__name__):
                with (patch.object(setup.urllib.request, 'urlopen', side_effect=error),
                      patch.object(setup, 'windows_tls_curl', return_value=NATIVE_CURL),
                      patch.object(setup, 'download_with_schannel') as native):
                    with self.assertRaises(type(error)):
                        self.fetch()
                native.assert_not_called()

    def test_unavailable_native_client_keeps_partial_and_suppresses_private_tls_details(self):
        self.partial.write_bytes(PAYLOAD[:5])
        with (patch.object(setup.urllib.request, 'urlopen', side_effect=certificate_error()),
              patch.object(setup, 'windows_tls_curl', return_value=None),
              patch.object(setup, 'download_with_schannel') as native):
            try:
                self.fetch()
            except setup.DownloadCertificateError:
                diagnostic = traceback.format_exc() + self.output.getvalue()
            else:
                self.fail('A certificate failure was expected.')
        native.assert_not_called()
        for private in ('private-host.invalid', 'private-path', 'private-query'):
            self.assertNotIn(private, diagnostic)
        self.assertIn('fixture.bin', diagnostic)
        self.assertEqual(self.partial.read_bytes(), PAYLOAD[:5])
        self.assertFalse(self.target.exists())

    def test_verified_files_and_complete_part_keep_the_offline_fast_path(self):
        self.partial.write_bytes(PAYLOAD)
        with (patch.object(setup.urllib.request, 'urlopen') as urlopen,
              patch.object(setup, 'download_with_schannel') as native):
            self.fetch()
            self.fetch()
        urlopen.assert_not_called()
        native.assert_not_called()
        self.assertEqual(self.target.read_bytes(), PAYLOAD)
        self.assertFalse(self.partial.exists())

    def test_native_client_uses_https_only_and_reports_a_clean_certificate_error(self):
        self.partial.write_bytes(PAYLOAD[:5])
        source = 'https://example.invalid/signed?token=private-signature'
        request = setup.urllib.request.Request(source)
        proxy = 'http://private-proxy-user:private-proxy-password@proxy.invalid:8080'
        outcome = subprocess.CompletedProcess([], 60, b'000', b'raw-cert-diagnostics private-signature')
        with (patch.object(setup.urllib.request, 'getproxies', return_value={'https': proxy}),
              patch.object(setup.urllib.request, 'proxy_bypass', return_value=False),
              patch.object(setup.subprocess, 'run', return_value=outcome) as run):
            with self.assertRaises(setup.DownloadCertificateError) as error:
                setup.download_with_schannel(NATIVE_CURL, request, self.partial, 5)
        command = run.call_args.args[0]
        self.assertEqual(command[:2], [str(NATIVE_CURL), '--disable'])
        self.assertEqual(command[command.index('--proto')+1], '=https')
        self.assertEqual(command[command.index('--proto-redir')+1], '=https')
        self.assertEqual(command[command.index('--continue-at')+1], '-')
        self.assertIn('--fail', command)
        self.assertIn('--location', command)
        self.assertTrue({'--insecure', '-k', '--ssl-no-revoke', '--ssl-revoke-best-effort',
                         '--location-trusted', '--verbose'}.isdisjoint(command))
        self.assertNotIn(proxy, command)
        self.assertEqual(run.call_args.kwargs['env']['https_proxy'], proxy)
        self.assertEqual(run.call_args.kwargs['stderr'], subprocess.DEVNULL)
        diagnostic = str(error.exception) + self.output.getvalue()
        for private in ('private-signature', 'private-proxy-user', 'private-proxy-password', 'raw-cert-diagnostics'):
            self.assertNotIn(private, diagnostic)
        self.assertEqual(self.partial.read_bytes(), PAYLOAD[:5])

    def test_native_range_refusal_retries_with_a_full_https_transfer(self):
        request = setup.urllib.request.Request(self.entry['url'])
        for code, status in ((33, b'200'), (36, b'000'), (22, b'416')):
            with self.subTest(code=code, status=status):
                self.partial.write_bytes(PAYLOAD[:5])

                def transfer(command, **_kwargs):
                    if '--continue-at' in command:
                        return subprocess.CompletedProcess(command, code, status)
                    self.assertEqual(self.partial.read_bytes(), PAYLOAD[:5])
                    self.partial.write_bytes(PAYLOAD)
                    return subprocess.CompletedProcess(command, 0, b'200')

                with patch.object(setup.subprocess, 'run', side_effect=transfer) as run:
                    setup.download_with_schannel(NATIVE_CURL, request, self.partial, 5)
                self.assertEqual(run.call_count, 2)
                self.assertIn('--continue-at', run.call_args_list[0].args[0])
                self.assertNotIn('--continue-at', run.call_args_list[1].args[0])
                self.assertEqual(self.partial.read_bytes(), PAYLOAD)

    def test_native_client_rejects_http_before_starting_a_process(self):
        request = setup.urllib.request.Request('http://example.invalid/fixture')
        with patch.object(setup.subprocess, 'run') as run:
            with self.assertRaises(setup.DownloadCertificateError):
                setup.download_with_schannel(NATIVE_CURL, request, self.partial, 0)
        run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
