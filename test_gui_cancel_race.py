"""A cancel/close race succeeds only with authoritative terminal order evidence."""
import asyncio
import time
import unittest

from fix_codec import Message
from test_gui_pipeline import make_service, operation, wait_until


class CancelRaceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.service, self.wire = make_service()
        self.oid = '0x' + 'a' * 64
        self.cl = 'original-order'
        self.service.ownership[self.cl] = 'maker-one'
        self.service.fix._append_known_order(dict(ids={self.cl}, cl_ord_id=self.cl,
            order_id=self.oid, symbol='btc_usdt', side='1', ord_type='2', status='0'))
        self.reset_order()
        self.tasks = []

    def reset_order(self):
        self.service.replace_order(self.oid, dict(order_id=self.oid, cl_ord_id=self.cl,
            owner='maker-one', symbol='btc_usdt', side='1', price='100', quantity='1',
            filled='0', leaves='1', status='0', exec_type='0', listed_open=True))

    async def asyncTearDown(self):
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.service.fix.close()

    async def start_cancel(self, identity='cancel'):
        op = operation(self.service, identity, kind='cancel', payload={'order_id': self.oid})
        task = asyncio.create_task(self.service.perform(op))
        self.tasks.append(task)
        await wait_until(lambda: op.get('request_cl_ord_id') is not None)
        await wait_until(lambda: any(request.msg_type == 'F' and request.get(11) == op['request_cl_ord_id'] for request in self.wire.sent))
        return op, task

    async def receive(self, fields, role='DC'):
        msg = Message(list(fields.items()))
        msg.received_at_ns = time.perf_counter_ns()
        await self.service.fix.queue.put((role, msg))
        await asyncio.sleep(0)

    async def order_report(self, status='2', *, order_id=None, query=None, exec_id='fill', leaves=None):
        terminal = status in ('2', '4', '8', 'C')
        fields = {35: '8', 11: self.cl, 37: order_id or self.oid, 55: 'btc_usdt',
                  54: '1', 38: '1', 44: '100', 39: status, 150: 'I' if query else 'F' if status == '2' else status,
                  14: '1' if status == '2' else '0', 151: leaves if leaves is not None else '0' if terminal else '1',
                  17: exec_id, 6: '100' if status == '2' else '0', 40: '2'}
        if query is not None:
            fields[790] = query.get(790)
        await self.receive(fields)

    async def reject(self, op, *, order_id='target', text='already_closed', status='2'):
        fields = {35: '9', 11: op['request_cl_ord_id'], 41: self.cl, 39: status,
                  102: '0', 434: '1', 58: text}
        if order_id is not None:
            fields[37] = self.oid if order_id == 'target' else order_id
        await self.receive(fields, 'OE')

    def assert_completed_terminal(self, op):
        self.assertEqual(op['status'], 'completed', op.get('error'))
        self.assertEqual(op['phase'], 'already_terminal')
        self.assertEqual(op['fix_response']['type'], '9')
        self.assertEqual(op['fix_response']['text'], 'already_closed')
        self.assertEqual(op['fix_response']['order_id'], self.oid)
        self.assertEqual(op['fix_response']['orig_cl_ord_id'], self.cl)
        self.assertEqual(op['fix_response']['reject_reason'], '0')
        self.assertEqual(op['fix_response']['response_to'], '1')
        self.assertEqual(self.service.open_order_count('maker-one'), 0)
        saved = self.service.store.saved['operations'][op['id']]
        self.assertEqual(saved['phase'], 'already_terminal')
        self.assertEqual(saved['fix_response']['type'], '9')

    async def test_dc_fill_before_cancel_reject_completes_without_status_request(self):
        op, task = await self.start_cancel()
        await self.order_report('2')
        await self.reject(op)
        await task
        self.assert_completed_terminal(op)
        self.assertEqual([request.msg_type for request in self.wire.sent], ['F'])
        self.assertEqual(self.service.orders[self.oid]['filled'], '1')

    async def test_other_terminal_execution_reports_before_reject_are_idempotent(self):
        for number, status in enumerate(('4', '8', 'C')):
            with self.subTest(status=status):
                self.reset_order()
                op, task = await self.start_cancel('cancel-' + status)
                await self.order_report(status, exec_id='terminal-' + status)
                await self.reject(op, status=status)
                await task
                self.assert_completed_terminal(op)
        self.assertEqual([request.msg_type for request in self.wire.sent], ['F', 'F', 'F'])

    async def test_reject_before_fill_queries_status_once_and_retains_original_reject(self):
        op, task = await self.start_cancel()
        await self.reject(op)
        await self.wire.wait_sent(2)
        query = self.wire.sent[-1]
        self.assertEqual(query.msg_type, 'H')
        self.assertEqual(op['phase'], 'confirming')
        self.assertFalse(task.done())
        original_ack_ms = op['ack_ms']
        original_response = dict(op['fix_response'])
        await self.order_report('2', query=query, exec_id='status-filled')
        await task
        self.assert_completed_terminal(op)
        self.assertEqual(op['ack_ms'], original_ack_ms)
        self.assertEqual(op['fix_response'], original_response)
        self.assertEqual([request.msg_type for request in self.wire.sent], ['F', 'H'])

    async def test_wrong_or_missing_reject_order_id_cannot_claim_target_completed(self):
        for suffix, wrong_id in (('wrong', '0x' + 'b' * 64), ('missing', None)):
            with self.subTest(order_id=wrong_id):
                self.reset_order()
                op, task = await self.start_cancel('cancel-' + suffix)
                await self.order_report('2', exec_id='fill-' + suffix)
                await self.reject(op, order_id=wrong_id)
                await task
                self.assertEqual(op['status'], 'failed')
                self.assertEqual(op['phase'], 'rejected')
        self.assertEqual([request.msg_type for request in self.wire.sent], ['F', 'F'])

    async def test_other_reject_is_not_masked_even_when_target_has_filled(self):
        op, task = await self.start_cancel()
        await self.order_report('2')
        await self.reject(op, text='unknown_order')
        await task
        self.assertEqual(op['status'], 'failed')
        self.assertEqual(op['phase'], 'rejected')
        self.assertEqual(op['fix_response']['text'], 'unknown_order')
        self.assertEqual([request.msg_type for request in self.wire.sent], ['F'])

    async def test_live_status_query_does_not_convert_rejection_to_success(self):
        op, task = await self.start_cancel()
        await self.reject(op)
        await self.wire.wait_sent(2)
        query = self.wire.sent[-1]
        self.assertEqual(query.msg_type, 'H')
        await self.order_report('0', query=query, exec_id='status-open')
        await task
        self.assertEqual(op['status'], 'unknown')
        self.assertNotEqual(op['phase'], 'already_terminal')
        self.assertEqual(self.service.orders[self.oid]['status'], '0')
        self.assertEqual(self.service.open_order_count('maker-one'), 1)
        self.assertEqual([request.msg_type for request in self.wire.sent], ['F', 'H'])

    async def test_status_timeout_stays_unknown_and_never_resends_cancel(self):
        self.service.fix.timeout = .03
        op, task = await self.start_cancel()
        await self.reject(op)
        await self.wire.wait_sent(2)
        await task
        self.assertEqual(op['status'], 'unknown')
        self.assertNotEqual(op['phase'], 'already_terminal')
        self.assertEqual([request.msg_type for request in self.wire.sent], ['F', 'H'])
        self.assertEqual(self.service.orders[self.oid]['leaves'], '1')

    async def test_query_id_match_but_wrong_order_id_cannot_close_target(self):
        op, task = await self.start_cancel()
        await self.reject(op)
        await self.wire.wait_sent(2)
        query = self.wire.sent[-1]
        await self.order_report('2', order_id='0x' + 'b' * 64, query=query, exec_id='wrong-order-status')
        await task
        self.assertEqual(op['status'], 'unknown')
        self.assertNotEqual(op['phase'], 'already_terminal')
        self.assertEqual(self.service.orders[self.oid]['status'], '0')

    async def test_terminal_status_with_nonzero_leaves_requires_confirmation(self):
        op, task = await self.start_cancel()
        await self.order_report('2', leaves='1')
        await self.reject(op)
        await self.wire.wait_sent(2)
        query = self.wire.sent[-1]
        self.assertEqual(query.msg_type, 'H')
        await self.order_report('2', leaves='1', query=query, exec_id='invalid-terminal-status')
        await task
        self.assertEqual(op['status'], 'unknown')
        self.assertNotEqual(op['phase'], 'already_terminal')


if __name__ == '__main__':
    unittest.main()
