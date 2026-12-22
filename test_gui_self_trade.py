"""Account-wide self-cross protection, including unacknowledged orders."""
import asyncio
from dataclasses import replace
import time
import unittest

from fix_codec import Message
from test_gui_pipeline import make_service, operation, wait_until


class SelfTradeGuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.service, self.wire = make_service()
        btc = self.service.fix.markets['btc_usdt']
        self.service.fix.markets['eth_usdt'] = replace(btc, symbol='eth_usdt',
            market_id='0x' + '2' * 64, base_symbol='ETH', base_token='eth')
        self.tasks = []

    async def asyncTearDown(self):
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.service.fix.close()

    def resting(self, identity, side='sell', price='100', owner='maker-one', symbol='btc_usdt'):
        oid, cl = 'order-' + identity, 'cl-' + identity
        row = dict(order_id=oid, cl_ord_id=cl, owner=owner, symbol=symbol,
                   side='1' if side == 'buy' else '2', price=price, quantity='1',
                   filled='0', leaves='1', status='0', exec_type='0', listed_open=True)
        self.service.ownership[cl] = owner
        self.service.replace_order(oid, row)
        self.service.fix._append_known_order(dict(ids={cl}, cl_ord_id=cl, order_id=oid,
            symbol=symbol, side=row['side'], ord_type='2', status='0'))
        return row

    def new_order(self, identity, side='buy', price='100', job='maker-one', symbol='btc_usdt'):
        op = operation(self.service, identity, job=job, price=price)
        op['payload'].update(side=side, symbol=symbol)
        task = asyncio.create_task(self.service.perform(op))
        self.tasks.append(task)
        return op, task

    async def receive(self, fields, role='OE'):
        msg = Message(list(fields.items()))
        msg.received_at_ns = time.perf_counter_ns()
        await self.service.fix.queue.put((role, msg))
        await asyncio.sleep(0)

    async def report(self, row, status='0', cl=None, role='OE', exec_id=None):
        filled = '1' if status == '2' else row.get('filled', '0')
        leaves = '0' if status in ('2', '4', '8', 'C') else row.get('leaves', '1')
        fields = {35: '8', 11: cl or row['cl_ord_id'], 37: row['order_id'], 55: row['symbol'],
                  54: row['side'], 38: row['quantity'], 44: row['price'], 39: status,
                  150: 'F' if status == '2' else status, 14: filled, 151: leaves,
                  17: exec_id or row['order_id'] + '-' + status, 40: '2', 6: row['price'] if filled != '0' else '0'}
        await self.receive(fields, role)

    async def ack(self, op, rejected=False):
        p = op['payload']
        row = dict(order_id='NONE' if rejected else 'accepted-' + op['id'],
                   cl_ord_id=op['request_cl_ord_id'], symbol=p['symbol'],
                   side='1' if p['side'] == 'buy' else '2', quantity=p['quantity'], price=p['price'])
        await self.report(row, '8' if rejected else '0', exec_id='ack-' + op['id'])

    def assert_not_sent(self, op):
        self.assertEqual(op['status'], 'failed', op.get('error'))
        self.assertEqual(op['phase'], 'not_sent')
        self.assertNotIn(op['id'], self.service._self_trade_pending)

    def test_inclusive_price_boundaries_include_manual_and_external_owners(self):
        self.resting('ask', owner='manual', price='100')
        self.resting('bid', side='buy', owner='external', price='90')
        crossing = self.service.crossing_own_order
        for price, expected in (('99', False), ('100', True), ('101', True)):
            self.assertEqual(crossing('btc_usdt', 'buy', price), expected)
        for price, expected in (('89', True), ('90', True), ('91', False)):
            self.assertEqual(crossing('btc_usdt', 'sell', price), expected)
        self.assertFalse(crossing('eth_usdt', 'buy', '100'))
        self.assertFalse(crossing('eth_usdt', 'sell', '90'))

    async def test_pending_cancel_remains_blocking_until_authoritative_cancel_ack(self):
        old = self.resting('old-ask')
        cancel = operation(self.service, 'cancel-old', kind='cancel', payload={'order_id': old['order_id']})
        cancel_task = asyncio.create_task(self.service.perform(cancel))
        self.tasks.append(cancel_task)
        await self.wire.wait_sent(1)
        self.assertEqual(self.wire.sent[0].msg_type, 'F')
        blocked, blocked_task = self.new_order('blocked', job='maker-two')
        await blocked_task
        self.assert_not_sent(blocked)
        self.assertEqual(len(self.wire.sent), 1)
        self.assertFalse(cancel_task.done())
        await self.report(old, '4', cl=cancel['request_cl_ord_id'])
        await cancel_task
        self.assertEqual(cancel['status'], 'completed', cancel.get('error'))
        self.assertFalse(self.service.crossing_own_order('btc_usdt', 'buy', '100'))
        allowed, allowed_task = self.new_order('after-cancel', job='maker-two')
        await self.wire.wait_sent(2)
        await self.ack(allowed)
        await allowed_task
        self.assertEqual(allowed['status'], 'completed', allowed.get('error'))

    async def test_filled_opposite_order_stops_blocking_new_quote(self):
        old = self.resting('old-ask')
        blocked, task = self.new_order('blocked')
        await task
        self.assert_not_sent(blocked)
        await self.report(old, '2', role='DC')
        self.assertFalse(self.service.crossing_own_order('btc_usdt', 'buy', '100'))
        allowed, task = self.new_order('after-fill')
        await self.wire.wait_sent(1)
        await self.ack(allowed)
        await task
        self.assertEqual(allowed['status'], 'completed', allowed.get('error'))

    async def test_manual_and_external_account_orders_block_actual_submission(self):
        for owner in ('manual', 'external'):
            with self.subTest(owner=owner):
                row = self.resting('old-' + owner, owner=owner)
                op, task = self.new_order('blocked-' + owner)
                await task
                self.assert_not_sent(op)
                self.service.replace_order(row['order_id'], dict(row, status='4', leaves='0'))
        self.assertFalse(self.wire.sent)

    async def test_same_side_and_other_market_orders_do_not_block_submission(self):
        self.resting('btc-bid', side='buy')
        self.resting('eth-ask', symbol='eth_usdt', owner='external')
        buy, task1 = self.new_order('new-btc-bid')
        sell, task2 = self.new_order('new-eth-ask', side='sell', symbol='eth_usdt', job='maker-two')
        await self.wire.wait_sent(2)
        await self.ack(buy)
        await self.ack(sell)
        await asyncio.gather(task1, task2)
        self.assertEqual(buy['status'], 'completed', buy.get('error'))
        self.assertEqual(sell['status'], 'completed', sell.get('error'))

    async def test_unacknowledged_opposite_order_blocks_and_ack_transfers_protection(self):
        first, task1 = self.new_order('pending-ask', side='sell')
        await self.wire.wait_sent(1)
        self.assertIn(first['id'], self.service._self_trade_pending)
        self.assertTrue(self.service.crossing_own_order('btc_usdt', 'buy', '100'))
        second, task2 = self.new_order('blocked-bid', job='maker-two')
        await task2
        self.assert_not_sent(second)
        self.assertEqual(len(self.wire.sent), 1)
        self.assertFalse(task1.done())
        await self.ack(first)
        await task1
        self.assertNotIn(first['id'], self.service._self_trade_pending)
        self.assertTrue(self.service.crossing_own_order('btc_usdt', 'buy', '100'))

    async def test_rejected_pending_order_releases_self_trade_reservation(self):
        first, task1 = self.new_order('rejected-ask', side='sell')
        await self.wire.wait_sent(1)
        await self.ack(first, rejected=True)
        await task1
        self.assertEqual(first['phase'], 'rejected')
        self.assertNotIn(first['id'], self.service._self_trade_pending)
        self.assertFalse(self.service.crossing_own_order('btc_usdt', 'buy', '100'))
        second, task2 = self.new_order('allowed-bid', job='maker-two')
        await self.wire.wait_sent(2)
        await self.ack(second)
        await task2
        self.assertEqual(second['status'], 'completed', second.get('error'))

    async def test_order_already_filled_when_ack_arrives_leaves_no_pending_block(self):
        op, task = self.new_order('filled-ask', side='sell')
        await self.wire.wait_sent(1)
        row = dict(order_id='filled-' + op['id'], cl_ord_id=op['request_cl_ord_id'],
                   symbol='btc_usdt', side='2', price='100', quantity='1')
        await self.report(row, '2')
        await task
        self.assertEqual(op['status'], 'completed', op.get('error'))
        self.assertNotIn(op['id'], self.service._self_trade_pending)
        self.assertFalse(self.service.crossing_own_order('btc_usdt', 'buy', '100'))

    async def test_not_sent_pending_order_releases_self_trade_reservation(self):
        self.service.fix.cfg['max_application_messages_per_second'] = 5
        self.service.fix.last_send = time.monotonic()
        first, task1 = self.new_order('paused-ask', side='sell')
        await wait_until(lambda: bool(first.get('cl_ord_id')))
        self.assertIn(first['id'], self.service._self_trade_pending)
        self.service.pause_events['maker-one'].set()
        await task1
        self.assert_not_sent(first)
        self.assertFalse(self.service.crossing_own_order('btc_usdt', 'buy', '100'))
        second, task2 = self.new_order('allowed-bid', job='maker-two')
        await self.wire.wait_sent(1)
        await self.ack(second)
        await task2
        self.assertEqual(second['status'], 'completed', second.get('error'))

    async def test_final_send_guard_rechecks_external_order_arriving_in_rate_queue(self):
        self.service.fix.cfg['max_application_messages_per_second'] = 5
        self.service.fix.last_send = time.monotonic()
        op, task = self.new_order('queued-bid')
        await wait_until(lambda: bool(op.get('cl_ord_id')))
        external = dict(order_id='external-ask', cl_ord_id='external-cl', symbol='btc_usdt',
                        side='2', price='100', quantity='1')
        await self.report(external, role='DC')
        await task
        self.assert_not_sent(op)
        self.assertFalse(self.wire.sent)
        self.assertTrue(self.service.crossing_own_order('btc_usdt', 'buy', '100'))

    async def test_unknown_outcome_retains_opposite_pending_protection(self):
        self.service.fix.timeout = .03
        op, task = self.new_order('unknown-ask', side='sell')
        await self.wire.wait_sent(1)
        await task
        self.assertEqual(op['status'], 'unknown')
        self.assertIn(op['id'], self.service._self_trade_pending)
        self.assertTrue(self.service.crossing_own_order('btc_usdt', 'buy', '100'))
        self.assertEqual(len(self.wire.sent), 1)

    def test_removing_best_price_preserves_other_orders_at_same_level_and_next_level(self):
        first = self.resting('ask-one', owner='manual')
        second = self.resting('ask-two', owner='external')
        self.resting('ask-next', price='101')
        self.service.replace_order(first['order_id'], dict(first, status='2', filled='1', leaves='0'))
        self.assertTrue(self.service.crossing_own_order('btc_usdt', 'buy', '100'))
        self.service.replace_order(second['order_id'], dict(second, status='4', leaves='0'))
        self.assertFalse(self.service.crossing_own_order('btc_usdt', 'buy', '100'))
        self.assertTrue(self.service.crossing_own_order('btc_usdt', 'buy', '101'))

    def test_ten_thousand_order_updates_and_cross_checks_do_not_scan_history(self):
        class GuardedHistory(dict):
            sealed = False
            def items(self):
                if self.sealed:
                    raise AssertionError('scanned complete order history')
                return super().items()
            def values(self):
                if self.sealed:
                    raise AssertionError('scanned complete order history')
                return super().values()
            def __iter__(self):
                if self.sealed:
                    raise AssertionError('scanned complete order history')
                return super().__iter__()
        self.service.orders = GuardedHistory({str(i): dict(order_id=str(i), owner='external',
            symbol='btc_usdt', side='2', price=str(100 + i), quantity='1', filled='0',
            leaves='1', status='0', listed_open=True) for i in range(10000)})
        self.service._rebuild_order_indexes()
        self.service.orders.sealed = True
        for i in range(10000):
            price = str(100 + i)
            self.assertTrue(self.service.crossing_own_order('btc_usdt', 'buy', price))
            old = self.service.orders[str(i)]
            self.service.replace_order(str(i), dict(old, status='4', leaves='0'))
            self.assertFalse(self.service.crossing_own_order('btc_usdt', 'buy', price))
        self.assertEqual(self.service.open_order_count(), 0)

    def test_recovered_unknown_reservation_survives_until_reconciliation(self):
        old = self.resting('late-ack', side='sell')
        op = operation(self.service, 'recovered')
        op['payload']['side'] = 'sell'
        op.update(status='unknown', phase='sending')
        self.service._rebuild_order_indexes()
        self.assertIn(op['id'], self.service._self_trade_pending)
        self.service.settle_order_funds(op)
        self.assertIn(op['id'], self.service._self_trade_pending)
        self.service.settle_order_funds(op, reconciled=True)
        self.assertNotIn(op['id'], self.service._self_trade_pending)
        # Releasing the unknown reservation must preserve the actual live order.
        self.assertTrue(self.service.crossing_own_order('btc_usdt', 'buy', '100'))
        self.service.replace_order(old['order_id'], dict(old, status='4', leaves='0'))
        self.assertFalse(self.service.crossing_own_order('btc_usdt', 'buy', '100'))


if __name__ == '__main__':
    unittest.main()
