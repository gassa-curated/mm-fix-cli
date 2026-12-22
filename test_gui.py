"""Checks for precision, job ownership, durable idempotency and local API access."""
import asyncio
from decimal import Decimal
from pathlib import Path
import socket
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from aiohttp import ClientSession, CookieJar
from aiohttp.test_utils import TestServer
from gui import application
from gui_core import Service
from gui_funds import Funds, raw_amount, units
from gui_strategies import ladder, validate_settings, reference_for, cleanup

HERE = Path(__file__).resolve().parent
CONFIG = dict(desk_url='wss://desk.testnet.curated.finance', owner='0x'+'11'*20,
              expected_mm_id=4, expected_evm='0x'+'22'*20,
              network=dict(rpc_url='https://rpc.testnet.curated.finance',chain_id=111111111111),
              fix_config='none.json')


class PrecisionTests(unittest.TestCase):
    def test_large_amount_round_trip_without_float(self):
        for amount, decimals in [('1000000000000000000.000001',6),('999999999.999999999999999999',18),('1',0)]:
            self.assertEqual(units(raw_amount(amount,decimals),decimals),amount)
        for invalid in ('NaN','Infinity','-1','0','1e9','0.0000001'):
            with self.assertRaises(ValueError): raw_amount(invalid,6)

    def test_depth_handles_minimum_notional(self):
        m=SimpleNamespace(tick=Decimal('.01'),lot=Decimal('.1'),maker_fee_bps=Decimal(10),min_notional=Decimal(1),symbol='a_b')
        p=validate_settings(dict(symbols=['a_b']))
        rows=ladder(m,Decimal(100),p,bid=Decimal(99),ask=Decimal(101))
        self.assertEqual(len(rows),6)
        for r in rows:
            self.assertGreaterEqual(Decimal(r['notional']),1)
            self.assertEqual(Decimal(r['quantity'])%m.lot,0)

    def test_empty_book_uses_external_price_and_stale_book_waits(self):
        import time
        m=SimpleNamespace(market_id='id',symbol='a_b',paused=False)
        prices=SimpleNamespace(get=Mock(return_value=Decimal(100)))
        s=SimpleNamespace(books={'id':SimpleNamespace(updated=time.monotonic(),bids={},asks={})},book_errors={},open_orders=lambda owner=None:[],prices=prices)
        p=validate_settings(dict(symbols=['a_b']))
        self.assertEqual(reference_for(s,m,p),(Decimal(100),None,None))
        prices.get.side_effect=ValueError('External price stale')
        with self.assertRaisesRegex(ValueError,'stale'): reference_for(s,m,p)
        s.books['id'].updated=0
        with self.assertRaisesRegex(ValueError,'fresh'): reference_for(s,m,p)

    def test_invalid_configuration_rejected(self):
        for values in [dict(reference_mode='fixed'),dict(levels=3),dict(symbols=['a_b']*2),dict(refresh_seconds='NaN')]:
            with self.assertRaises((ValueError,RuntimeError)):
                validate_settings(dict({'symbols':['a_b']},**values))

    def test_legacy_cumulative_fill_values_do_not_limit_or_invalidate_gui_profiles(self):
        for old_limit in ('0.01', 'NaN', 0, None, True):
            with self.subTest(old_limit=old_limit):
                profile = dict(symbols=['a_b'], max_filled_quote=old_limit,
                               duration_seconds=old_limit, max_mid_move_bps=old_limit)
                settings = validate_settings(profile)
                self.assertNotIn('max_filled_quote', settings)
                self.assertNotIn('duration_seconds', settings)
                self.assertNotIn('max_mid_move_bps', settings)
                self.assertEqual(settings['symbols'], ['a_b'])
                self.assertEqual(profile['max_filled_quote'], old_limit)
        self.assertNotIn('max_filled_quote', validate_settings(dict(symbols=['a_b'])))


