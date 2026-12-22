"""Reconciliation durability through nested saves, using real SQLite state."""
import asyncio
from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from gui_core import OPERATION_SCOPE, Service
from gui_store import Store


HERE = Path(__file__).resolve().parent
CONFIG = dict(desk_url='wss://desk.testnet.curated.finance', owner='0x'+'11'*20,
              expected_mm_id=4, expected_evm='0x'+'22'*20,
              network=dict(rpc_url='https://rpc.testnet.curated.finance', chain_id=111111111111),
              fix_config='unused.json')


class ReconcileStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.service = self.new_service()
        self.service.require_connected = Mock()
        self.service.fix = NS(markets={'btc_usdt': None}, pending_requests={'uncertain-client'})
        self.service.jobs['old-job'] = dict(id='old-job', name='Saved settings', status='cleanup_required',
            settings=dict(script='depth_maker', symbols=['btc_usdt'], max_in_flight=32))

        async def refresh():
            # Each nested save consumes explicit dirty keys. The operation
            # context must keep identifying the record currently reconciled.
            self.service.save()
            await asyncio.sleep(0)
            self.service.save()

        async def status(args, operation=None):
            self.assertEqual(args[0], 'status', 'Reconciliation must be read-only')
            self.service.save()
            await asyncio.sleep(0)
            self.service.save()
            return [{'event':'fix', 'fields':[{'tag':tag, 'value':value} for tag,value in {
                58:'unknown_order',35:'8',150:'I',39:'8',103:'5',11:'uncertain-client',
                37:'NONE',55:'btc_usdt',54:'1',151:'0'}.items()]}]

        self.service.refresh_orders = AsyncMock(side_effect=refresh)
        self.service.command = AsyncMock(side_effect=status)
        self.service.save()

    def new_service(self):
        service = Service(CONFIG, HERE, self.root)
        self.addCleanup(service.store.close)
        return service

    def persist(self, operation):
        self.service.operations[operation['id']] = operation
        self.service.mark_dirty('operations', operation['id'])
        self.service.save()
        return operation

    def previous_mass(self, after='stop'):
        scope = dict(job_id='old-job', markets=['btc_usdt'], after=after, attempts=[],
                     verified_empty=True, cancellation_verified=True, requires_reconciliation=True)
        if after == 'restart':
            scope['restart_settings'] = dict(deepcopy(self.service.jobs['old-job']['settings']), name='Saved settings')
        return self.persist(dict(id='old-mass', kind='script_mass_cancel', job_id='old-job',
            status='failed', phase='confirming', payload={'ticket':'used'}, error='Prior verification failed',
            mass_cancel=scope))

    def previous_order(self):
        return self.persist(dict(id='old-order', kind='order', job_id='old-job', status='unknown',
            phase='sending', symbol='btc_usdt', side='buy', cl_ord_id='uncertain-client',
            request_cl_ord_id='uncertain-client', error='Prior order timeout',
            payload={'symbol':'btc_usdt', 'side':'buy'}))

    def outer_reconcile(self):
        return self.persist(dict(id='reconcile-action', kind='reconcile', status='queued',
            payload={'operation_id':'old-mass'}))

    def disk_snapshot(self):
        reader = Store(self.root / 'gui-state.sqlite3')
        try:
            return reader.load()
        finally:
            reader.close()

    async def test_nested_mass_and_order_reconciliation_final_states_survive_restart(self):
        previous = self.previous_mass()
        order = self.previous_order()
        outer = self.outer_reconcile()
        await self.service.perform(outer)
        self.assertEqual(outer['status'], 'completed', outer.get('error'))
        self.assertEqual(previous['status'], 'completed')
        self.assertEqual(order['status'], 'completed')
        self.assertGreaterEqual(self.service.refresh_orders.await_count, 5)
        self.service.store.close()
        restarted = self.new_service()
        mass = restarted.operations['old-mass']
        self.assertEqual(mass['status'], 'completed')
        self.assertEqual(mass['phase'], 'reconciled')
        self.assertFalse(mass['mass_cancel']['requires_reconciliation'])
        self.assertTrue(mass['mass_cancel']['cancellation_verified'])
        self.assertEqual(mass['mass_cancel']['reconciled_order_operations'], ['old-order'])
        self.assertEqual(restarted.operations['old-order']['status'], 'completed')
        self.assertEqual(restarted.operations['old-order']['phase'], 'reconciled')
        self.assertEqual(restarted.operations['old-order']['reconciliation_reports'][0]['fields'][0]['value'], 'unknown_order')
        self.assertNotIn('error', restarted.operations['old-order'])
        self.assertEqual(restarted.operations['reconcile-action']['status'], 'completed')
        self.assertEqual(restarted.jobs['old-job']['status'], 'stopped')
        self.assertNotIn('old-mass', restarted._unresolved)
        self.assertNotIn('old-order', restarted._unresolved)
        restarted.check_order_barrier('btc_usdt')
        self.assertIsNone(OPERATION_SCOPE.get())

    async def test_restart_intent_is_durable_before_await_and_new_job_id_after_completion(self):
        self.previous_mass(after='restart')
        outer = self.outer_reconcile()
        entered, release = asyncio.Event(), asyncio.Event()

        async def start(service, settings):
            entered.set()
            await release.wait()
            service.jobs['new-job'] = dict(id='new-job', name='Saved settings', status='starting', settings=settings)
            service.save()
            return {'job_id':'new-job'}

        with patch('gui_strategies.start_job', side_effect=start) as started:
            task = asyncio.create_task(self.service.perform(outer))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                before_reply = self.disk_snapshot()
            finally:
                release.set()
                await asyncio.wait_for(task, 1)
            started.assert_awaited_once()
        self.assertTrue(before_reply['operations']['old-mass']['mass_cancel'].get('restart_attempted'),
                        'Restart intent must be committed before an await can lose the outcome')
        self.assertEqual(outer['status'], 'completed', outer.get('error'))
        self.service.store.close()
        restarted = self.new_service()
        persisted = restarted.operations['old-mass']
        self.assertEqual(persisted['status'], 'completed')
        self.assertFalse(persisted['mass_cancel']['requires_reconciliation'])
        self.assertTrue(persisted['mass_cancel']['restart_attempted'])
        self.assertEqual(persisted['mass_cancel']['new_job_id'], 'new-job')
        self.assertEqual(persisted['result']['new_job_id'], 'new-job')
        self.assertIn('new-job', restarted.jobs)
        self.assertIsNone(OPERATION_SCOPE.get())

    async def test_nested_query_failure_persists_previous_mass_reconciliation_error(self):
        self.previous_mass()
        self.previous_order()
        outer = self.outer_reconcile()

        async def failed_status(args, operation=None):
            self.service.save()
            await asyncio.sleep(0)
            self.service.save()
            raise TimeoutError('Authoritative status unavailable')

        self.service.command.side_effect = failed_status
        await self.service.perform(outer)
        self.service.store.close()
        restarted = self.new_service()
        previous = restarted.operations['old-mass']
        self.assertEqual(previous['status'], 'unknown')
        self.assertEqual(previous['phase'], 'confirming')
        self.assertTrue(previous['mass_cancel']['requires_reconciliation'])
        self.assertIn('Authoritative status unavailable', previous['mass_cancel']['reconciliation_error'])
        self.assertEqual(restarted.operations['old-order']['status'], 'unknown')
        self.assertIsNone(OPERATION_SCOPE.get())


if __name__ == '__main__':
    unittest.main()
