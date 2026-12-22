"""CLI checks, including application requests over real QuickFIX + local TLS."""
import asyncio
import hashlib
import importlib.util
import json
from pathlib import Path
import select
import shlex
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

from cli import Client, CommandError, parser, top
from fix_codec import Message
from fix_runtime import Halt


class Capture:
    def __init__(self):
        self.rows = []

    def emit(self, event, **data):
        self.rows.append({'event': event, **data})


class CliParsingTests(unittest.TestCase):
    def test_mass_cancel_requires_explicit_scope(self):
        p = parser(shell=True)
        with self.assertRaises(CommandError):
            p.parse_args(['mass-cancel'])
        self.assertTrue(p.parse_args(['mass-cancel', '--all']).all)
        with self.assertRaises(CommandError):
            p.parse_args(['mass-cancel', '--all', '--symbol', 'btc_usdt'])

    def test_nonfinite_and_nonpositive_order_terms_rejected(self):
        for quantity in ('nan', 'inf', '-1', '0'):
            with self.assertRaises(CommandError):
                parser().parse_args(['order', 'btc_usdt', 'buy', quantity, '--price', '100'])

    def test_list_status_groups_do_not_look_like_top_level_fields(self):
        msg = Message([(35, 'N'), (66, 'group'), (431, '3'), (73, '2'), (11, 'a'), (39, '0'), (11, 'b'), (39, '0')])
        self.assertIsNone(top(msg, 11))
        self.assertEqual(top(msg, 66), 'group')

    def test_all_session_default_parses(self):
        self.assertEqual(parser(shell=True).parse_args(['connect']).roles, [])

    def test_offline_catalog_json_without_config(self):
        proc = subprocess.run([sys.executable, str(Path(__file__).with_name('cli.py')), '--json', 'catalog', '--apps', 'Maple', 'MATIC'], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)['count'], 8)


class CliTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_mutation_timeout_keeps_unknown_request_and_never_retries(self):
        client = Client.__new__(Client)
        client.waiters, client.pending_requests, client.timeout = [], set(), 0.01
        sent = []
        async def connect(role):
            return None
        async def send(role, request):
            sent.append(request)
        client.connect, client.send = connect, send
        request = SimpleNamespace(msg_type='D', get=lambda tag: 'uncertain-order')
        with self.assertRaisesRegex(Halt, 'outcome may be unknown'):
            await client.exchange('OE', request, lambda msg: True)
        self.assertEqual(len(sent), 1)
        self.assertEqual(client.pending_requests, {'uncertain-order'})
        self.assertFalse(client.waiters)


@unittest.skipUnless(importlib.util.find_spec('quickfix'), 'QuickFIX is required')
class CliSignalTests(unittest.TestCase):
    def test_native_import_cannot_disable_sigint_cleanup(self):
        code = '''import asyncio, os, signal
from types import SimpleNamespace
import cli
async def fake_run(args, output):
    asyncio.get_running_loop().call_later(0.01, os.kill, os.getpid(), signal.SIGINT)
    try:
        await asyncio.sleep(5)
    finally:
        print('CLEANED', flush=True)
cli.run = fake_run
try:
    asyncio.run(cli.interruptible(SimpleNamespace(command='shell'), None))
except asyncio.CancelledError:
    raise SystemExit(130)
'''
        proc = subprocess.run([sys.executable, '-c', code], cwd=Path(__file__).parent,
                              capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 130, proc.stderr)
        self.assertEqual(proc.stdout.strip(), 'CLEANED')


