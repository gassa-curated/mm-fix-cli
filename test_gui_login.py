"""Local credential login tests using runtime-generated test credentials only."""
import asyncio
import copy
import io
import json
import logging
from pathlib import Path
import secrets
import socket
import stat
import subprocess
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientSession, CookieJar
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization

from gui import application
from gui_login import LoginHost, discover_account, validate_credentials
from gui_funds import Funds, owner_of
from chain_protocol import evm_address, to_hex
from account_keys import N, derive_key, owner_from_master


def test_credentials():
    return {'master_key': secrets.token_hex(32)}


def expected_credentials(payload):
    master = bytes.fromhex(payload['master_key'].strip().removeprefix('0x').removeprefix('0X'))
    desk = derive_key(master, b'desk/ed25519')
    for number in range(256):
        chain = derive_key(master, b'chain/secp256k1/%d' % number)
        if 0 < int.from_bytes(chain, 'big') < N:
            break
    else:
        raise AssertionError('Test master did not derive a chain key')
    key = Ed25519PrivateKey.from_private_bytes(desk)
    return dict(api_key=key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex(),
                desk_seed=desk.hex(), chain_key=chain.hex(), evm_address=to_hex(evm_address(chain)),
                owner=owner_from_master(master))


def secret_values(payload):
    values = expected_credentials(payload)
    return [payload['master_key'], values['desk_seed'], values['chain_key']]


async def test_account_resolver(values):
    # Public account identifiers come from authenticated server discovery.
    # This fake never uses a network or a local account mapping.
    return {'mm_id': 17, 'sender_comp_id': 'TEST-LOCAL'}


class FakeService:
    def __init__(self, cfg, config_dir, state_dir):
        self.cfg, self.config_dir, self.state_dir = cfg, Path(config_dir), Path(state_dir)
        self.prices = NS(allow_daily_reference=False)
        self.connected = False
        self.fix = None
        self.operations, self.tasks, self.job_tasks, self.jobs = {}, {}, {}, {}
        self.closed = False
        self.enqueued = []

    def enqueue(self, request_id, kind, payload):
        row = dict(id=request_id, kind=kind, payload=copy.deepcopy(payload), status='queued')
        self.operations[request_id] = row
        self.enqueued.append(row)
        return row

    def snapshot(self):
        return dict(connected=self.connected, account={'mm_id': self.cfg.get('expected_mm_id')},
                    operations=list(self.operations.values()), jobs=[], orders=[], logs=[])

    async def close(self):
        self.closed = True


class LoginHostTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / 'state'
        self.payload = test_credentials()
        self.expected = expected_credentials(self.payload)
        self.resolved = []
        async def resolver(values):
            self.resolved.append(copy.deepcopy(values))
            return await test_account_resolver(values)
        self.resolver = AsyncMock(side_effect=resolver)
        self.created = []
        def factory(*args):
            service = FakeService(*args)
            self.created.append(service)
            return service
        self.factory = factory
        self.hosts = []

    def host(self, **kwargs):
        kwargs.setdefault('account_resolver', self.resolver)
        host = LoginHost(self.state_dir, service_factory=self.factory, start_background=False, **kwargs)
        self.hosts.append(host)
        return host

    async def asyncTearDown(self):
        for host in self.hosts:
            await host.close()
        self.tmp.cleanup()

    def assert_no_secrets(self, value):
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        for secret in secret_values(self.payload):
            self.assertFalse(secret in text, 'A generated credential was exposed')

    async def test_success_uses_private_temp_files_and_only_enqueues_connection(self):
        host = self.host()
        self.assertTrue(host.login_required)
        self.assert_no_secrets(host.snapshot())
        result = await host.login(self.payload)
        self.assertFalse(host.login_required)
        self.assertEqual(len(self.created), 1)
        service = self.created[0]
        self.assertEqual([row['kind'] for row in service.enqueued], ['connect'])
        self.assertEqual(result['operation_id'], service.enqueued[0]['id'])
        self.assertEqual(service.enqueued[0]['payload'], {})
        self.assertEqual(self.resolver.await_count, 1)
        self.assertEqual(len(self.resolved), 1)
        self.assertNotIn('master_key', self.resolved[0])
        self.assertNotIn(self.payload['master_key'], json.dumps(self.resolved[0]))
        for name, value in self.expected.items():
            self.assertEqual(self.resolved[0][name], value)
        self.assertEqual(service.cfg['expected_mm_id'], 17)
        self.assertEqual(service.cfg['owner'], self.expected['owner'])
        self.assertEqual(service.cfg['expected_evm'], self.expected['evm_address'])
        folder = service.config_dir
        self.assertFalse(folder.is_relative_to(Path(__file__).resolve().parent))
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        files = [path for path in folder.rglob('*') if path.is_file()]
        self.assertTrue(files)
        for path in files:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path.name)
            self.assertNotIn(self.payload['master_key'], path.read_text(errors='replace'), 'Master persisted in a credential file')
        self.assertEqual((folder / 'desk.seed').read_text(), self.expected['desk_seed'])
        self.assertEqual((folder / 'chain.key').read_text(), self.expected['chain_key'])
        fix = json.loads((folder / 'fix.json').read_text())
        self.assertEqual(fix['connection']['api_key'], self.expected['api_key'])
        self.assertEqual(fix['connection']['sender_comp_id'], 'TEST-LOCAL')
        self.assert_no_secrets(result)
        self.assert_no_secrets(host.snapshot())
        self.assert_no_secrets(host.defaults())
        for path in self.state_dir.rglob('*'):
            if path.is_file():
                self.assert_no_secrets(path.read_text(errors='replace'))
        await host.close()
        self.assertTrue(service.closed)
        self.assertFalse(folder.exists())

    async def test_invalid_master_or_extra_fields_never_resolve_an_account_or_create_service(self):
        payloads = [None, {}, {'master_key': ''}, {'master_key': 'not-a-key'},
                    {'master_key': '11' * 31}, {'master_key': '11' * 33},
                    {'master_key': 123}, {'master_key': 'g' * 64},
                    dict(self.payload, sender_comp_id='CLIENT-OVERRIDE'),
                    dict(self.payload, mm_id=17), dict(self.payload, private_key='unused')]
        for payload in payloads:
            with self.subTest(payload_type=type(payload).__name__):
                host = self.host()
                with self.assertRaises(Exception) as caught:
                    await host.login(payload)
                self.assert_no_secrets(str(caught.exception))
                self.assertTrue(host.login_required)
                self.assertFalse(self.created)
                self.assert_no_secrets(host.snapshot())
        self.resolver.assert_not_awaited()

    async def test_master_derivation_matches_existing_account_keys_and_never_returns_master(self):
        for payload in (self.payload, {'master_key': '  0x' + self.payload['master_key'].upper() + '  '}):
            values = validate_credentials(payload)
            for key, expected in self.expected.items():
                self.assertEqual(values[key], expected, key)
            self.assertNotIn('master_key', values)
            self.assertNotIn(self.payload['master_key'], json.dumps(values))
            from quickfix_adapter import load_sdk
            load_sdk()
            from curated_fix.logon import parse_private_key, public_key_hex
            self.assertEqual(public_key_hex(parse_private_key(values['private_key'].encode())), self.expected['api_key'])

    async def test_account_discovery_failure_is_safe_has_no_files_and_can_retry(self):
        resolver = AsyncMock(side_effect=RuntimeError(self.payload['master_key'] + self.expected['desk_seed']))
        host = self.host(account_resolver=resolver)
        with self.assertRaises(Exception) as caught:
            await host.login(self.payload)
        self.assert_no_secrets(str(caught.exception))
        self.assertTrue(host.login_required)
        self.assertFalse(self.created)
        self.assertFalse(self.state_dir.exists(), 'Discovery failure created account state')
        resolver.side_effect = None
        resolver.return_value = {'mm_id': 17, 'sender_comp_id': 'TEST-LOCAL'}
        await host.login(self.payload)
        self.assertFalse(host.login_required)
        self.assertEqual(resolver.await_count, 2)

    async def test_invalid_discovered_account_metadata_never_creates_account_state(self):
        bad = [None, {}, {'mm_id': True, 'sender_comp_id': 'TEST-LOCAL'},
               {'mm_id': 0, 'sender_comp_id': 'TEST-LOCAL'},
               {'mm_id': '17', 'sender_comp_id': 'TEST-LOCAL'},
               {'mm_id': 17}, {'mm_id': 17, 'sender_comp_id': ''},
               {'mm_id': 17, 'sender_comp_id': 'bad\x01sender'}]
        for metadata in bad:
            with self.subTest(metadata_type=type(metadata).__name__):
                resolver = AsyncMock(return_value=metadata)
                host = self.host(account_resolver=resolver)
                with self.assertRaises(Exception) as caught:
                    await host.login(self.payload)
                self.assert_no_secrets(str(caught.exception))
                self.assertTrue(host.login_required)
                self.assertFalse(self.created)
                self.assertFalse(self.state_dir.exists())

    async def test_factory_failure_cleans_credentials_and_allows_retry(self):
        folders = []
        def broken_factory(cfg, folder, state_dir):
            folders.append(Path(folder))
            raise RuntimeError(self.expected['desk_seed'] + ' ' + str(folder))
        host = LoginHost(self.state_dir, service_factory=broken_factory, start_background=False, account_resolver=self.resolver)
        self.hosts.append(host)
        with self.assertRaises(Exception) as caught:
            await host.login(self.payload)
        self.assert_no_secrets(str(caught.exception))
        self.assertNotIn(str(folders[0]), str(caught.exception))
        self.assertTrue(host.login_required)
        self.assertTrue(all(not folder.exists() for folder in folders))
        self.assertFalse((self.state_dir / 'account-binding.json').exists())
        # A fresh host using the same directory must not be poisoned by failure.
        retry = self.host()
        await retry.login(self.payload)
        self.assertFalse(retry.login_required)

    async def test_enqueue_failure_rolls_back_binding_and_closes_partial_service(self):
        created = []
        def broken_factory(*args):
            service = FakeService(*args)
            service.enqueue = Mock(side_effect=RuntimeError(self.expected['chain_key']))
            created.append(service)
            return service
        host = LoginHost(self.state_dir, service_factory=broken_factory, start_background=False, account_resolver=self.resolver)
        self.hosts.append(host)
        with self.assertRaises(Exception) as caught:
            await host.login(self.payload)
        self.assert_no_secrets(str(caught.exception))
        self.assertTrue(host.login_required)
        self.assertTrue(created[0].closed)
        self.assertFalse(created[0].config_dir.exists())
        self.assertFalse((self.state_dir / 'account-binding.json').exists())
        await self.host().login(self.payload)

    async def test_cleanup_failure_still_removes_secret_files_and_returns_safe_error(self):
        created = []
        def broken_factory(*args):
            service = FakeService(*args)
            service.enqueue = Mock(side_effect=RuntimeError('enqueue failed'))
            service.store = NS(close=Mock(side_effect=RuntimeError(self.expected['desk_seed'])))
            created.append(service)
            return service
        host = LoginHost(self.state_dir, service_factory=broken_factory, start_background=False, account_resolver=self.resolver)
        self.hosts.append(host)
        with self.assertRaises(Exception) as caught:
            await host.login(self.payload)
        self.assert_no_secrets(str(caught.exception))
        self.assertTrue(host.login_required)
        self.assertFalse(created[0].config_dir.exists(), 'Credential directory survived failed initialization cleanup')
        self.assertFalse((self.state_dir / 'account-binding.json').exists())

    async def test_state_binding_rejects_different_account_and_allows_same_account(self):
        first = self.host()
        await first.login(self.payload)
        await first.close()
        second = self.host()
        changed = test_credentials()
        with self.assertRaises(Exception):
            await second.login(changed)
        self.assertTrue(second.login_required)
        self.assertEqual(len(self.created), 1)
        await second.login(self.payload)
        self.assertFalse(second.login_required)
        binding = (self.state_dir / 'account-binding.json').read_text()
        self.assert_no_secrets(binding)

    async def test_unbound_existing_trading_state_is_not_adopted_by_browser_login(self):
        self.state_dir.mkdir(parents=True)
        (self.state_dir / 'gui-state.json').write_text(json.dumps({'orders': {'existing': {'owner': 'another-account'}}}))
        host = self.host()
        with self.assertRaises(Exception):
            await host.login(self.payload)
        self.assertTrue(host.login_required)
        self.assertFalse(self.created)

    async def test_failed_async_connect_retries_without_new_keys_or_service(self):
        host = self.host()
        await host.login(self.payload)
        service = self.created[0]
        folder = service.config_dir
        service.enqueued[0].update(status='failed', error='Connection unavailable')
        original_files = {path.name for path in folder.iterdir()}
        retry = host.enqueue('retry-connection', 'connect', {})
        self.assertEqual(retry['kind'], 'connect')
        self.assertEqual(len(self.created), 1)
        self.assertEqual({path.name for path in folder.iterdir()}, original_files)
        self.assertFalse(host.login_required)
        with self.assertRaises(Exception):
            await host.login(self.payload)
        await host.close()
        self.assertFalse(folder.exists())

    async def test_configured_service_flow_is_preserved_without_login_or_switching(self):
        configured = FakeService({'expected_mm_id': 17}, Path(self.tmp.name), self.state_dir)
        host = self.host(service=configured)
        self.assertFalse(host.login_required)
        self.assertEqual(host.enqueue('manual-connect', 'connect', {})['kind'], 'connect')
        self.assertEqual(host.snapshot()['account']['mm_id'], 17)
        with self.assertRaises(Exception):
            await host.login(self.payload)
        self.assertFalse(self.created)
        await host.close()
        self.assertTrue(configured.closed)

    async def test_concurrent_login_attempts_install_only_one_service(self):
        host = self.host()
        results = await asyncio.gather(host.login(self.payload), host.login(self.payload), return_exceptions=True)
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        self.assertEqual(sum(isinstance(result, Exception) for result in results), 1)
        self.assertEqual(len(self.created), 1)
        self.assertEqual(len(self.created[0].enqueued), 1)

    async def test_temp_desk_seed_uses_validated_owner_without_master_seed(self):
        host = self.host()
        await host.login(self.payload)
        service = self.created[0]
        funds = Funds(service.cfg, service.config_dir, lambda: None)
        fake = NS(connected=False, session=None, close=AsyncMock())
        async def connect(url):
            self.assertEqual(url, 'wss://desk.testnet.curated.finance')
            fake.connected = True
        async def login(seed, owner=None, owner_source=None):
            self.assertTrue(seed.hex() == self.expected['desk_seed'])
            self.assertEqual(owner, self.expected['owner'])
            self.assertEqual(owner_source, 'explicit login owner')
            fake.session = {'mm_id': 17, 'scopes': []}
        fake.connect, fake.login = AsyncMock(side_effect=connect), AsyncMock(side_effect=login)
        funds.client = fake
        self.assertFalse(list(service.config_dir.glob('*.master.seed')))
        await funds.connect()
        self.assertEqual(fake.connect.await_count, 1)
        self.assertEqual(fake.login.await_count, 1)


class AccountDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def fixture(self, keys=None, session=None):
        payload = test_credentials()
        values = validate_credentials(payload)
        if keys is None:
            keys = [dict(key_id='ff' * 32, revoked=False, fix_comp_id='OTHER-ACCOUNT'),
                    dict(key_id='0x' + values['api_key'].upper(), revoked=False, fix_comp_id='REGISTERED-SENDER')]
        events = []
        async def connect(url):
            events.append(('connect', url))
        async def login(seed, **kwargs):
            events.append(('login', seed, kwargs))
            return {'mm_id': 41, 'scopes': ['read']} if session is None else session
        async def call(method, params):
            events.append(('call', method, params))
            return keys
        async def close():
            events.append(('close',))
        client = NS(connect=AsyncMock(side_effect=connect), login=AsyncMock(side_effect=login),
                    call=AsyncMock(side_effect=call), close=AsyncMock(side_effect=close))
        return payload, values, client, events

    async def test_authenticated_discovery_selects_exact_derived_key_and_server_account(self):
        payload, values, client, events = self.fixture()
        with patch('gui_login.DeskClient', return_value=client):
            result = await discover_account(values)
        self.assertEqual(result, {'mm_id': 41, 'sender_comp_id': 'REGISTERED-SENDER'})
        self.assertEqual([event[0] for event in events], ['connect', 'login', 'call', 'close'])
        client.connect.assert_awaited_once_with('wss://desk.testnet.curated.finance')
        self.assertEqual(client.login.await_args.args, (bytes.fromhex(values['desk_seed']),))
        self.assertEqual(client.login.await_args.kwargs['owner'], values['owner'])
        client.call.assert_awaited_once_with('mm_listApiKeys', {})
        self.assertNotIn(bytes.fromhex(payload['master_key']), client.login.await_args.args)
        self.assertNotIn(payload['master_key'], json.dumps(result))
        client.close.assert_awaited_once()

    async def test_missing_ambiguous_revoked_or_unregistered_key_fails_without_guessing(self):
        payload, values, client, events = self.fixture()
        valid = dict(key_id=values['api_key'], revoked=False, fix_comp_id='REGISTERED-SENDER')
        variants = [None, {}, [], [dict(valid, key_id='ff' * 32)], [valid, valid],
                    [dict(valid, revoked=True)], [dict(valid, fix_comp_id=None)],
                    [dict(valid, fix_comp_id='')], [dict(valid, fix_comp_id='bad\x01sender')]]
        for listing in variants:
            with self.subTest(list_type=type(listing).__name__):
                client.call = AsyncMock(return_value=listing)
                client.close.reset_mock()
                with patch('gui_login.DeskClient', return_value=client):
                    with self.assertRaises(Exception) as caught:
                        await discover_account(values)
                for secret in secret_values(payload):
                    self.assertNotIn(secret, str(caught.exception))
                client.close.assert_awaited_once()

    async def test_discovery_errors_never_echo_credentials_and_always_close(self):
        for failure in ('connect', 'login', 'call'):
            payload, values, client, events = self.fixture()
            getattr(client, failure).side_effect = RuntimeError(' '.join(secret_values(payload)))
            client.close.side_effect = RuntimeError(values['desk_seed'])
            with self.subTest(stage=failure), patch('gui_login.DeskClient', return_value=client):
                with self.assertRaises(Exception) as caught:
                    await discover_account(values)
                for secret in secret_values(payload):
                    self.assertNotIn(secret, str(caught.exception))
                client.close.assert_awaited_once()

    async def test_invalid_authenticated_session_cannot_supply_account_identity(self):
        for session in ({}, {'mm_id': True}, {'mm_id': 0}, {'mm_id': '41'}):
            payload, values, client, events = self.fixture(session=session)
            with self.subTest(session_type=type(session.get('mm_id')).__name__), patch('gui_login.DeskClient', return_value=client):
                with self.assertRaises(Exception):
                    await discover_account(values)
                client.close.assert_awaited_once()


