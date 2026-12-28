"""Persistent GUI maker recovery using fake transport and in-memory account state."""
import asyncio
from collections import deque
from decimal import Decimal as D
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from catalog import Market
from gui_core import Capture, GuiClient, OPERATION_SCOPE, RECOVER_AT_ONCE, RECOVER_SECONDS, Service
from test_gui_pipeline import MemoryStore, make_service, operation, wait_until


def core(folder):
    service = Service.__new__(Service)
    service.cfg = {'fix_config': 'unused-test-config.json', 'expected_mm_id': 17}
    service.config_dir = service.state_dir = Path(folder)
    service.operations, service.jobs, service.profiles = {}, {}, {}
    service.orders, service.ownership = {}, {}
    service._dirty, service._small_cache, service._logs_dirty = {}, {}, False
    service._unresolved, service.logs, service.store = set(), deque(maxlen=1000), MemoryStore()
    service.fix_lock, service.connect_lock, service.reconcile_lock = asyncio.Lock(), asyncio.Lock(), asyncio.Lock()
    service.tasks, service.job_tasks = {}, {}
    service.stop_events, service.pause_events, service.cancel_events = {}, {}, {}
    service.market_events, service.market_versions, service.market_signals = {}, {}, {}
    service.dirty_orders, service.urgent_markets = {}, set()
    service.maker_wakeup = asyncio.Event()
    service.books, service.book_errors = {}, {}
    service._order_refresh_versions = None
    service.current_operation = None
    service.funding_reservations = {}
    service.connected, service.closing = False, False
    service.capture = Capture(service)
    service.funds = NS(client=NS(connected=True, close=AsyncMock()), refresh=AsyncMock(),
                       available=lambda token: D('1000'), balances_snapshot_started_monotonic=None)
    service.fix = NS(failure='test transport disconnected', close=AsyncMock(), pending_requests=set(), markets={})
    service.refresh_error = None
    service._rebuild_order_indexes()
    return service