class JournalTests(unittest.IsolatedAsyncioTestCase):
    async def test_request_id_prevents_duplicate_execution_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            s=Service(CONFIG,HERE,Path(tmp));s.dispatch=AsyncMock(return_value={'ok':True})
            op=s.enqueue('once','refresh',{})
            self.assertIs(op,s.enqueue('once','refresh',{}))
            await s.tasks['once']
            self.assertEqual(s.dispatch.await_count,1)
            restarted=Service(CONFIG,HERE,Path(tmp));restarted.dispatch=AsyncMock()
            self.assertEqual(restarted.enqueue('once','refresh',{})['status'],'completed')
            restarted.dispatch.assert_not_awaited()
            with self.assertRaises(ValueError): restarted.enqueue('once','refresh',{'changed':True})

    async def test_pending_submission_is_unknown_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            s=Service(CONFIG,HERE,Path(tmp));s.operations['x']={'id':'x','kind':'order','status':'running'}
            s.mark_dirty('operations', 'x')
            s.jobs['job']={'id':'job','status':'running'};s.save()
            recovered=Service(CONFIG,HERE,Path(tmp))
            self.assertEqual(recovered.operations['x']['status'],'unknown')
            self.assertEqual(recovered.jobs['job']['status'],'interrupted')

    async def test_cleanup_only_cancels_owned_orders(self):
        rows=[{'order_id':'manual','owner':'manual','symbol':'a_b'}, {'order_id':'owned','owner':'job','symbol':'a_b'}]
        s=SimpleNamespace(refresh_orders=AsyncMock(),open_orders=lambda owner:[r for r in rows if r['owner']==owner],operations={})
        async def cancel(service,job,kind,payload):
            self.assertEqual(payload['order_id'],'owned')
            rows.remove(next(r for r in rows if r['order_id']=='owned'))
        with patch('gui_strategies.action',side_effect=cancel) as run:
            await cleanup(s,{'id':'job'})
            self.assertEqual(run.await_count,1)
        self.assertEqual(rows[0]['order_id'],'manual')


class FundingTests(unittest.IsolatedAsyncioTestCase):
    async def test_pending_withdrawal_records_id_and_waits_without_resubmission(self):
        funds=Funds.__new__(Funds)
        funds.lock=asyncio.Lock();funds.owner='owner';funds.refresh=AsyncMock()
        funds.available=lambda token:Decimal(10);funds.save=Mock();funds.reconcile=AsyncMock()
        funds.client=SimpleNamespace(call=AsyncMock(return_value={'status':'pending','pool_request_id':'request-1'}))
        op={};preview={'direction':'withdraw','token':'eur','amount':'1','amount_raw':'1000000'}
        await funds.submit(preview,op)
        self.assertEqual(op['pool_request_id'],'request-1')
        self.assertEqual(op['phase'],'confirming')
        self.assertEqual(funds.client.call.await_count,1)
        funds.reconcile.assert_awaited_once_with(op)

    async def test_existing_pending_response_reconciles_without_new_withdrawal(self):
        funds=Funds.__new__(Funds);funds.owner='owner';funds.rpc=object();funds.connect=AsyncMock()
        funds.save=Mock();funds.refresh=AsyncMock()
        funds.client=SimpleNamespace(call=AsyncMock(return_value=[{'pool_request_id':'request-1','token':'eur',
            'amount':'1000000','to':'owner','state':'settled','payout':{'state':'done','txhash':'tx'}}]))
        op={'transfer':{'direction':'withdraw','token':'eur','amount_raw':'1000000'},
            'submission':{'status':'pending','pool_request_id':'request-1'}}
        with patch('gui_funds.receipt',return_value={'tx_status':'Finalized'}):
            await funds.reconcile(op,timeout=1)
        self.assertEqual(op['phase'],'finalized')
        funds.client.call.assert_awaited_once_with('mm_withdrawals',{})


class HttpTests(unittest.IsolatedAsyncioTestCase):
    async def test_host_cookie_origin_and_csrf_are_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            s=Service(CONFIG,HERE,Path(tmp));s.dispatch=AsyncMock(return_value={'ok':True})
            with socket.socket() as sock:
                sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
            server=TestServer(application(s,port),port=port)
            await server.start_server();url=f'http://127.0.0.1:{port}'
            try:
                async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as client:
                    async with client.get(url+'/api/state') as r: self.assertEqual(r.status,403)
                    async with client.get(url+'/') as r: self.assertEqual(r.status,200)
                    async with client.get(url+'/api/bootstrap') as r: csrf=(await r.json())['csrf']
                    body={'request_id':'a','kind':'refresh','payload':{}}
                    for headers in [{},{'Origin':'https://evil.invalid','X-CSRF-Token':csrf},{'Origin':url,'X-CSRF-Token':'bad'}]:
                        async with client.post(url+'/api/action',json=body,headers=headers) as r: self.assertEqual(r.status,403)
                    async with client.get(url+'/api/state',headers={'Host':'evil.invalid'}) as r: self.assertEqual(r.status,403)
                    for _ in range(2):
                        async with client.post(url+'/api/action',json=body,headers={'Origin':url,'X-CSRF-Token':csrf}) as r: self.assertEqual(r.status,202)
                    await asyncio.sleep(.02)
                    self.assertEqual(s.dispatch.await_count,1)
                    async with client.get(url+'/assets/gui.local.json') as r: self.assertEqual(r.status,404)
            finally:
                await server.close()


if __name__=='__main__': unittest.main()
