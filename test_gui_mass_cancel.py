"""Confirmed market-scope FIX q cancellation and read-only reconciliation."""
import asyncio
from types import SimpleNamespace as NS
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fix_codec import Message
from gui_core import GuiClient, Service
from gui_mass_cancel import preview, execute, reconcile
from gui_strategies import cleanup, ensure_controls


def fixture():
    s=Service.__new__(Service)
    s.require_connected=Mock();s.save=Mock();s.log=Mock()
    s.jobs={'job':dict(id='job',status='stopped',settings=dict(script='depth_maker',symbols=['btc_usdt','eth_usdt']))}
    s.job_tasks={};s.stop_events={};s.operations={};s.tasks={};s.current_operation=None
    s.maker_wakeup=asyncio.Event();s.fix_lock=asyncio.Lock();s.script_lock=asyncio.Lock()
    s.settle_order_funds=Mock()
    s.fix=NS(markets={x:None for x in ('btc_usdt','eth_usdt','sol_usdt')},pending_requests=set())
    s.orders={
        'own-btc':dict(order_id='own-btc',symbol='btc_usdt',owner='job',status='0',listed_open=True),
        'manual-btc':dict(order_id='manual-btc',symbol='btc_usdt',owner='manual',status='0',listed_open=True),
        'client-eth':dict(order_id='client-eth',symbol='eth_usdt',owner='external',status='0',listed_open=True),
        'outside':dict(order_id='outside',symbol='sol_usdt',owner='manual',status='0',listed_open=True),
    }
    s.refresh_orders=AsyncMock()
    async def command(args,op=None):
        if args[0]=='status':
            return [{'event':'fix','fields':[{'tag':tag,'value':value} for tag,value in {
                35:'8',150:'I',39:'8',103:'5',37:'NONE',11:args[1],
                55:args[3],54:'1' if args[5]=='buy' else '2',151:'0'}.items()]}]
        assert args[:2]==['mass-cancel','--symbol']
        symbol=args[2]
        op.update(phase='acknowledged',request_cl_ord_id='q-'+symbol,ack_ms=1.5,
                  fix_response={'type':'r','mass_cancel_response':'1'})
        for oid,row in list(s.orders.items()):
            if row['symbol']==symbol:s.replace_order(oid,dict(row,status='4',listed_open=False))
    s.command=AsyncMock(side_effect=command)
    return s


async def operation(s,after='stop'):
    check=await preview(s,'job',after)
    op=dict(id='mass',kind='script_mass_cancel',payload={'ticket':check['ticket']},status='queued')
    s.operations['mass']=op
    return op,check


def empty_scope(s):
    for oid,row in list(s.orders.items()):
        if row['symbol'] in ('btc_usdt','eth_usdt'):
            s.replace_order(oid,dict(row,status='4',listed_open=False))


def unknown_order(s,symbol='btc_usdt',key='uncertain'):
    op=dict(id=key,kind='order',status='unknown',phase='sending',job_id='job',
            symbol=symbol,side='buy',cl_ord_id='client-'+key,request_cl_ord_id='client-'+key,
            payload={'symbol':symbol,'side':'buy'})
    s.operations[key]=op
    s.fix.pending_requests.add(op['request_cl_ord_id'])
    return op


class MassCancelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Existing failure tests use immediate snapshots; timing behavior is
        # exercised separately with a deterministic settlement clock below.
        pacing = patch('gui_mass_cancel.SETTLEMENT_TIMEOUT_SECONDS', 0)
        pacing.start()
        self.addCleanup(pacing.stop)

    async def test_cleanup_during_pending_mass_never_sends_individual_cancels(self):
        s=fixture();s.jobs['job']['mass_cancel_in_progress']=True
        with patch('gui_strategies.action',new=AsyncMock()) as cancel:
            with self.assertRaisesRegex(RuntimeError,'Mass cancellation is active'):
                await cleanup(s,s.jobs['job'])
            cancel.assert_not_awaited()
        self.assertEqual(s.orders['own-btc']['status'],'0')

    async def test_overlapping_active_or_unresolved_scope_blocks_cleanup_without_job_flag(self):
        for status,needs_reconciliation in [('running',False),('failed',True),('unknown',False)]:
            with self.subTest(status=status):
                s=fixture()
                s.operations['mass']=dict(kind='script_mass_cancel',status=status,
                    mass_cancel={'markets':['btc_usdt'],'requires_reconciliation':needs_reconciliation})
                s._unresolved={'mass'}
                with patch('gui_strategies.action',new=AsyncMock()) as cancel:
                    with self.assertRaisesRegex(RuntimeError,'per-order cleanup is blocked'):
                        await cleanup(s,s.jobs['job'])
                    cancel.assert_not_awaited()

    async def test_unrelated_mass_scope_does_not_block_owned_cleanup(self):
        s=fixture()
        s.operations['mass']=dict(kind='script_mass_cancel',status='running',mass_cancel={'markets':['sol_usdt']})
        async def cancel(service,job,kind,payload):
            oid=payload['order_id'];service.replace_order(oid,dict(service.orders[oid],status='4',listed_open=False))
        with patch('gui_strategies.action',side_effect=cancel) as action:
            await cleanup(s,s.jobs['job'])
        action.assert_awaited_once_with(s,s.jobs['job'],'cancel',{'order_id':'own-btc'})
        self.assertEqual(s.orders['manual-btc']['status'],'0')

    async def test_cleanup_rechecks_mass_scope_between_batches(self):
        s=fixture();s.jobs['job']['settings']['max_in_flight']=1
        s.replace_order('client-eth',dict(s.orders['client-eth'],owner='job'))
        async def cancel(service,job,kind,payload):
            oid=payload['order_id'];service.replace_order(oid,dict(service.orders[oid],status='4',listed_open=False))
            service.operations['mass']=dict(kind='script_mass_cancel',status='running',mass_cancel={'markets':['eth_usdt']})
        with patch('gui_strategies.action',side_effect=cancel) as action:
            with self.assertRaisesRegex(RuntimeError,'per-order cleanup is blocked'):
                await cleanup(s,s.jobs['job'])
        action.assert_awaited_once()
        self.assertEqual(s.orders['client-eth']['status'],'0')

    async def test_accepted_r_waits_for_delayed_cancel_reports_without_resending(self):
        s=fixture();op,check=await operation(s)
        clock=[0.0]
        async def ack_only(args,operation):
            operation.update(phase='acknowledged',request_cl_ord_id='q-'+args[2],
                             fix_response={'type':'r','mass_cancel_response':'1'})
        async def delayed_inventory():
            if s.refresh_orders.await_count==4:
                s.replace_order('own-btc',dict(s.orders['own-btc'],status='4',listed_open=False))
            elif s.refresh_orders.await_count>=5:
                empty_scope(s)
        async def advance(delay):
            self.assertEqual(op['phase'],'confirming')
            self.assertFalse(op['mass_cancel']['cancellation_verified'])
            clock[0]+=delay
            await asyncio.sleep(0)
        s.command=AsyncMock(side_effect=ack_only)
        s.refresh_orders.side_effect=delayed_inventory
        with patch('gui_mass_cancel.SETTLEMENT_TIMEOUT_SECONDS',10), \
             patch('gui_mass_cancel._settlement_now',side_effect=lambda:clock[0]), \
             patch('gui_mass_cancel._settlement_sleep',side_effect=advance):
            await s.perform(op)
        self.assertEqual(op['status'],'completed')
        self.assertEqual(s.jobs['job']['status'],'stopped')
        self.assertTrue(op['mass_cancel']['cancellation_verified'])
        self.assertEqual(op['mass_cancel']['settlement_verification']['status'],'empty')
        self.assertEqual(op['mass_cancel']['settlement_verification']['checks'],3)
        self.assertEqual(op['mass_cancel']['settlement_verification']['first_remaining_orders'],3)
        self.assertEqual(op['mass_cancel']['settlement_verification']['elapsed_seconds'],0.5)
        self.assertEqual([call.args[0] for call in s.command.await_args_list],
                         [['mass-cancel','--symbol','btc_usdt'],['mass-cancel','--symbol','eth_usdt']])

    async def test_persistent_remaining_orders_exhaust_bounded_read_only_window(self):
        s=fixture();op,check=await operation(s)
        clock=[0.0]
        async def ack_only(args,operation):operation['phase']='acknowledged'
        async def advance(delay):
            clock[0]+=delay
            await asyncio.sleep(0)
        s.command=AsyncMock(side_effect=ack_only)
        with patch('gui_mass_cancel.SETTLEMENT_TIMEOUT_SECONDS',0.5), \
             patch('gui_mass_cancel._settlement_now',side_effect=lambda:clock[0]), \
             patch('gui_mass_cancel._settlement_sleep',side_effect=advance):
            await s.perform(op)
        self.assertEqual(op['status'],'failed')
        self.assertEqual(op['phase'],'partial')
        self.assertTrue(op['mass_cancel']['requires_reconciliation'])
        self.assertFalse(op['mass_cancel']['cancellation_verified'])
        self.assertEqual(op['mass_cancel']['remaining_orders'],3)
        self.assertEqual(op['mass_cancel']['settlement_verification']['status'],'partial')
        self.assertEqual(op['mass_cancel']['settlement_verification']['checks'],2)
        self.assertEqual(op['mass_cancel']['settlement_verification']['elapsed_seconds'],0.5)
        self.assertEqual(s.command.await_count,2)

    async def test_settlement_deadline_bounds_an_unanswered_inventory_query(self):
        s=fixture();op,check=await operation(s)
        cancelled=asyncio.Event()
        async def refresh():
            if s.refresh_orders.await_count==3:
                try:await asyncio.Event().wait()
                finally:cancelled.set()
        s.refresh_orders.side_effect=refresh
        with patch('gui_mass_cancel.SETTLEMENT_TIMEOUT_SECONDS',0.01):
            await asyncio.wait_for(s.perform(op),1)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(op['status'],'unknown')
        self.assertEqual(op['phase'],'confirming')
        self.assertFalse(op['mass_cancel']['cancellation_verified'])
        self.assertTrue(op['mass_cancel']['requires_reconciliation'])
        self.assertEqual(op['mass_cancel']['settlement_verification']['status'],'query_failed')
        self.assertIn('authoritative mass-cancel inventory',op['error'])
        self.assertEqual(s.command.await_count,2)

    async def test_restart_preview_binds_action_and_copies_settings(self):
        s=fixture();s.jobs['job']['name']='Original run'
        s.jobs['job']['settings']['bands']=[{'percent':'0.1','bid_target':'100'}]
        unknown_order(s)
        unknown_order(s,'sol_usdt','outside-uncertain')
        check=await preview(s,'job','restart')
        self.assertEqual(check['after'],'restart')
        self.assertEqual(check['unresolved_order_count'],1)
        self.assertEqual(check['restart_settings']['name'],'Original run')
        check['after']='stop'
        check['restart_settings']['bands'][0]['bid_target']='999'
        s.jobs['job']['settings']['bands'][0]['bid_target']='888'
        retained=s.mass_cancel_previews[check['ticket']][1]
        self.assertEqual(retained['after'],'restart')
        self.assertEqual(retained['restart_settings']['bands'][0]['bid_target'],'100')
        with self.assertRaisesRegex(ValueError,'stop or restart'):
            await preview(s,'job','anything')

    async def test_empty_af_with_uncertain_order_sends_q_then_resolves_h_before_stop(self):
        s=fixture();empty_scope(s);old=unknown_order(s)
        op,check=await operation(s)
        self.assertEqual(check['total_orders'],0)
        self.assertEqual(check['unresolved_order_count'],1)
        result=await execute(s,op,check['ticket'])
        commands=[call.args[0] for call in s.command.await_args_list]
        self.assertEqual(commands,[['mass-cancel','--symbol','btc_usdt'],
                                   ['status','client-uncertain','--symbol','btc_usdt','--side','buy']])
        self.assertEqual(old['status'],'completed')
        self.assertEqual(s.jobs['job']['status'],'stopped')
        self.assertTrue(result['cancellation_verified'])
        self.assertEqual(op['mass_cancel']['unresolved_order_count'],0)
        self.assertEqual(op['mass_cancel']['reconciled_order_operations'],['uncertain'])
        self.assertNotIn('client-uncertain',s.fix.pending_requests)
        self.assertFalse(any(args[0]=='cancel' for args in commands))

    async def test_status_query_failure_keeps_verified_cancel_reconcilable_without_q_retry(self):
        s=fixture();empty_scope(s);old=unknown_order(s)
        op,check=await operation(s,'restart')
        original=s.command.side_effect
        async def command(args,op=None):
            if args[0]=='status':raise TimeoutError('Status query timed out')
            return await original(args,op)
        s.command=AsyncMock(side_effect=command)
        with patch('gui_strategies.start_job',new=AsyncMock()) as start:
            await s.perform(op)
            self.assertEqual(op['status'],'unknown')
            self.assertEqual(op['phase'],'confirming')
            self.assertTrue(op['mass_cancel']['cancellation_verified'])
            self.assertTrue(op['mass_cancel']['requires_reconciliation'])
            self.assertIn('Status query timed out',op['mass_cancel']['reconciliation_error'])
            self.assertEqual(old['status'],'unknown')
            with self.assertRaisesRegex(TimeoutError,'Status query'):
                await reconcile(s,op)
            start.assert_not_awaited()
        q_calls=[call for call in s.command.await_args_list if call.args[0][0]=='mass-cancel']
        self.assertEqual(len(q_calls),1,'Reconciliation must never resend q')

    async def test_restart_waits_for_empty_verification_and_uses_ticket_settings_under_lock(self):
        s=fixture();s.jobs['job']['name']='Core liquidity'
        s.jobs['job']['settings'].update(max_in_flight=32,bands=[{'percent':'0.5'}])
        op,check=await operation(s,'restart')
        s.jobs['job']['settings']['max_in_flight']=999
        async def start(service,settings):
            self.assertTrue(service.script_lock.locked())
            self.assertEqual(service.jobs['job']['status'],'stopped')
            self.assertFalse([row for row in service.open_orders() if row['symbol'] in check['markets']])
            self.assertEqual(settings['max_in_flight'],32)
            self.assertEqual(settings['name'],'Core liquidity')
            self.assertTrue(op['mass_cancel']['cancellation_verified'])
            return {'job_id':'new-job'}
        with patch('gui_strategies.start_job',side_effect=start) as started:
            await s.perform(op)
        started.assert_awaited_once()
        self.assertEqual(op['status'],'completed')
        self.assertEqual(op['result']['new_job_id'],'new-job')
        self.assertEqual(op['mass_cancel']['new_job_id'],'new-job')
        self.assertEqual(len(s.command.await_args_list),2)

    async def test_final_mass_status_failure_requires_reconciliation_without_claiming_verified(self):
        s=fixture();op,check=await operation(s,'restart')
        async def refresh():
            if s.refresh_orders.await_count==3:raise TimeoutError('AF verification timed out')
        s.refresh_orders.side_effect=refresh
        with patch('gui_strategies.start_job',new=AsyncMock()) as start:
            await s.perform(op)
            start.assert_not_awaited()
        self.assertEqual(op['status'],'unknown')
        self.assertFalse(op['mass_cancel']['cancellation_verified'])
        self.assertTrue(op['mass_cancel']['requires_reconciliation'])
        self.assertIn('AF verification',op['mass_cancel']['reconciliation_error'])
        self.assertEqual(s.command.await_count,2)

    async def test_rejected_q_never_starts_new_run(self):
        s=fixture();op,check=await operation(s,'restart')
        async def reject(args,op):
            op['phase']='rejected'
            raise ValueError('Mass cancel rejected')
        s.command=AsyncMock(side_effect=reject)
        with patch('gui_strategies.start_job',new=AsyncMock()) as start:
            await s.perform(op)
            self.assertEqual(op['status'],'failed')
            start.assert_not_awaited()
        self.assertFalse(op['mass_cancel']['cancellation_verified'])

    async def test_restart_failure_reports_successful_cancellation_separately(self):
        s=fixture();op,check=await operation(s,'restart')
        with patch('gui_strategies.start_job',new=AsyncMock(side_effect=ValueError('Insufficient funding'))) as start:
            await s.perform(op)
            self.assertEqual(op['status'],'completed')
            self.assertEqual(op['phase'],'verified')
            self.assertEqual(op['result']['status'],'stopped')
            self.assertEqual(op['result']['restart_error'],'Insufficient funding')
            self.assertTrue(op['result']['cancellation_verified'])
            self.assertFalse(op['mass_cancel']['requires_reconciliation'])
            # Re-reading a completed cancellation must not retry a failed start.
            await reconcile(s,op)
            start.assert_awaited_once()
        self.assertNotIn('new_job_id',op['result'])

    async def test_historical_empty_verified_failure_resolves_unknown_order_before_stop(self):
        s=fixture();empty_scope(s);old=unknown_order(s)
        op=dict(id='old-mass',kind='script_mass_cancel',status='failed',phase='verified',
                mass_cancel=dict(job_id='job',markets=['btc_usdt','eth_usdt'],attempts=[],verified_empty=True,
                                 requires_reconciliation=False))
        s.operations[op['id']]=op
        result=await reconcile(s,op)
        self.assertEqual(old['status'],'completed')
        self.assertEqual(op['status'],'completed')
        self.assertEqual(s.jobs['job']['status'],'stopped')
        self.assertTrue(result['reconciled_without_resend'])
        self.assertEqual([call.args[0][0] for call in s.command.await_args_list],['status'])

    async def test_late_order_after_verified_af_never_falls_back_to_per_order_cancel(self):
        s=fixture();op,check=await operation(s)
        async def refresh():
            # Preview, pre-q, first verification, post-H verification, cleanup.
            if s.refresh_orders.await_count==5:
                s.replace_order('late',dict(order_id='late',symbol='btc_usdt',owner='job',status='0',listed_open=True))
        s.refresh_orders.side_effect=refresh
        await s.perform(op)
        self.assertEqual(op['status'],'unknown')
        self.assertTrue(op['mass_cancel']['cancellation_verified'])
        self.assertTrue(op['mass_cancel']['requires_reconciliation'])
        self.assertIn('No per-order cancellation',op['mass_cancel']['reconciliation_error'])
        self.assertEqual([call.args[0][0] for call in s.command.await_args_list],['mass-cancel','mass-cancel'])
        self.assertNotIn('mass_cancel_verified_stop',s.jobs['job'])

    async def test_preview_exposes_manual_and_other_client_orders_without_mutation(self):
        s=fixture();check=await preview(s,'job')
        self.assertEqual(check['markets'],['btc_usdt','eth_usdt'])
        self.assertEqual((check['total_orders'],check['script_orders'],check['other_orders']),(3,1,2))
        self.assertIn('ALL orders',check['scope_description'])
        self.assertIn('other clients',check['scope_description'])
        self.assertEqual(check['expires_in_seconds'],90)
        s.command.assert_not_awaited();s.refresh_orders.assert_awaited_once()

    async def test_ticket_expires_before_any_q(self):
        s=fixture();op,check=await operation(s)
        s.mass_cancel_previews[check['ticket']]=(time.monotonic()-1,check)
        with self.assertRaisesRegex(ValueError,'expired'):
            await execute(s,op,check['ticket'])
        s.command.assert_not_awaited()

    async def test_exactly_one_scoped_q_per_nonempty_market_and_outside_orders_untouched(self):
        s=fixture();op,check=await operation(s)
        result=await execute(s,op,check['ticket'])
        self.assertEqual([x.args[0] for x in s.command.await_args_list],
                         [['mass-cancel','--symbol','btc_usdt'],['mass-cancel','--symbol','eth_usdt']])
        self.assertTrue(result['verified_empty'])
        self.assertEqual(result['status'],'stopped')
        self.assertEqual(s.orders['outside']['status'],'0')
        self.assertEqual(len(op['mass_cancel']['attempts']),2)
        self.assertTrue(all(x['request_cl_ord_id'] for x in op['mass_cancel']['attempts']))
        self.assertGreaterEqual(s.refresh_orders.await_count,3)
        with self.assertRaisesRegex(ValueError,'already used'):
            await execute(s,op,check['ticket'])
        self.assertEqual(s.command.await_count,2)

    async def test_empty_market_is_skipped_but_remaining_scope_is_verified(self):
        s=fixture();s.replace_order('client-eth',dict(s.orders['client-eth'],status='4',listed_open=False))
        op,check=await operation(s)
        result=await execute(s,op,check['ticket'])
        self.assertEqual(result['sent_markets'],['btc_usdt'])
        self.assertTrue(result['verified_empty'])

    async def test_ack_does_not_count_as_success_if_af_still_lists_orders(self):
        s=fixture();op,check=await operation(s)
        async def acknowledged_only(args,op):op['phase']='acknowledged'
        s.command=AsyncMock(side_effect=acknowledged_only)
        await s.perform(op)
        self.assertEqual(op['status'],'failed')
        self.assertEqual(op['phase'],'partial')
        self.assertFalse(op['mass_cancel']['verified_empty'])
        self.assertTrue(op['mass_cancel']['requires_reconciliation'])
        self.assertEqual(op['mass_cancel']['remaining_orders'],3)
        self.assertEqual(s.command.await_count,2)

    async def test_partial_scope_blocks_new_orders_and_overlapping_mass_retry(self):
        s=fixture();op,check=await operation(s)
        async def acknowledged_only(args,op):op['phase']='acknowledged'
        s.command=AsyncMock(side_effect=acknowledged_only)
        await s.perform(op)
        self.assertEqual(op['status'],'failed')
        with self.assertRaisesRegex(ValueError,'requires reconciliation'):
            s.check_order_barrier('btc_usdt')
        s.check_order_barrier('sol_usdt')
        check2=await preview(s,'job')
        retry=dict(id='retry',kind='script_mass_cancel',status='queued',payload={'ticket':check2['ticket']})
        s.operations['retry']=retry
        with self.assertRaisesRegex(ValueError,'overlapping'):
            await execute(s,retry,check2['ticket'])
        self.assertEqual(s.command.await_count,2)
        empty_scope(s)
        await reconcile(s,op)
        s.check_order_barrier('btc_usdt')
        self.assertEqual(s.command.await_count,2)

    async def test_definitive_first_request_reject_does_not_leave_scope_frozen(self):
        s=fixture();op,check=await operation(s)
        async def rejected(args,op):
            op['phase']='rejected';raise ValueError('r/531=0')
        s.command=AsyncMock(side_effect=rejected)
        await s.perform(op)
        self.assertEqual(op['status'],'failed')
        self.assertEqual(op['mass_cancel']['attempts'][0]['status'],'rejected')
        self.assertFalse(op['mass_cancel']['requires_reconciliation'])
        s.check_order_barrier('btc_usdt')
        s.command.assert_awaited_once()

    async def test_timeout_is_unknown_and_reconcile_never_resends_q(self):
        s=fixture();op,check=await operation(s)
        async def timeout(args,op):
            op.update(phase='sending',request_cl_ord_id='uncertain-q')
            s.fix.pending_requests.add('uncertain-q')
            raise TimeoutError('No mass-cancel response')
        s.command=AsyncMock(side_effect=timeout)
        await s.perform(op)
        self.assertEqual(op['status'],'unknown')
        self.assertEqual(op['mass_cancel']['attempts'][0]['status'],'unknown')
        with self.assertRaisesRegex(ValueError,'unknown'):
            s.check_order_barrier('btc_usdt')
        # An uncertain request freezes its recorded scope, not other markets.
        s.check_order_barrier('sol_usdt')
        with self.assertRaisesRegex(RuntimeError,'No FIX q request was resent'):
            await reconcile(s,op)
        s.command.assert_awaited_once()
        empty_scope(s)
        result=await reconcile(s,op)
        self.assertTrue(result['reconciled_without_resend'])
        self.assertEqual(op['status'],'completed')
        self.assertNotIn('uncertain-q',s.fix.pending_requests)
        s.command.assert_awaited_once()

    async def test_unknown_scope_blocks_another_mass_cancel(self):
        s=fixture();op,check=await operation(s)
        s.operations['older']=dict(kind='script_mass_cancel',status='unknown')
        with self.assertRaisesRegex(ValueError,'Reconcile'):
            await execute(s,op,check['ticket'])
        s.command.assert_not_awaited()

    async def test_matching_active_makers_are_paused_and_only_target_is_stopped(self):
        s=fixture()
        for key,symbols in [('job',['btc_usdt','eth_usdt']),('other',['eth_usdt']),('unrelated',['sol_usdt'])]:
            s.jobs[key]=dict(id=key,status='running',settings=dict(script='depth_maker',depth_model='every_tick_bands_v2',symbols=symbols))
            s.job_tasks[key]=asyncio.get_running_loop().create_future()
            ensure_controls(s,key)
        async def paused(service,key):
            service.pause_events[key].set();service.jobs[key]['status']='paused'
        op,check=await operation(s)
        try:
            with patch('gui_strategies.pause_job',side_effect=paused) as pause, patch('gui_mass_cancel.finish_target',new=AsyncMock()) as finish:
                await execute(s,op,check['ticket'])
            self.assertEqual([c.args[1] for c in pause.await_args_list],['job','other'])
            finish.assert_awaited_once_with(s,'job')
            self.assertEqual(s.jobs['other']['status'],'paused')
            self.assertEqual(s.jobs['unrelated']['status'],'running')
            self.assertFalse(any(j.get('mass_cancel_in_progress') for j in s.jobs.values()))
        finally:
            for task in s.job_tasks.values():task.cancel()

    async def test_running_mass_scope_freezes_new_orders_only_in_selected_markets(self):
        s=fixture()
        s.operations['mass']=dict(kind='script_mass_cancel',status='running',mass_cancel={'markets':['btc_usdt']})
        with self.assertRaisesRegex(ValueError,'frozen'):
            s.check_order_barrier('btc_usdt')
        s.check_order_barrier('sol_usdt')

    async def test_queued_order_rechecks_unknown_mass_barrier_inside_fix_lock(self):
        s=fixture();s.capture=NS(rows=[]);s.fix.execute=AsyncMock()
        # Use the real bound method instead of the fixture's q stub.
        await s.fix_lock.acquire()
        op=dict(kind='order',payload={'symbol':'btc_usdt'})
        task=asyncio.create_task(Service.command(s,['order'],op))
        await asyncio.sleep(0)
        s.operations['mass']=dict(kind='script_mass_cancel',status='unknown')
        s.fix_lock.release()
        with self.assertRaisesRegex(ValueError,'unknown'):await task
        self.assertEqual(op['phase'],'not_sent')
        s.fix.execute.assert_not_awaited()

    async def test_close_waits_for_inflight_mass_before_stopping_maker(self):
        s=fixture();s.closing=False;s.stop_events={'job':asyncio.Event()}
        s.fix.close=AsyncMock();s.funds=NS(client=NS(close=AsyncMock()))
        release=asyncio.Event()
        mass=asyncio.create_task(release.wait())
        maker=asyncio.create_task(s.stop_events['job'].wait())
        s.tasks={'mass':mass};s.job_tasks={'job':maker}
        s.operations={'mass':dict(kind='script_mass_cancel',status='running')}
        closing=asyncio.create_task(s.close())
        await asyncio.sleep(0)
        self.assertFalse(s.stop_events['job'].is_set())
        release.set()
        await asyncio.wait_for(closing,1)
        self.assertTrue(s.stop_events['job'].is_set())

    async def test_r_reject_is_definitive_and_keeps_mass_response_fields(self):
        s=fixture();op=dict(kind='script_mass_cancel');s.current_operation=op
        c=GuiClient.__new__(GuiClient);c.service=s
        c.sessions={'OE':NS(sent_at_ns={'q-1':1})}
        request=NS(msg_type='q',get=lambda tag:'q-1')
        response=Message([(35,'r'),(11,'q-1'),(531,'0'),(532,'1'),(58,'Rejected')])
        response.received_at_ns=2
        with patch('cli.Client.exchange',new=AsyncMock(return_value=[response])):
            await c.exchange('OE',request,lambda msg:True)
        self.assertEqual(op['phase'],'rejected')
        self.assertEqual(op['fix_response']['mass_cancel_response'],'0')
        self.assertEqual(op['fix_response']['reject_reason'],'1')


if __name__=='__main__':unittest.main()
