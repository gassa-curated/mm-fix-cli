"""Exact-unit funding through the supplied desk SDK and current testnet codec."""
import asyncio
from decimal import Decimal
from pathlib import Path
import sys
import time

SDK = Path(__file__).resolve().parent / 'upstream/mm-desk-cli'
sys.path.insert(0, str(SDK))
from account_keys import resolve_owner
from chain_ops import Rpc, RpcError, balance_query, load_chain_key, owner_of, prepare_deposit, receipt, simulate
from chain_protocol import evm_address, to_hex
from mm_desk import Client, load_seed
from funding_compat import install
install()


def units(raw, decimals):
    value = str(int(raw)).rjust(decimals + 1, '0')
    return (value[:-decimals] + '.' + value[-decimals:]).rstrip('0').rstrip('.') if decimals else value


def raw_amount(amount, decimals):
    import re
    if not isinstance(amount, str) or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', amount) or len(amount) > 80:
        raise ValueError('Amount must be a positive decimal string')
    whole, _, fraction = amount.partition('.')
    if len(fraction) > decimals:
        raise ValueError(f'This token accepts at most {decimals} decimal places')
    raw = int(whole) * 10 ** decimals + int(fraction.ljust(decimals, '0') or '0')
    if not 0 < raw < 2 ** 128:
        raise ValueError('Amount is outside the supported range')
    return raw


