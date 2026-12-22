"""Linear owner cleanup and per-batch market-scope cancellation barriers."""
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from gui_strategies import check_cleanup_mass_cancel, cleanup


class CleanupScalingTests(unittest.IsolatedAsyncioTestCase):
    async def test_ten_thousand_order_cleanup_only_scans_each_batch_once(self):
        count, width = 10000, 32
        orders = [dict(order_id='order-'+str(i), symbol='aaa_usdt', owner='job') for i in range(count)]
        service = NS(open_orders=Mock(side_effect=[orders, []]), refresh_orders=AsyncMock(), operations={})
        job = dict(id='job', settings=dict(max_in_flight=width))
        inspected = []

        def barrier(service, job, batch):
            inspected.append(len(batch))
            return check_cleanup_mass_cancel(service, job, batch)

        with patch('gui_strategies.action', new_callable=AsyncMock) as cancel:
            with patch('gui_strategies.check_cleanup_mass_cancel', side_effect=barrier):
                await cleanup(service, job)
        self.assertEqual(cancel.await_count, count)
        self.assertEqual(inspected[0], count)
        self.assertTrue(all(size<=width for size in inspected[1:]))
        self.assertEqual(sum(inspected), count*2,
                         'Only the initial inventory and one pass over bounded batches may be inspected')
        self.assertEqual(service.refresh_orders.await_count, 2)

    async def test_mass_scope_appearing_between_batches_prevents_affected_market_cancels(self):
        orders = [dict(order_id=symbol+'-'+str(i), symbol=symbol, owner='job')
                  for symbol in ('aaa_usdt', 'bbb_usdt') for i in range(2)]
        service = NS(open_orders=Mock(return_value=orders), refresh_orders=AsyncMock(), operations={})
        job = dict(id='job', settings=dict(max_in_flight=2))
        sent = []

        async def cancel(service, job, kind, payload):
            sent.append(payload['order_id'])
            service.operations['mass'] = dict(kind='script_mass_cancel', status='running',
                mass_cancel=dict(markets=['bbb_usdt'], requires_reconciliation=False))

        with patch('gui_strategies.action', side_effect=cancel):
            with self.assertRaisesRegex(RuntimeError, 'Mass cancellation is active or unresolved'):
                await cleanup(service, job)
        self.assertEqual(set(sent), {'aaa_usdt-0', 'aaa_usdt-1'})
        self.assertEqual(len(sent), 2)
        service.refresh_orders.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