class LoginBrowserTests(unittest.TestCase):
    def test_login_submission_clears_secrets_and_never_uses_browser_storage(self):
        script = r'''
const fs=require('fs'), vm=require('vm'), assert=require('assert'), crypto=require('crypto');
const source=fs.readFileSync('gui_assets/app.js','utf8');
for(const word of ['localStorage','sessionStorage','indexedDB','document.cookie'])
  assert.ok(!source.includes(word),'Browser persistence API present');
const start=source.indexOf('function clearLoginSecrets'), end=source.indexOf('async function request(');
assert.ok(start>=0 && end>start,'Login function boundaries missing');
const code=source.slice(start,end);
(async()=>{
 for(const mode of ['success','rejected','network-error']){
  const canary=crypto.randomBytes(32).toString('hex');
  const fields={
   'login-master-key':{value:canary},
   'login-submit':{disabled:false,textContent:'Sign in & connect'},
   'login-error':{textContent:''},
   'login-form':{reset:()=>{fields['login-master-key'].value='';}}
  };
  let sent=0, refreshed=0;
  const context={ $:id=>{assert.ok(id in fields,'Unexpected additional login field: '+id);return fields[id];}, csrf:'csrf-test',
   fetch:async(url,options)=>{
    sent++;assert.strictEqual(url,'/api/login');assert.strictEqual(options.method,'POST');
    assert.strictEqual(options.headers['X-CSRF-Token'],'csrf-test');
    assert.strictEqual(fields['login-master-key'].value,'','Master retained in field before send');
    const body=JSON.parse(options.body);
    assert.deepStrictEqual(Object.keys(body),['master_key'],'Login asked for derived credentials');
    assert.strictEqual(body.master_key,canary,'Wrong master payload');
    if(mode==='network-error')throw Error('Network unavailable');
    return {ok:mode!=='rejected',json:async()=>mode==='rejected'?{error:'Login rejected'}:{operation_id:'op',status:'queued'}};
   },
   refresh:async()=>{refreshed++;},toast:message=>assert.ok(!message.includes(canary),'Secret in toast'),
   console:new Proxy({}, {get:()=>()=>{throw Error('Unexpected browser logging');}})
  };
  for(const key of ['localStorage','sessionStorage','indexedDB'])
   Object.defineProperty(context,key,{get:()=>{throw Error('Browser storage accessed');}});
  vm.createContext(context);vm.runInContext(code,context);await context.submitLogin();
  assert.strictEqual(sent,1);assert.strictEqual(fields['login-master-key'].value,'','Master retained after completion');
  assert.strictEqual(fields['login-submit'].disabled,false);
  assert.ok(!fields['login-error'].textContent.includes(canary),'Secret in error message');
  assert.strictEqual(refreshed,mode==='success'?1:0);
 }
})().catch(error=>{console.error(error.stack);process.exitCode=1;});
'''
        completed = subprocess.run(['node', '-e', script], cwd=Path(__file__).resolve().parent,
                                   capture_output=True, text=True, timeout=10)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)


