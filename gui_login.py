"""Session-only local credential login; never writes credentials to the repo."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import uuid

from gui_core import Service
from gui_funds import evm_address, owner_of, to_hex
from account_keys import N, derive_key
from mm_desk import Client as DeskClient, public_hex

HERE = Path(__file__).resolve().parent


class LoginError(ValueError):
    """Messages are deliberately safe to return to a browser."""


def validate_credentials(payload):
    if not isinstance(payload, dict) or set(payload) != {'master_key'}:
        raise LoginError('Enter only your master key.')
    value = payload['master_key']
    if not isinstance(value, str):
        raise LoginError('Master key must contain 64 hexadecimal characters.')
    value = value.strip().removeprefix('0x').removeprefix('0X')
    if not re.fullmatch(r'[0-9a-fA-F]{64}', value):
        raise LoginError('Master key must contain 64 hexadecimal characters.')
    try:
        master = bytes.fromhex(value)
        desk = derive_key(master, b'desk/ed25519')
        for index in range(256):
            chain = derive_key(master, b'chain/secp256k1/%d' % index)
            if 0 < int.from_bytes(chain, 'big') < N:
                break
        else:
            raise ValueError('No valid derived chain key')
        return dict(api_key=public_hex(desk), private_key=desk.hex(), desk_seed=desk.hex(),
                    chain_key=chain.hex(), evm_address=to_hex(evm_address(chain)).lower(),
                    owner=owner_of(chain).lower())
    except Exception:
        raise LoginError('Unable to derive account credentials from this master key.') from None


def validate_account(account):
    if not isinstance(account, dict) or type(account.get('mm_id')) is not int or account['mm_id'] <= 0:
        raise LoginError('The Desk did not return a valid trading account.')
    sender = account.get('sender_comp_id')
    if not isinstance(sender, str) or not sender.strip() or not re.fullmatch(r'[ -~]+', sender):
        raise LoginError('This account key has no valid registered FIX SenderCompID.')
    return dict(mm_id=account['mm_id'], sender_comp_id=sender)


async def discover_account(values):
    """Authenticate with derived credentials and read the key's FIX registration."""
    client = DeskClient(timeout=15)
    try:
        await client.connect('wss://desk.testnet.curated.finance')
        session = await client.login(bytes.fromhex(values['desk_seed']), owner=values['owner'],
                                     owner_source='derived from master key')
        keys = await client.call('mm_listApiKeys', {})
        if not isinstance(keys, list):
            raise LoginError('The Desk returned an invalid API-key registration list.')
        matches = [key for key in keys if isinstance(key, dict) and isinstance(key.get('key_id'), str)
                   and key['key_id'].removeprefix('0x').removeprefix('0X').lower() == values['api_key']]
        if len(matches) != 1 or matches[0].get('revoked') is not False:
            raise LoginError('The derived account key is not active in the Desk registration.')
        return validate_account(dict(mm_id=session.get('mm_id') if isinstance(session, dict) else None,
                                     sender_comp_id=matches[0].get('fix_comp_id')))
    except LoginError:
        raise
    except Exception:
        raise LoginError('Unable to authenticate or discover this account. Check the master key and testnet connection.') from None
    finally:
        try:
            await client.close()
        except Exception:
            pass


def write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())


