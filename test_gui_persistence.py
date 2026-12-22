"""Managed scripts wait through transient problems and end only on explicit stop."""
import asyncio
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from gui_strategies import Context, run_job, start_job, update_depth
from test_event_maker import MakerHarness


async def until(predicate):
    for _ in range(1000):
        if predicate():return
        await asyncio.sleep(0)
    raise AssertionError('Expected persistent-job observation was not reached')


class PersistentJobTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelling_recovery_backoff_does_not_end_job_or_cleanup_orders(self):
        h = MakerHarness(('aaa_usdt',))
        waiting, resumed = asyncio.Event(), asyncio.Event()
        attempts = []
        async def script(context, settings):
            attempts.append(1)
            if len(attempts)==1:raise OSError('Temporary dependency unavailable')
            resumed.set()
            await context.stop.wait()
        async def backoff(context, seconds):
            waiting.set()
            await asyncio.Event().wait()
        spec = NS(loader=NS(exec_module=Mock()))
        with patch('gui_strategies.importlib.util.spec_from_file_location', return_value=spec), \
             patch('gui_strategies.importlib.util.module_from_spec', return_value=NS(run=script)), \
             patch.object(Context, 'sleep', backoff), \
             patch('gui_strategies.cleanup', new_callable=AsyncMock) as cleanup:
            task = asyncio.create_task(run_job(h.service, h.job))
            await waiting.wait()
            task.cancel()
            await asyncio.wait_for(resumed.wait(), 1)
            self.assertFalse(task.done())
            self.assertFalse(h.context.stop.is_set())
            cleanup.assert_not_awaited()
            h.context.stop.set()
            await task
            cleanup.assert_awaited_once()
        self.assertEqual(h.job['status'], 'stopped')

    async def test_start_accepts_transient_offline_unfunded_unavailable_markets_as_waiting(self):
        h = MakerHarness()
        h.service.jobs.clear()
        h.service.require_connected.side_effect = ValueError('Disconnected')
        h.service.funds.available.return_value = 0
        h.service.prices.get = Mock(side_effect=ValueError('No reference yet'))
        result = await start_job(h.service, dict(symbols=h.symbols))
        job_id = result['job_id']
        task = h.service.job_tasks[job_id]
        try:
            await until(lambda:h.service.jobs[job_id]['status']=='waiting')
            self.assertFalse(task.done())
            self.assertFalse(h.service.stop_events[job_id].is_set())
            self.assertEqual(h.service.jobs[job_id]['settings']['symbols'], h.symbols)
            h.service.refresh_orders.assert_not_awaited()
            h.service.command.assert_not_awaited()
        finally:
            h.service.stop_events[job_id].set()
            h.service.maker_wakeup.set()
            await task

    async def test_unexpected_script_failure_restarts_without_cleanup_until_user_stops(self):
        h = MakerHarness(('aaa_usdt',))
        h.acknowledge('order', dict(symbol='aaa_usdt', side='buy', price='99.9', quantity='1'))
        resumed = asyncio.Event()
        calls = []
        async def script(context, settings):
            calls.append(1)
            if len(calls)==1:raise RuntimeError('Temporary script dependency failure')
            resumed.set()
            await context.stop.wait()
        async def immediate_retry(context, seconds):
            await asyncio.sleep(0)
        module = NS(run=script)
        spec = NS(loader=NS(exec_module=Mock()))
        with patch('gui_strategies.importlib.util.spec_from_file_location', return_value=spec), \
             patch('gui_strategies.importlib.util.module_from_spec', return_value=module), \
             patch.object(Context, 'sleep', immediate_retry), \
             patch('gui_strategies.cleanup', new_callable=AsyncMock) as cleanup:
            task = asyncio.create_task(run_job(h.service, h.job))
            await asyncio.wait_for(resumed.wait(), 1)
            self.assertFalse(task.done())
            self.assertFalse(h.context.stop.is_set())
            self.assertEqual(len(h.open_orders('job')), 1)
            cleanup.assert_not_awaited()
            h.context.stop.set()
            await task
            cleanup.assert_awaited_once()
        self.assertEqual(h.job['status'], 'stopped')

    async def test_cumulative_fill_remains_a_per_market_statistic_without_limit(self):
        h = MakerHarness()
        for symbol, quantity in (('aaa_usdt', '2'), ('bbb_usdt', '3')):
            h.acknowledge('order', dict(symbol=symbol, side='buy', price='100', quantity=quantity))
            h.fill('order-'+str(h.sequence))
        update_depth(h.service, h.job)
        self.assertEqual(h.job['depth']['aaa_usdt']['filled_quote'], '200')
        self.assertEqual(h.job['depth']['bbb_usdt']['filled_quote'], '300')
        self.assertNotIn('max_filled_quote', h.settings)
        self.assertNotIn('duration_seconds', h.settings)
        self.assertNotIn('max_mid_move_bps', h.settings)


if __name__ == '__main__':
    unittest.main()