class LoginHttpTests(unittest.IsolatedAsyncioTestCase):
    async def test_login_requires_local_cookie_origin_csrf_and_never_echoes_secrets(self):
        payload = test_credentials()
        with tempfile.TemporaryDirectory() as tmp:
            created = []
            def factory(*args):
                service = FakeService(*args)
                created.append(service)
                return service
            host = LoginHost(Path(tmp) / 'state', service_factory=factory, start_background=False, account_resolver=test_account_resolver)
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            server = TestServer(application(host, port), port=port)
            await server.start_server()
            url = f'http://127.0.0.1:{port}'
            captured_logs = io.StringIO()
            handler = logging.StreamHandler(captured_logs)
            logging.getLogger().addHandler(handler)
            try:
                async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as client:
                    response = await client.post(url + '/api/login', json=payload)
                    self.assertEqual(response.status, 403)
                    await response.release()
                    response = await client.get(url + '/')
                    cookie = response.cookies[f'curated_gui_{port}']
                    self.assertTrue(cookie['httponly'])
                    self.assertEqual(cookie['samesite'], 'Strict')
                    await response.release()
                    response = await client.get(url + '/api/bootstrap')
                    bootstrap = await response.json()
                    self.assertTrue(bootstrap['login_required'])
                    csrf = bootstrap['csrf']
                    for headers in ({}, {'Origin': 'https://evil.invalid', 'X-CSRF-Token': csrf},
                                    {'Origin': url, 'X-CSRF-Token': 'wrong'},
                                    {'Origin': url, 'X-CSRF-Token': csrf, 'Host': 'evil.invalid'}):
                        response = await client.post(url + '/api/login', json=payload, headers=headers)
                        self.assertEqual(response.status, 403)
                        text = await response.text()
                        self.assertTrue(all(secret not in text for secret in secret_values(payload)))
                    self.assertFalse(created)
                    def failing_factory(*args):
                        raise RuntimeError(payload['master_key'])
                    host.service_factory = failing_factory
                    response = await client.post(url + '/api/login', json=payload,
                        headers={'Origin': url, 'X-CSRF-Token': csrf})
                    self.assertEqual(response.status, 400)
                    text = await response.text()
                    self.assertTrue(all(secret not in text for secret in secret_values(payload)))
                    self.assertTrue(host.login_required)
                    host.service_factory = factory
                    response = await client.post(url + '/api/login', json=payload,
                        headers={'Origin': url, 'X-CSRF-Token': csrf})
                    self.assertEqual(response.status, 202)
                    self.assertEqual(response.headers['Cache-Control'], 'no-store')
                    result = await response.text()
                    self.assertTrue(all(secret not in result for secret in secret_values(payload)))
                    response = await client.get(url + '/api/state')
                    result = await response.text()
                    self.assertTrue(all(secret not in result for secret in secret_values(payload)))
                    self.assertFalse(json.loads(result)['login_required'])
                    self.assertEqual([op['kind'] for op in created[0].enqueued], ['connect'])
                    self.assertTrue(all(secret not in captured_logs.getvalue() for secret in secret_values(payload)))
            finally:
                logging.getLogger().removeHandler(handler)
                await server.close()
                await host.close()

    async def test_two_ports_keep_independent_sessions_in_one_browser_cookie_jar(self):
        with tempfile.TemporaryDirectory() as tmp:
            hosts, servers, urls, cookies = [], [], [], []
            try:
                # Start each server before selecting the next port so they are
                # distinct, just as two local terminal instances would be.
                for number in range(2):
                    host = LoginHost(Path(tmp) / f'state-{number}',
                                     service_factory=FakeService, start_background=False)
                    hosts.append(host)
                    with socket.socket() as sock:
                        sock.bind(('127.0.0.1', 0))
                        port = sock.getsockname()[1]
                    server = TestServer(application(host, port), port=port)
                    servers.append(server)
                    await server.start_server()
                    urls.append(f'http://127.0.0.1:{port}')
                    cookies.append(f'curated_gui_{port}')
                async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as client:
                    for url, cookie_name in zip(urls, cookies):
                        async with client.get(url + '/') as response:
                            self.assertEqual(response.status, 200)
                            self.assertIn(cookie_name, response.cookies)
                    self.assertEqual(set(cookies), {cookie.key for cookie in client.cookie_jar})
                    csrf = []
                    for url in urls:
                        async with client.get(url + '/api/bootstrap') as response:
                            self.assertEqual(response.status, 200)
                            data = await response.json()
                            self.assertTrue(data['login_required'])
                            csrf.append(data['csrf'])
                        async with client.get(url + '/api/state') as response:
                            self.assertEqual(response.status, 200)
                            self.assertTrue((await response.json())['login_required'])
                    self.assertNotEqual(csrf[0], csrf[1])
                    # Per-port cookies must not weaken the existing origin
                    # and CSRF isolation between the two local instances.
                    async with client.post(urls[0] + '/api/login', json={},
                            headers={'Origin': urls[0], 'X-CSRF-Token': csrf[1]}) as response:
                        self.assertEqual(response.status, 403)
                    async with client.post(urls[0] + '/api/login', json={},
                            headers={'Origin': urls[1], 'X-CSRF-Token': csrf[0]}) as response:
                        self.assertEqual(response.status, 403)
            finally:
                for server in reversed(servers):
                    await server.close()
                for host in reversed(hosts):
                    await host.close()


if __name__ == '__main__':
    unittest.main()