class LoginHost:
    def __init__(self, state_dir, service=None, *, service_factory=None, account_resolver=None, start_background=True):
        self.state_dir = Path(state_dir)
        self.service = service
        self.service_factory = service_factory or Service
        self.account_resolver = account_resolver or discover_account
        self.start_background = start_background
        self._tasks = []
        self._temporary = None
        self._login_lock = asyncio.Lock()

    @property
    def login_required(self):
        return self.service is None

    def defaults(self):
        return {'allow_daily_reference': bool(self.service and self.service.prices.allow_daily_reference)}

    def snapshot(self):
        if self.service is not None:
            return dict(self.service.snapshot(), login_required=False)
        return dict(login_required=True, connected=False, account=None, sessions={}, markets=[],
                    balances=[], orders=[], operations=[], jobs=[], profiles={}, logs=[], external_prices=[])

    def enqueue(self, *args, **kwargs):
        if self.service is None:
            raise LoginError('Sign in before using account actions.')
        return self.service.enqueue(*args, **kwargs)

    def start(self):
        if self.service and self.start_background and not self._tasks:
            self._tasks = [asyncio.create_task(self.service.poll()), asyncio.create_task(self.service.prices.poll())]

    def _binding(self, values):
        identity = {name: values[name] for name in ('sender_comp_id', 'api_key', 'mm_id', 'evm_address', 'owner')}
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        binding = self.state_dir / 'account-binding.json'
        if binding.exists():
            try:
                saved = json.loads(binding.read_text())
            except Exception:
                raise LoginError('This state directory has an invalid account binding. Use a separate state directory.') from None
            if saved.get('identity_sha256') != digest:
                raise LoginError('This state directory belongs to another account. Use a separate --state-dir.')
        elif any((self.state_dir / name).exists() for name in ('gui-state.sqlite3', 'gui-state.json')):
            raise LoginError('Existing account state has no login binding. Use its original configuration or a separate --state-dir.')
        return binding, digest

    async def login(self, payload):
        async with self._login_lock:
            if self.service is not None:
                raise LoginError('This server is already configured. Restart it to use another account.')
            values = validate_credentials(payload)
            try:
                values.update(validate_account(await self.account_resolver(values)))
                return await self._initialize(values)
            except LoginError:
                raise
            except Exception:
                raise LoginError('The local account session could not be initialized. Check the master key and try again.') from None
            finally:
                values.clear()

    async def _initialize(self, values):
        binding, digest = self._binding(values)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        state_names = ('gui-state.sqlite3', 'gui-state.sqlite3-wal', 'gui-state.sqlite3-shm')
        existed = {name for name in state_names if (self.state_dir / name).exists()}
        temporary = tempfile.TemporaryDirectory(prefix='curated-login-')
        folder = Path(temporary.name)
        candidate = None
        created_binding = False
        try:
            write_private(folder / 'fix.key', values['private_key'])
            write_private(folder / 'desk.seed', values['desk_seed'])
            write_private(folder / 'chain.key', values['chain_key'])
            fix = json.loads((HERE / 'config.example.json').read_text())
            fix['connection'].update(sender_comp_id=values['sender_comp_id'], api_key=values['api_key'],
                private_key_file='fix.key', ca_file=str(HERE / 'upstream/examples/python/testnet-fix-gateway.crt'))
            fix.update(fix_config_file=None, fix_python_path=None)
            write_private(folder / 'fix.json', json.dumps(fix))
            cfg = json.loads((HERE / 'gui.example.json').read_text())
            cfg.update(fix_config='fix.json', desk_seed_file='desk.seed', chain_key_file='chain.key',
                expected_mm_id=values['mm_id'], expected_evm=values['evm_address'], owner=values['owner'],
                explicit_login_owner=True)
            candidate = self.service_factory(cfg, folder, self.state_dir)
            if not binding.exists():
                write_private(binding, json.dumps({'version': 1, 'identity_sha256': digest}))
                created_binding = True
            operation = candidate.enqueue('login-' + str(uuid.uuid4()), 'connect', {})
            self.service, self._temporary = candidate, temporary
            self.start()
            return {'operation_id': operation['id'], 'status': operation['status']}
        except Exception:
            self.service = None
            self._temporary = None
            if candidate is not None:
                try:
                    await candidate.close()
                except Exception:
                    pass
                store = getattr(candidate, 'store', None)
                if store is not None:
                    try:
                        store.close()
                    except Exception:
                        pass
            temporary.cleanup()
            if created_binding:
                binding.unlink(missing_ok=True)
            for name in state_names:
                if name not in existed:
                    (self.state_dir / name).unlink(missing_ok=True)
            raise LoginError('The local account session could not be initialized. Check the master key and try again.') from None

    async def close(self):
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        try:
            if self.service is not None:
                await self.service.close()
        finally:
            if self._temporary is not None:
                self._temporary.cleanup()
                self._temporary = None