class Funds:
    def __init__(self, cfg, config_dir, save):
        self.cfg, self.folder, self.save = cfg, config_dir, save
        self.client = Client(timeout=20)
        self.owner = cfg['owner']
        self.network = cfg['network']
        if cfg['desk_url'] != 'wss://desk.testnet.curated.finance' or self.network['rpc_url'] != 'https://rpc.testnet.curated.finance' or self.network['chain_id'] != 111111111111:
            raise ValueError('This GUI is restricted to the configured Curated testnet')
        self.rpc = Rpc(self.network['rpc_url'], self.owner, timeout=20)
        self.tokens, self.balances, self.wallet = {}, [], {}
        self.updated = None
        self.balances_started_monotonic = None
        self.balances_snapshot_started_monotonic = None
        self.balances_updated_monotonic = None
        self.lock = asyncio.Lock()

    def key(self):
        key = load_chain_key(key_file=self.folder / self.cfg['chain_key_file'])
        if owner_of(key) != self.owner or to_hex(evm_address(key)) != self.cfg['expected_evm']:
            raise ValueError('Chain key does not match the configured wallet')
        return key

    async def connect(self):
        if self.client.connected and self.client.session:
            return
        await self.client.connect(self.cfg['desk_url'])
        path = self.folder / self.cfg['desk_seed_file']
        seed = load_seed(str(path), False)
        owner, source = resolve_owner(seed, seed_file=path,
                                      owner=self.owner if self.cfg.get('explicit_login_owner') else None)
        if owner != self.owner:
            raise ValueError('Desk seed and chain wallet do not match')
        await self.client.login(seed, owner=owner, owner_source=source)
        del seed
        if self.client.session['mm_id'] != self.cfg['expected_mm_id']:
            await self.client.close()
            raise ValueError('Unexpected trading account')
        key = self.key()
        del key

    async def refresh(self, wallet=True):
        await self.connect()
        if not self.tokens:
            listing = await self.client.call('mm_listTokens', {})
            self.tokens = await self.client.call('mm_getTokens', {'tokens': [x['token'] for x in listing['tokens']]})
        started = time.monotonic()
        self.balances_started_monotonic = started
        balances = await self.client.call('mm_balances', {})
        # Publish the marker only with the corresponding successful response.
        # Concurrent refreshes must not let an older request overwrite a newer
        # already-applied snapshot.
        previous = getattr(self, 'balances_snapshot_started_monotonic', None)
        if previous is None or started >= previous:
            self.balances = balances
            self.balances_snapshot_started_monotonic = started
            self.balances_updated_monotonic = time.monotonic()
        if wallet:
            result = await asyncio.to_thread(balance_query, self.owner, self.network['rpc_url'], 1000, 20)
            if not result['pagination_complete'] or result['possibly_partial'] or result['malformed_leaf_count']:
                raise ValueError('Wallet balance query is incomplete')
            self.wallet = {x['token']: x['raw'] for x in result['balances']}
        self.updated = time.time()
        return self.rows()

    def rows(self):
        desk = {x['token']: x for x in self.balances}
        return [dict(token=token, symbol=meta['symbol'], decimals=meta['decimals'],
                     available=units(desk.get(token, {}).get('available', 0), meta['decimals']),
                     reserved=units(desk.get(token, {}).get('reserved', 0), meta['decimals']),
                     wallet=units(self.wallet.get(token, 0), meta['decimals']),
                     available_raw=str(desk.get(token, {}).get('available', 0)))
                for token, meta in sorted(self.tokens.items(), key=lambda kv: kv[1]['symbol'])]

    def available(self, token):
        row = next((x for x in self.rows() if x['token'] == token), None)
        return Decimal(row['available']) if row else Decimal(0)

    async def preview(self, payload):
        async with self.lock:
            await self.refresh()
            direction, token = payload['direction'], payload['token']
            if direction not in ('deposit', 'withdraw') or token not in self.tokens:
                raise ValueError('Unknown transfer direction or asset')
            raw = raw_amount(payload['amount'], self.tokens[token]['decimals'])
            balance = (int(self.wallet.get(token, 0)) if direction == 'deposit' else
                       next((int(x['available']) for x in self.balances if x['token'] == token), 0))
            if raw > balance:
                raise ValueError('Amount exceeds available balance')
            result = dict(direction=direction, token=token, symbol=self.tokens[token]['symbol'],
                          amount=units(raw, self.tokens[token]['decimals']), amount_raw=str(raw),
                          owner=self.owner, evm_address=self.cfg['expected_evm'],
                          mm_id=self.cfg['expected_mm_id'], network='Curated testnet',
                          simulation='not_applicable' if direction == 'withdraw' else 'pending')
            if direction == 'deposit':
                key = self.key()
                try:
                    tx, info = await asyncio.to_thread(prepare_deposit, key, token, raw, self.rpc, self.network)
                finally:
                    del key
                await asyncio.to_thread(simulate, self.rpc, tx)
                result.update(simulation='passed', pool_owner=self.network['pool_owner'], spot_contract=self.network['spot_contract'])
            elif 'withdraw' not in self.client.session.get('scopes', []):
                raise ValueError('This desk key has no withdrawal permission')
            return result

    async def submit(self, preview, operation):
        async with self.lock:
            await self.refresh()
            token, raw = preview['token'], int(preview['amount_raw'])
            operation.update(transfer=dict(preview))
            if preview['direction'] == 'deposit':
                key = self.key()
                try:
                    tx, info = await asyncio.to_thread(prepare_deposit, key, token, raw, self.rpc, self.network)
                finally:
                    del key
                await asyncio.to_thread(simulate, self.rpc, tx)
                operation.update(txhash=info['txhash'], receiver_leaf=info['receiver_leaf'], phase='submitting')
                self.save()
                reply = await asyncio.to_thread(self.rpc.call, 'mempool_sendTransaction', {'transaction': to_hex(tx.postcard())})
                if not isinstance(reply, dict) or reply.get('hash') != info['txhash']:
                    raise RuntimeError('Submission outcome unknown; inspect the recorded hash before any new transfer')
            else:
                if self.available(token) < Decimal(preview['amount']):
                    raise ValueError('Available balance changed since preview')
                operation['phase'] = 'submitting'
                self.save()
                reply = await self.client.call('mm_withdraw', {'token': token, 'amount': str(raw), 'to': self.owner})
                operation['submission'] = reply
                if isinstance(reply, dict) and reply.get('pool_request_id') is not None:
                    operation['pool_request_id'] = reply['pool_request_id']
                    self.save()
                if isinstance(reply, dict) and reply.get('status') == 'rejected':
                    operation['phase'] = 'rejected'
                    self.save()
                    raise ValueError('Withdrawal rejected: ' + str(reply.get('detail') or reply.get('code')))
                if not isinstance(reply, dict) or reply.get('status') not in ('accepted', 'pending') or reply.get('pool_request_id') is None:
                    raise RuntimeError('Withdrawal response requires reconciliation: ' + str(reply))
            operation['phase'] = 'confirming'
            self.save()
            await self.reconcile(operation)

    async def reconcile(self, operation, timeout=180):
        transfer = operation['transfer']
        if transfer['direction'] == 'withdraw' and 'pool_request_id' not in operation:
            request_id = (operation.get('submission') or {}).get('pool_request_id')
            if request_id is not None:
                operation['pool_request_id'] = request_id
                self.save()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await self.connect()
            if transfer['direction'] == 'deposit':
                rows = await self.client.call('mm_deposits', {})
                matched = [x for x in rows if x.get('txhash') == operation.get('txhash')]
                if matched:
                    row = matched[0]
                    if row.get('depositor') != self.owner or row['token'] != transfer['token'] or int(row['amount']) != int(transfer['amount_raw']) or row.get('leaf_address') != operation['receiver_leaf']:
                        raise RuntimeError('Deposit record does not match the submitted transfer')
                    operation['ledger_record'] = row
                    ready = row['state'] in ('credited', 'attributed')
                else:
                    ready = False
            else:
                if 'pool_request_id' not in operation:
                    raise RuntimeError('Withdrawal outcome is unknown; no request identifier was received')
                rows = await self.client.call('mm_withdrawals', {})
                matched = [x for x in rows if str(x.get('pool_request_id')) == str(operation['pool_request_id'])]
                ready = False
                if matched:
                    row = matched[0]
                    if row.get('token') != transfer['token'] or int(row.get('amount', -1)) != int(transfer['amount_raw']) or row.get('to') != self.owner:
                        raise RuntimeError('Withdrawal record does not match the requested asset, amount and wallet')
                    payout = row.get('payout') or {}
                    if row.get('state') in ('failed', 'rejected', 'cancelled', 'abandoned', 'incident') or payout.get('state') in ('failed', 'rejected'):
                        raise RuntimeError('Withdrawal failed: ' + str(row.get('state')))
                    operation['ledger_record'] = row
                    if payout.get('txhash'):
                        operation['txhash'] = payout['txhash']
                        ready = True
            if operation.get('txhash'):
                try:
                    value = await asyncio.to_thread(receipt, self.rpc, operation['txhash'])
                except RpcError as exc:
                    if exc.code not in (-32011, 700005):
                        raise
                    value = None
                if value and value.get('tx_status') in ('Failed', 'Conflicted'):
                    raise RuntimeError('Chain transaction ' + value['tx_status'])
                if ready and value and value.get('tx_status') == 'Finalized':
                    operation['phase'] = 'credited' if transfer['direction'] == 'deposit' else 'finalized'
                    operation['receipt'] = value
                    self.save()
                    await self.refresh()
                    return
            self.save()
            await asyncio.sleep(3)
        raise TimeoutError('Transfer is still awaiting confirmation. Use Reconcile; do not submit it again.')