def unresolved(service, identity, kind='order', symbol='btc_usdt', job='maker'):
    payload = {'symbol': symbol, 'side': 'buy'} if symbol else {}
    row = dict(id=identity, kind=kind, job_id=job, status='unknown', phase='sending',
               payload=payload, cl_ord_id='cl-' + identity, request_cl_ord_id='cl-' + identity)
    service.operations[identity] = row
    service.mark_dirty('operations', identity)
    service.save()
    return row


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.service = core(self.temporary.name)
        self.background = []

    async def asyncTearDown(self):
        for task in self.background:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.background, return_exceptions=True)
        self.temporary.cleanup()

    def running_job(self):
        service = self.service
        service.jobs['maker'] = dict(id='maker', status='waiting', settings={
            'script': 'depth_maker', 'symbols': ['btc_usdt'], 'depth_model': 'every_tick_bands_v2'})
        service.stop_events['maker'] = asyncio.Event()
        task = asyncio.create_task(asyncio.Event().wait())
        service.job_tasks['maker'] = task
        self.background.append(task)
        return task

    def new_client(self, events, inventory_gate=None, fail_at=None):
        service = self.service
        market = Market('0x' + '1' * 64, 'btc_usdt', 'BTC', 'USDT', 'btc', 'usdt', 'USDT',
                        D('1'), D('1'), D('1'), D('0'), D('0'), False, ())
        client = NS(failure=None, markets={market.symbol: market}, pending_requests=set(),
                    sessions={}, sub_names={}, cfg={'connection': {'sender_comp_id': 'TEST-RECOVERY'}})
        async def connect(role):
            events.append('connect-' + role)
            if role == fail_at:
                raise ConnectionError('mock session unavailable')
        async def execute(args):
            events.append(args.command)
            if args.command == 'subscribe':
                client.sub_names['gui'] = 'mock-subscription'
            elif args.command == 'orders':
                if inventory_gate:
                    await inventory_gate.wait()
            else:
                raise AssertionError('Recovery sent a mutating or unexpected command: ' + args.command)
        client.connect = AsyncMock(side_effect=connect)
        client.metadata = AsyncMock(side_effect=lambda: events.append('metadata'))
        client.execute = AsyncMock(side_effect=execute)
        client.close = AsyncMock(side_effect=lambda: events.append('new-close'))
        return client

    async def test_reconnect_drains_existing_mutations_then_subscribes_and_reconciles_without_stopping_job(self):
        service = self.service
        maker = self.running_job()
        events, drain, inventory = [], asyncio.Event(), asyncio.Event()
        for kind in ('order', 'cancel'):
            identity = 'pending-' + kind
            service.operations[identity] = dict(id=identity, kind=kind, status='running', job_id='maker')
            async def pending(name=kind):
                await drain.wait()
                events.append('settled-' + name)
            task = asyncio.create_task(pending())
            service.tasks[identity] = task
            self.background.append(task)
        old = service.fix
        old.close = AsyncMock(side_effect=lambda: events.append('old-close'))
        replacement = self.new_client(events, inventory)
        with patch('gui_core.read_config', return_value={}), \
             patch('gui_core.fresh_journal', return_value='memory-only'), \
             patch('gui_core.GuiClient', return_value=replacement), \
             patch('gui_strategies.cleanup', new=AsyncMock()) as cleanup:
            reconnect = asyncio.create_task(service.connect())
            self.background.append(reconnect)
            await wait_until(lambda: getattr(service, '_recovering', False))
            self.assertFalse(service.connected)
            old.close.assert_not_awaited()
            drain.set()
            await wait_until(lambda: 'orders' in events)
            self.assertLess(events.index('settled-order'), events.index('old-close'))
            self.assertLess(events.index('settled-cancel'), events.index('old-close'))
            self.assertLess(events.index('subscribe'), events.index('orders'))
            self.assertTrue(service._recovering)
            with self.assertRaises(ValueError):
                service.check_order_barrier('btc_usdt')
            inventory.set()
            await reconnect
            self.assertTrue(service.connected)
            self.assertFalse(service._recovering)
            self.assertTrue(service.maker_wakeup.is_set())
            self.assertFalse(maker.done())
            self.assertFalse(service.stop_events['maker'].is_set())
            self.assertEqual(service.jobs['maker']['status'], 'waiting')
            cleanup.assert_not_awaited()
            self.assertEqual([event for event in events if event in ('order', 'cancel', 'mass-cancel')], [])

    async def test_failed_reconnect_keeps_job_and_can_retry_without_cleanup(self):
        service = self.service
        maker = self.running_job()
        failed = self.new_client([], fail_at='OE')
        healthy = self.new_client([])
        with patch('gui_core.read_config', return_value={}), \
             patch('gui_core.fresh_journal', return_value='memory-only'), \
             patch('gui_core.GuiClient', side_effect=[failed, healthy]), \
             patch('gui_strategies.cleanup', new=AsyncMock()) as cleanup:
            with self.assertRaises(ConnectionError):
                await service.connect()
            self.assertFalse(service.connected)
            self.assertFalse(getattr(service, '_recovering', False))
            self.assertFalse(maker.done())
            self.assertFalse(service.stop_events['maker'].is_set())
            failed.close.assert_awaited()
            await service.connect()
            self.assertTrue(service.connected)
            self.assertIs(service.fix, healthy)
            cleanup.assert_not_awaited()

    async def test_failed_connection_cleanup_preserves_original_error_and_disconnected_state(self):
        service = self.service
        self.running_job()
        failed = self.new_client([], fail_at='OE')
        failed.close = AsyncMock(side_effect=RuntimeError('mock FIX close failure'))
        service.funds.client.close = AsyncMock(side_effect=RuntimeError('mock Desk close failure'))
        with patch('gui_core.read_config', return_value={}), \
             patch('gui_core.fresh_journal', return_value='memory-only'), \
             patch('gui_core.GuiClient', return_value=failed):
            with self.assertRaisesRegex(ConnectionError, 'mock session unavailable'):
                await service.connect()
        self.assertFalse(service.connected)
        self.assertFalse(service._recovering)
        self.assertFalse(service.stop_events['maker'].is_set())

    async def test_recovery_final_send_guard_blocks_all_mutations_but_allows_readonly_queries(self):
        service = self.service
        service.connected, service.fix.failure, service._recovering = True, None, True
        client = GuiClient.__new__(GuiClient)
        client.service = service
        try:
            for message_type, kind in [('D', 'order'), ('F', 'cancel'), ('G', 'replace'), ('q', 'script_mass_cancel')]:
                with self.subTest(message_type=message_type):
                    op = {'kind': kind, 'phase': 'queued'}
                    service.current_operation = op
                    request = NS(msg_type=message_type, get=lambda tag: 'unsent-test-request')
                    with self.assertRaisesRegex(ValueError, 'recovery'):
                        await client.before_send('OE', request)
                    self.assertEqual(op['phase'], 'not_sent')
                    self.assertNotIn('submitted_at', op)
            service.current_operation = {'kind': 'reconcile'}
            await client.before_send('DC', NS(msg_type='AF'))
            await client.before_send('DC', NS(msg_type='H'))
        finally:
            service.current_operation = None

    async def test_cancelling_reconnect_does_not_cancel_inflight_mutations(self):
        service = self.service
        maker = self.running_job()
        settle = asyncio.Event()
        mutation = asyncio.create_task(settle.wait())
        self.background.append(mutation)
        service.tasks['inflight'] = mutation
        service.operations['inflight'] = {'kind': 'order', 'status': 'running'}
        reconnect = asyncio.create_task(service.connect())
        self.background.append(reconnect)
        await wait_until(lambda: getattr(service, '_recovering', False))
        reconnect.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await reconnect
        self.assertFalse(mutation.done())
        self.assertFalse(maker.done())
        self.assertFalse(service.connected)
        service.fix.close.assert_not_awaited()
        settle.set()
        await mutation

    def test_unknown_order_only_blocks_its_known_market(self):
        service = self.service
        unresolved(service, 'btc')
        with self.assertRaises(ValueError):
            service.check_order_barrier('btc_usdt')
        service.check_order_barrier('eth_usdt')

    def test_unknown_cancel_recovers_market_from_target_order_and_blocks_it_only(self):
        service = self.service
        op = unresolved(service, 'cancel', kind='cancel', symbol=None)
        op['payload'] = {'order_id': 'live-order'}
        service.orders['live-order'] = {'order_id': 'live-order', 'symbol': 'btc_usdt'}
        with self.assertRaises(ValueError):
            service.check_order_barrier('btc_usdt')
        service.check_order_barrier('eth_usdt')

    def test_unknown_request_without_instrument_blocks_all_markets(self):
        for kind in ('order', 'cancel'):
            with self.subTest(kind=kind):
                service = core(self.temporary.name)
                unresolved(service, 'missing', kind=kind, symbol=None)
                for symbol in ('btc_usdt', 'eth_usdt'):
                    with self.assertRaises(ValueError):
                        service.check_order_barrier(symbol)

    def test_mass_cancel_unknown_and_partial_are_scoped_to_confirmed_markets(self):
        for status, reconcile in [('unknown', False), ('failed', True), ('running', False)]:
            with self.subTest(status=status):
                service = core(self.temporary.name)
                op = unresolved(service, 'mass', kind='script_mass_cancel', symbol=None)
                op.update(status=status, mass_cancel={'markets': ['btc_usdt'], 'requires_reconciliation': reconcile})
                with self.assertRaises(ValueError):
                    service.check_order_barrier('btc_usdt')
                service.check_order_barrier('eth_usdt')

    async def test_unknown_recovery_is_bounded_and_ignores_manual_or_transfer_requests(self):
        service = self.service
        self.running_job()
        service.connected, service.fix.failure = True, None
        pending = [unresolved(service, 'order-' + str(index)) for index in range(RECOVER_AT_ONCE + 4)]
        manual = unresolved(service, 'manual', job=None)
        transfer = unresolved(service, 'transfer', kind='transfer')
        mass = unresolved(service, 'mass', kind='script_mass_cancel')
        visited = []
        async def reconcile(op, refresh):
            self.assertFalse(refresh)
            self.assertEqual(OPERATION_SCOPE.get(), (service, op))
            visited.append(op['id'])
            op.update(status='completed', phase='reconciled')
        service.reconcile_operation = AsyncMock(side_effect=reconcile)
        service.refresh_orders = AsyncMock()
        await service.recover_unknown_operations()
        self.assertEqual(service.refresh_orders.await_count, 1)
        self.assertEqual(len(visited), RECOVER_AT_ONCE)
        self.assertTrue(set(visited).issubset({op['id'] for op in pending}))
        self.assertEqual(sum(op['status'] == 'unknown' for op in pending), 4)
        self.assertTrue(all(op['status'] == 'unknown' for op in (manual, transfer, mass)))
        for identity in visited:
            self.assertEqual(service.store.saved['operations'][identity]['status'], 'completed')
        self.assertIsNone(OPERATION_SCOPE.get())

    async def test_failed_readonly_recovery_retains_unknown_reservation_and_backs_off(self):
        service = self.service
        self.running_job()
        service.connected, service.fix.failure = True, None
        op = unresolved(service, 'unavailable')
        reserve = {'token': 'usdt', 'amount': '100', 'status': 'pending', 'committed_at': None}
        op.update(reservation_id=op['id'], funding_reservation=reserve)
        service.funding_reservations[op['id']] = reserve
        service.reconcile_operation = AsyncMock(side_effect=TimeoutError('mock status timeout'))
        service.refresh_orders = AsyncMock()
        await service.recover_unknown_operations()
        self.assertEqual(service.reconcile_operation.await_count, 1)
        self.assertEqual(op['status'], 'unknown')
        self.assertEqual(service.funding_reservations[op['id']]['status'], 'pending')
        await service.recover_unknown_operations()
        self.assertEqual(service.reconcile_operation.await_count, 1)
        self.assertEqual(service.store.saved['operations'][op['id']]['status'], 'unknown')
        self.assertIsNone(OPERATION_SCOPE.get())

    async def test_repeated_query_failures_do_not_starve_other_unknown_operations(self):
        service = self.service
        self.running_job()
        service.connected, service.fix.failure = True, None
        for index in range(20):
            unresolved(service, 'pending-' + str(index))
        visited, now = [], [100.0]
        service.refresh_orders = AsyncMock()
        async def fail(op, refresh):
            visited.append(op['id'])
            now[0] += RECOVER_SECONDS / 16
            raise TimeoutError('mock status still unavailable')
        service.reconcile_operation = AsyncMock(side_effect=fail)
        # The real poll interval is eight seconds, so retries are eligible
        # again on the next pass. Older unattempted requests must get a turn.
        with patch('gui_core.time', NS(monotonic=lambda: now[0])):
            await service.recover_unknown_operations()
            self.assertEqual(len(visited), 16)
            now[0] += 9
            await service.recover_unknown_operations()
        self.assertEqual(len(set(visited)), 20)
        self.assertTrue(all(op['status'] == 'unknown' for op in service.operations.values()))

    async def test_open_orders_that_cannot_be_read_keep_every_outcome_unknown_and_back_off(self):
        service = self.service
        self.running_job()
        service.connected, service.fix.failure = True, None
        pending = [unresolved(service, 'pending-' + str(index)) for index in range(3)]
        service.refresh_orders = AsyncMock(side_effect=TimeoutError('mock orders timeout'))
        service.command = AsyncMock()
        await service.recover_unknown_operations()
        await service.recover_unknown_operations()
        self.assertEqual(service.refresh_orders.await_count, 1)
        service.command.assert_not_awaited()
        for op in pending:
            self.assertEqual(op['status'], 'unknown')
            saved = service.store.saved['operations'][op['id']]
            self.assertEqual(saved['reconciliation_error'], 'mock orders timeout')

    async def test_nothing_unknown_reads_no_orders(self):
        service = self.service
        service.connected, service.fix.failure = True, None
        service.refresh_orders = AsyncMock()
        await service.recover_unknown_operations()
        service.refresh_orders.assert_not_awaited()

    async def test_recovery_uses_only_status_queries_and_clears_confirmed_original_operation(self):
        service = self.service
        self.running_job()
        service.connected, service.fix.failure = True, None
        op = unresolved(service, 'sent')
        service.fix.pending_requests.add(op['request_cl_ord_id'])
        sent = []
        async def snapshot():
            sent.append('AF')
        async def status(args, operation=None):
            self.assertEqual(OPERATION_SCOPE.get(), (service, op))
            self.assertEqual(args[0], 'status')
            sent.append('H')
            fields = {35: '8', 37: 'confirmed-order', 11: op['cl_ord_id'], 55: 'btc_usdt',
                      54: '1', 39: '0', 150: 'I', 14: '0', 151: '1'}
            return [{'event': 'fix', 'fields': [{'tag': tag, 'value': value} for tag, value in fields.items()]}]
        service.refresh_orders = AsyncMock(side_effect=snapshot)
        service.command = AsyncMock(side_effect=status)
        await service.recover_unknown_operations()
        self.assertEqual(sent, ['AF', 'H'])
        self.assertEqual(op['status'], 'completed')
        self.assertEqual(op['phase'], 'reconciled')
        self.assertNotIn(op['request_cl_ord_id'], service.fix.pending_requests)
        self.assertEqual(service.store.saved['operations'][op['id']]['status'], 'completed')
        self.assertIsNone(OPERATION_SCOPE.get())

    async def test_empty_wrong_identity_and_malformed_status_reports_keep_outcome_unknown(self):
        service = self.service
        self.running_job()
        service.connected, service.fix.failure = True, None
        cases = [({}, True), ({11: 'another-client'}, False), ({55: 'eth_usdt'}, False),
                 ({54: '2'}, False), ({150: '0'}, False), ({39: None}, False),
                 ({37: 'another-order'}, False)]
        for index, (changes, empty) in enumerate(cases):
            with self.subTest(changes=changes, empty=empty):
                op = unresolved(service, 'bad-report-' + str(index))
                service.fix.pending_requests.add(op['request_cl_ord_id'])
                if 37 in changes:
                    op['fix_response'] = {'order_id': 'expected-order'}
                    service.orders['expected-order'] = dict(order_id='expected-order',
                        cl_ord_id=op['cl_ord_id'], symbol='btc_usdt', side='1')
                fields = {35: '8', 37: 'expected-order', 11: op['cl_ord_id'], 55: 'btc_usdt',
                          54: '1', 39: '0', 150: 'I', 14: '0', 151: '1'}
                fields.update(changes)
                reports = [] if empty else [{'event': 'fix', 'fields': [
                    {'tag': tag, 'value': value} for tag, value in fields.items() if value is not None]}]
                service.refresh_orders = AsyncMock()
                service.command = AsyncMock(return_value=reports)
                await service.recover_unknown_operations()
                self.assertEqual(op['status'], 'unknown')
                self.assertEqual(op['phase'], 'sending')
                self.assertIn(op['request_cl_ord_id'], service.fix.pending_requests)
                self.assertIn('confirm', op['reconciliation_error'])
                self.assertEqual(service.store.saved['operations'][op['id']]['status'], 'unknown')

    async def test_matching_authoritative_unknown_order_report_resolves_without_resubmitting(self):
        service = self.service
        self.running_job()
        service.connected, service.fix.failure = True, None
        op = unresolved(service, 'not-accepted')
        service.fix.pending_requests.add(op['request_cl_ord_id'])
        fields = {35: '8', 37: 'NONE', 11: op['cl_ord_id'], 55: 'btc_usdt',
                  54: '1', 39: '8', 103: '5', 150: 'I', 14: '0', 151: '0'}
        reports = [{'event': 'fix', 'fields': [{'tag': tag, 'value': value} for tag, value in fields.items()]}]
        service.refresh_orders = AsyncMock()
        service.command = AsyncMock(return_value=reports)
        await service.recover_unknown_operations()
        self.assertEqual(op['status'], 'completed')
        self.assertNotIn(op['request_cl_ord_id'], service.fix.pending_requests)
        self.assertEqual(service.command.await_count, 1)
        self.assertEqual(service.command.await_args.args[0][0], 'status')

    async def test_transitional_status_does_not_release_unknown_order_or_cancel(self):
        service = self.service
        self.running_job()
        service.connected, service.fix.failure = True, None
        for kind in ('order', 'cancel'):
            for status in ('A', 'E', '6'):
                with self.subTest(kind=kind, status=status):
                    op = unresolved(service, kind + '-pending-' + status, kind=kind)
                    order_id = 'order-' + op['id']
                    service.orders[order_id] = dict(order_id=order_id, cl_ord_id=op['cl_ord_id'],
                        symbol='btc_usdt', side='1', status=status, leaves='1')
                    if kind == 'cancel':
                        op['payload'] = {'order_id': order_id}
                    service.fix.pending_requests.add(op['request_cl_ord_id'])
                    fields = {35: '8', 37: order_id, 11: op['cl_ord_id'], 55: 'btc_usdt',
                              54: '1', 39: status, 150: 'I', 14: '0', 151: '1'}
                    reports = [{'event': 'fix', 'fields': [
                        {'tag': tag, 'value': value} for tag, value in fields.items()]}]
                    service.refresh_orders = AsyncMock()
                    service.command = AsyncMock(return_value=reports)
                    await service.recover_unknown_operations()
                    self.assertEqual(op['status'], 'unknown')
                    self.assertIn(op['request_cl_ord_id'], service.fix.pending_requests)
                    self.assertEqual(service.command.await_args.args[0][0], 'status')
                    with self.assertRaises(ValueError):
                        service.check_order_barrier('btc_usdt')

    async def test_poll_reconnects_active_job_then_recovers_unknown_without_ending_job(self):
        service = self.service
        maker = self.running_job()
        events = []
        async def connect():
            events.append('connect')
            service.connected, service.fix.failure = True, None
        async def recover():
            events.append('recover')
            service.closing = True
        service.connect = AsyncMock(side_effect=connect)
        service.recover_unknown_operations = AsyncMock(side_effect=recover)
        service.refresh_orders = AsyncMock()
        sleeps = []
        async def tick(seconds):
            sleeps.append(seconds)
            self.assertLess(len(sleeps), 3, 'Poll did not reach recovery')
        with patch('gui_core.asyncio.sleep', new=AsyncMock(side_effect=tick)):
            await asyncio.wait_for(service.poll(), 1)
        self.assertEqual(events[:2], ['connect', 'recover'])
        self.assertFalse(maker.done())
        self.assertFalse(service.stop_events['maker'].is_set())

    async def test_poll_retries_connection_failure_while_preserving_the_live_job(self):
        service = self.service
        maker = self.running_job()
        events = []
        async def connect():
            events.append('connect')
            if len(events) == 1:
                raise ConnectionError('mock outage')
            service.connected, service.fix.failure = True, None
        async def recover():
            events.append('recover')
            service.closing = True
        sleeps = []
        async def tick(seconds):
            sleeps.append(seconds)
            self.assertLess(len(sleeps), 4, 'Recovery did not retry')
        service.connect = AsyncMock(side_effect=connect)
        service.recover_unknown_operations = AsyncMock(side_effect=recover)
        service.refresh_orders = AsyncMock()
        with patch('gui_core.asyncio.sleep', new=AsyncMock(side_effect=tick)):
            await asyncio.wait_for(service.poll(), 1)
        self.assertEqual(events, ['connect', 'connect', 'recover'])
        self.assertFalse(maker.done())
        self.assertFalse(service.stop_events['maker'].is_set())


class OperationCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.service, self.wire = make_service()
        self.pending = []

    async def asyncTearDown(self):
        for task in self.pending:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.pending, return_exceptions=True)
        if self.service.fix.send_lock.locked():
            self.service.fix.send_lock.release()
        await self.service.fix.close()

    async def test_cancelled_sent_request_is_durable_unknown_and_keeps_funding_and_market_barrier(self):
        service = self.service
        op = operation(service, 'cancelled-after-send')
        task = asyncio.create_task(service.perform(op))
        self.pending.append(task)
        await self.wire.wait_sent(1)
        self.assertEqual(op['phase'], 'sending')
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(op['status'], 'unknown')
        saved = service.store.saved['operations'][op['id']]
        self.assertEqual(saved['status'], 'unknown')
        self.assertEqual(saved['funding_reservation']['status'], 'pending')
        self.assertIn(op['reservation_id'], service.funding_reservations)
        self.assertEqual(service.available_for_maker('usdt'), D('900'))
        self.assertIn(op['request_cl_ord_id'], service.fix.pending_requests)
        with self.assertRaises(ValueError):
            service.check_order_barrier('btc_usdt')
        service.check_order_barrier('eth_usdt')
        self.assertEqual(len(self.wire.sent), 1)
        self.assertIsNone(OPERATION_SCOPE.get())

    async def test_cancelled_rate_queued_request_is_not_unknown_and_releases_pending_funds(self):
        service = self.service
        await service.fix.send_lock.acquire()
        op = operation(service, 'cancelled-before-send')
        task = asyncio.create_task(service.perform(op))
        self.pending.append(task)
        await wait_until(lambda: bool(op.get('cl_ord_id')) and bool(service.fix.waiters))
        self.assertEqual(op['phase'], 'not_sent')
        self.assertIn(op['reservation_id'], service.funding_reservations)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(op['status'], 'failed')
        self.assertEqual(op['phase'], 'not_sent')
        saved = service.store.saved['operations'][op['id']]
        self.assertEqual(saved['status'], 'failed')
        self.assertEqual(saved['funding_reservation']['status'], 'released')
        self.assertFalse(service.funding_reservations)
        self.assertFalse(service._self_trade_pending)
        self.assertFalse(service.fix.pending_requests)
        self.assertEqual(service.available_for_maker('usdt'), D('1000'))
        self.assertFalse(self.wire.sent)
        service.check_order_barrier('btc_usdt')
        self.assertIsNone(OPERATION_SCOPE.get())


if __name__ == '__main__':
    unittest.main()