@unittest.skipUnless(importlib.util.find_spec('quickfix'), 'QuickFIX is required')
class CliGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_command_matrix_and_response_routing_over_tls(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from quickfix_adapter import load_sdk
        load_sdk()
        from curated_fix import logon
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            key = Ed25519PrivateKey.generate()
            (folder / 'key.pem').write_bytes(key.private_bytes(serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            script = Path(__file__).parent / 'test_support' / 'gateway42.py'
            proc = subprocess.Popen([sys.executable, str(script), tmp, 'CLI=' + logon.public_key_hex(key)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            client = None
            try:
                ready = await asyncio.to_thread(select.select, [proc.stdout], [], [], 15)
                self.assertTrue(ready[0], 'gateway startup timeout')
                line = proc.stdout.readline()
                self.assertTrue(line, proc.stderr.read() if proc.poll() is not None else 'gateway returned no startup record')
                info = json.loads(line)
                cert = x509.load_pem_x509_certificate(Path(info['cert']).read_bytes())
                cfg = {'max_application_messages_per_second': 100, 'connection': {
                    'host': '127.0.0.1', 'port': info['port'], 'server_name': 'fix.fake.test',
                    'sender_comp_id': 'CLI', 'api_key': logon.public_key_hex(key),
                    'private_key_file': 'key.pem', 'ca_file': info['cert'], 'heartbeat_seconds': 5,
                    'certificate_sha256': hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()}}
                out = Capture()
                client = Client(cfg, folder, folder / 'cli.sqlite3', out, 5, allow_local=True)
                p = parser(shell=True)
                async def run(line):
                    await client.execute(p.parse_args(shlex.split(line)))

                await run('connect')
                self.assertEqual(set(client.sessions), {'OE', 'MD', 'DC'})
                self.assertFalse(client.sessions['OE'].client.cancel_on_disconnect)
                await run('ping DC')
                await run('markets')
                self.assertEqual(len(client.markets), 42)
                await run('snapshot')
                self.assertEqual(out.rows[-1]['snapshot_count'], 42)
                await run('subscribe btc_usdt eth_usdt --entries bid offer trade --name book')
                self.assertEqual(out.rows[-1]['snapshot_count'], 2)
                await run('unsubscribe book')
                self.assertFalse(client.subscriptions)
                await run('orders')
                self.assertEqual(out.rows[-1]['count'], 0)
                await run('order btc_usdt buy 0.02 --price 98 --post-only --name bid')
                await run('status bid')
                original = client.aliases['bid']['cl_ord_id']
                await run('replace bid --quantity 0.03 --price 97')
                self.assertNotEqual(client.aliases['bid']['cl_ord_id'], original)
                await run('status bid')
                await run('orders --symbol btc_usdt')
                self.assertEqual(out.rows[-1]['count'], 1)
                await run('cancel bid')
                self.assertEqual(client.aliases['bid']['status'], '4')
                await run('orders')
                self.assertEqual(out.rows[-1]['count'], 0)
                for order_type, flags in [('stop', '--stop 150'), ('stop-limit', '--stop 150 --price 151'),
                                           ('mit', '--stop 50'), ('limit', '--price 97 --tif ioc'),
                                           ('limit', '--price 97 --tif fok')]:
                    await run('order btc_usdt buy 0.02 --type ' + order_type + ' ' + flags)
                    await run('cancel last')
                await run('order btc_usdt buy 0.02 --price 97 --post-only --tp-trigger 150 --tp-price 149 --sl-trigger 50')
                await run('cancel last')
                await run('oco btc_usdt sell 0.02 --tp-trigger 150 --tp-price 149 --sl-trigger 50 --name bracket')
                group = client.aliases['bracket']
                leg = next(o for o in client.known_orders if o.get('oco_list_id') == group['list_id'])
                self.assertNotIn(leg['cl_ord_id'], group['ids'])
                await run('cancel bracket')
                self.assertEqual(group['status'], '4')
                await run('order btc_usdt buy 0.02 --price 98 --post-only')
                await run('mass-cancel --symbol btc_usdt')
                await run('orders')
                self.assertEqual(out.rows[-1]['count'], 0)
                with self.assertRaises(CommandError):
                    await run('cancel unknown --symbol btc_usdt --side buy')
                await run('events --session DC --type 8 --limit 2')
                self.assertTrue(all(row['session'] == 'DC' for row in out.rows[-2:]))
                self.assertFalse(client.pending_requests)
                self.assertIsNone(client.failure)
                # Role validation must reject an order on MD before it reaches the gateway.
                with self.assertRaises(Halt):
                    await client.sessions['MD'].send_request(client.m.limit('btc_usdt', 'buy', '0.02', '98'))
                await client.close()
                client = None
                logons = [json.loads(line) for line in (folder / 'logons.jsonl').read_text().splitlines()]
                self.assertTrue(all(row.get('21000') != 'Y' for row in logons))
            finally:
                if client:
                    await client.close()
                if proc.poll() is None:
                    proc.stdin.close()
                    try:
                        await asyncio.to_thread(proc.wait, 5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        await asyncio.to_thread(proc.wait, 5)
                proc.stdout.close()
                proc.stderr.close()


if __name__ == '__main__':
    unittest.main()
