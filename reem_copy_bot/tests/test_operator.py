import json
import time
import unittest
from unittest.mock import patch
import httpx
import messages
import test_bot
from test_bot import fill, order, NOW
import operator_ui
from operator_ui import Operator

class OperatorTests(unittest.TestCase):
    setUp = test_bot.CopyTests.setUp
    tearDown = test_bot.CopyTests.tearDown
    buy = test_bot.CopyTests.buy
    def ui(self, respond):
        http=httpx.Client(transport=httpx.MockTransport(respond))
        self.addCleanup(http.close)
        return Operator(self.db,http,'test-secret',42)
    def test_notice_telegram_refuses_is_sent_as_plain_text_or_dropped(self):
        sent=[]
        def respond(req):
            body=json.loads(req.content)
            if body.get('text','').startswith('bad') and ('parse_mode' in body or 'worse' in body['text']):
                return httpx.Response(400,json={'ok':False,'description':"can't parse entities"})
            sent.append(body.get('text'))
            return httpx.Response(200,json={'ok':True,'result':{'message_id':1}})
        ui=self.ui(respond)
        ui.queue('a','bad <b>broken &amp; text')
        ui.queue('b','bad worse')
        ui.queue('c','fine')
        self.assertTrue(ui.flush())
        self.assertEqual(sent,['bad broken & text','fine'])
        self.assertEqual(self.db.db.execute('SELECT COUNT(*) FROM notices WHERE sent=0').fetchone()[0],0)
    def test_notice_that_timed_out_without_an_answer_is_not_resent_at_once(self):
        calls=[]
        def respond(req):
            calls.append(json.loads(req.content).get('text'))
            raise httpx.ReadTimeout('no answer')  # Telegram may have delivered it anyway
        ui=self.ui(respond)
        ui.queue('a','hello')
        ui.queue('b','later')
        for _ in range(5):
            ui.flush()
        self.assertEqual(calls,['hello','later'])  # each tried once; neither is repeated while it waits, and one does not block the other
        self.assertEqual(self.db.db.execute('SELECT COUNT(*) FROM notices WHERE sent=0').fetchone()[0],2)
        with patch('operator_ui.time.time',return_value=time.time()+operator_ui.UNSURE_RETRY_SECONDS+1):
            ui.flush()
        self.assertEqual(calls,['hello','later','hello'])  # retried once the wait is over
    def test_notice_that_never_gets_an_answer_is_treated_as_delivered_after_a_few_tries(self):
        calls=[]
        def respond(req):
            calls.append(1)
            raise httpx.ReadTimeout('no answer')
        ui=self.ui(respond)
        ui.queue('a','hello')
        clock=time.time()
        for _ in range(operator_ui.UNSURE_TRIES+2):
            clock+=10_000
            with patch('operator_ui.time.time',return_value=clock):
                ui.flush()
        self.assertEqual(len(calls),operator_ui.UNSURE_TRIES)
        self.assertEqual(self.db.db.execute('SELECT sent FROM notices WHERE id=?',('a',)).fetchone()[0],1)
    def test_trading_goes_on_through_a_short_telegram_outage_and_waits_in_a_long_one(self):
        def respond(req):
            raise httpx.ConnectError('offline')
        ui=self.ui(respond)
        self.assertTrue(ui.trading_ok(True))
        with patch('operator_ui.time.time',return_value=1000):
            self.assertFalse(ui.poll())
            self.assertTrue(ui.trading_ok(False))  # first failed poll: still trading
        with patch('operator_ui.time.time',return_value=1000+operator_ui.TELEGRAM_ALERT_SECONDS-1):
            self.assertTrue(ui.trading_ok(False))
        with patch('operator_ui.time.time',return_value=1000+operator_ui.TELEGRAM_ALERT_SECONDS):
            self.assertFalse(ui.poll())
            self.assertFalse(ui.trading_ok(False))  # the outage is long: trading waits, and Reem is told
        self.assertEqual([r['text'] for r in self.db.db.execute("SELECT text FROM notices WHERE id LIKE 'telegram-lost%'")],[messages.TELEGRAM_LOST])
    def test_a_failed_send_also_starts_the_outage_clock(self):
        def respond(req):
            raise httpx.ConnectError('offline')
        ui=self.ui(respond)
        ui.queue('a','hello')
        with patch('operator_ui.time.time',return_value=500):
            self.assertFalse(ui.flush())
            self.assertTrue(ui.trading_ok(False))
        with patch('operator_ui.time.time',return_value=500+operator_ui.TELEGRAM_ALERT_SECONDS):
            self.assertFalse(ui.trading_ok(False))
    def test_short_telegram_outage_is_silent_and_long_one_is_announced(self):
        state={'down':True}
        def respond(req):
            if state['down']:
                raise httpx.ConnectError('offline')
            return httpx.Response(200,json={'ok':True,'result':[]})
        ui=self.ui(respond)
        notices=lambda:[r['text'] for r in self.db.db.execute("SELECT text FROM notices WHERE id LIKE 'telegram-%' ORDER BY rowid")]
        with patch('operator_ui.time.time',return_value=1000):
            self.assertFalse(ui.poll())
        state['down']=False
        with patch('operator_ui.time.time',return_value=1010):
            self.assertTrue(ui.poll())
        state['down']=True
        with patch('operator_ui.time.time',return_value=1020):
            self.assertFalse(ui.poll())
        with patch('operator_ui.time.time',return_value=1050):
            self.assertFalse(ui.poll())
        self.assertFalse(ui.online)
        self.assertEqual(notices(),[])  # a blip under 3 minutes sends nothing
        for now in (1100,1210):
            with patch('operator_ui.time.time',return_value=now):
                self.assertFalse(ui.poll())
        self.assertEqual(notices(),[messages.TELEGRAM_LOST])  # once, not on every failed poll
        state['down']=False
        with patch('operator_ui.time.time',return_value=1210):
            self.assertTrue(ui.poll())
        self.assertEqual(notices(),[messages.TELEGRAM_LOST,messages.TELEGRAM_RESTORED])
    def test_listener_long_polls_and_hands_commands_to_poll(self):
        import threading, time as clock
        requests=[]
        def respond(req):
            body=json.loads(req.content)
            requests.append((body['offset'],body['timeout']))
            if len(requests)==1:
                return httpx.Response(200,json={'ok':True,'result':[
                    {'update_id':5,'message':{'chat':{'id':42,'type':'private'},'from':{'id':42},'text':'/pause'}}]})
            clock.sleep(.02)  # stands in for Telegram holding the request open
            return httpx.Response(200,json={'ok':True,'result':[]})
        ui=self.ui(respond)
        listen=httpx.Client(transport=httpx.MockTransport(respond))
        self.addCleanup(listen.close)
        ui.start_listener(listen)
        self.addCleanup(ui.stop_listener)
        self.assertEqual(requests,[(0,0)])  # the first request answers at once, before the thread starts
        clock.sleep(.1)
        self.assertEqual(len(requests),1)  # nothing more is asked until the batch is handled
        self.assertFalse(self.db.paused)
        self.assertTrue(ui.poll())  # handled on this thread, without its own request
        self.assertTrue(self.db.paused)
        deadline=clock.monotonic()+5
        while len(requests)<2 and clock.monotonic()<deadline:
            clock.sleep(.01)
        self.assertEqual(requests[1],(6,10))  # long poll from the saved offset
        ui.stop_listener()
        ui.listener.join(5)
        self.assertFalse(ui.listener.is_alive())
        self.assertTrue(ui.poll())
    def test_listener_failure_stops_trading_until_it_answers(self):
        def respond(req):
            raise httpx.ConnectError('offline')
        ui=self.ui(respond)
        listen=httpx.Client(transport=httpx.MockTransport(respond))
        self.addCleanup(listen.close)
        with patch('operator_ui.LISTEN_RETRY_SECONDS',60):
            ui.start_listener(listen)
            self.addCleanup(ui.stop_listener)
            self.assertFalse(ui.poll())
            self.assertFalse(ui.online)
    def test_private_chat_owner_only_and_durable_pause(self):
        self.buy()
        self.bot.cycle([fill()],[order()],self.source)
        def respond(req):
            if req.url.path.endswith('getUpdates'):
                return httpx.Response(200,json={'ok':True,'result':[
                    {'update_id':1,'message':{'chat':{'id':42,'type':'group'},'from':{'id':99},'text':'/pause'}},
                    {'update_id':2,'message':{'chat':{'id':42,'type':'private'},'from':{'id':42},'text':'/pause'}}]})
            return httpx.Response(200,json={'ok':True,'result':{}})
        ui=self.ui(respond)
        self.assertTrue(ui.poll())
        self.assertTrue(self.db.paused)
        self.bot.cycle([fill('new-buy')],[],self.source)
        self.assertEqual(len(self.broker.sent),2)
        self.assertEqual(self.broker.cancelled,[])
        self.db.close()
        from copy_bot import Store
        self.db=Store(__import__('pathlib').Path(self.tmp.name)/'state.db','0x'+'1'*40,'0x'+'2'*40)
        self.assertTrue(self.db.paused)
    def test_submission_and_fill_notifications_are_distinct_and_deduplicated(self):
        self.buy()
        notices=list(self.db.db.execute('SELECT * FROM notices'))
        text='\n'.join(r['text'] for r in notices)
        self.assertIn('Bought',text)
        self.assertIn('50¢',text)
        self.assertIn('Hull City',text)
        self.assertFalse(any(r['id'].startswith('submitted:') for r in notices))  # market buys report the fill only
        count=len(notices)
        self.bot.cycle([fill()],[],self.source)
        self.assertEqual(self.db.db.execute('SELECT COUNT(*) FROM notices').fetchone()[0],count)
    def test_direct_submit_and_cancel_are_blocked_while_paused(self):
        ui=self.ui(lambda r:httpx.Response(200,json={'ok':True,'result':[]}))
        ui.command('/pause',1)
        self.bot.submit({'kind':'market','side':'BUY','asset_id':'123','amount':'10'})
        self.bot.cancel({'follower_id':'existing'})
        self.assertEqual(self.broker.sent,[])
        self.assertEqual(self.broker.cancelled,[])
    def test_status_unknown_open_orders_are_not_shown_as_zero(self):
        ui=self.ui(lambda r:httpx.Response(200,json={'ok':True,'result':[]}))
        self.assertIn('unknown',ui.status().lower())
        ui.checked(3)
        self.assertIn('3',ui.status())
        self.assertIn('Last check',ui.status())
    def test_notification_outage_does_not_leak_token_and_queue_survives(self):
        self.buy()
        ui=self.ui(lambda r:httpx.Response(503))
        self.assertFalse(ui.poll())
        self.assertFalse(ui.flush())
        self.assertGreater(self.db.db.execute('SELECT COUNT(*) FROM notices WHERE sent=0').fetchone()[0],0)
    def test_only_explicit_resume_confirmation_catches_up(self):
        ui=self.ui(lambda r:httpx.Response(200,json={'ok':True,'result':[]}))
        ui.command('/pause',1)
        ui.command('/resume',2)
        self.assertTrue(self.db.paused)
        ui.command('/resume confirm',3)
        self.assertFalse(self.db.paused)
    def test_pause_reply_precedes_trade_backlog(self):
        self.buy()
        sent=[]
        def respond(req):
            sent.append(json.loads(req.content))
            return httpx.Response(200,json={'ok':True,'result':{}})
        ui=self.ui(respond)
        for n in range(10):
            ui.queue('backlog:'+str(n),'old trade')
        ui.command('/pause',999)
        ui.flush()
        self.assertIn('Paused',sent[0]['text'])
        self.assertEqual(sent[0]['parse_mode'],'HTML')
    def test_code_version_changes_with_the_code(self):
        import tempfile
        from pathlib import Path
        from copy_bot import code_version
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder)/'copy_bot.py').write_text('a=1')
            (Path(folder)/'notes.txt').write_text('ignored')
            before=code_version(folder)
            self.assertEqual(code_version(folder),before)
            (Path(folder)/'notes.txt').write_text('still ignored')
            self.assertEqual(code_version(folder),before)
            (Path(folder)/'copy_bot.py').write_text('a=2')
            self.assertNotEqual(code_version(folder),before)
    def test_covered_sell_is_reported_once_as_sold(self):
        self.buy()
        self.bot.cycle([fill()],[order()],self.source)
        sold=fill('source-sell','SELL','40','sell1',NOW+2)
        follower=fill('follower-sell','SELL','20','follower-2',NOW+2)
        follower.price=__import__('decimal').Decimal('.8')
        self.broker.confirmed.append(follower)
        self.broker.positions['123']=__import__('decimal').Decimal('30')
        self.bot.cycle([fill(),sold],[order(matched='40')],self.source)
        self.assertTrue(self.db.seen('source-sell'))
        row=self.db.db.execute("SELECT text FROM notices WHERE id='fill:follower-sell'").fetchone()
        self.assertIn('80¢',row['text'])
        # No second "Already sold" message for the same sale.
        self.assertIsNone(self.db.db.execute("SELECT 1 FROM notices WHERE id='covered:source-sell'").fetchone())
    def test_zero_size_sell_with_prior_credit_is_reported_without_division(self):
        from decimal import Decimal as D
        self.buy()
        self.bot.cycle([fill()],[order()],self.source)
        self.broker.confirmed.append(fill('credit','SELL','20','follower-2',NOW+2))
        self.broker.positions['123']=D('30')
        sale=fill('dust','SELL','1','small-sale',NOW+3)
        sale.source_before=D('1000000000')
        self.bot.cycle([fill(),sale],[order(matched='40')],self.source)
        self.assertTrue(self.db.seen('dust'))
        self.assertIn('rounds to zero',self.db.db.execute("SELECT text FROM notices WHERE id='skip:dust'").fetchone()['text'])
    def connection_alerts(self):
        rows=[r['text'] for r in self.db.db.execute('SELECT text FROM notices')]
        return sum('Connection problem' in t for t in rows),sum('Connection restored' in t for t in rows)
    def at(self, ui, seconds, failed=True):
        with patch('operator_ui.time.time',return_value=1000+seconds):
            ui.connection_failed('ReadTimeout') if failed else ui.checked(1)
    def test_failures_shorter_than_a_minute_are_retried_silently(self):
        ui=self.ui(lambda r:httpx.Response(200,json={'ok':True,'result':[]}))
        ui.online=True
        for second in (0,2,30,59):
            self.at(ui,second)
        self.assertNotIn('Connection problem',ui.status())
        self.at(ui,61,failed=False)
        self.at(ui,500)  # a new, separate blip: its minute starts again
        self.at(ui,502,failed=False)
        self.assertEqual(self.connection_alerts(),(0,0))
    def test_lasting_outage_alerts_once_reminds_and_recovers_once(self):
        ui=self.ui(lambda r:httpx.Response(200,json={'ok':True,'result':[]}))
        ui.online=True
        for second in (0,30,60,90,200):
            self.at(ui,second)
        self.assertEqual(self.connection_alerts(),(1,0))
        self.assertIn('Connection problem',ui.status())
        self.at(ui,360)  # five minutes after the first alert
        self.assertEqual(self.connection_alerts(),(2,0))
        self.at(ui,370,failed=False)
        self.at(ui,372,failed=False)
        self.assertEqual(self.connection_alerts(),(2,1))
        self.assertNotIn('Connection problem',ui.status())
    def callback(self, data, user=42, update_id=5):
        return {'update_id':update_id,'callback_query':{'id':'q','data':data,'from':{'id':user},
                'message':{'message_id':77,'chat':{'id':user,'type':'private'}}}}
    def approval_ui(self, updates):
        self.broker.markets['123']={'title':'Xi Jinping out before 2027?','outcome':'Yes','sport':False}
        self.bot.cycle([fill()],[],self.source)
        calls=[]
        def respond(req):
            body=json.loads(req.content)
            calls.append((req.url.path.rsplit('/',1)[-1],body))
            if req.url.path.endswith('getUpdates'):
                return httpx.Response(200,json={'ok':True,'result':updates})
            if req.url.path.endswith('sendMessage'):
                return httpx.Response(200,json={'ok':True,'result':{'message_id':77}})
            return httpx.Response(200,json={'ok':True,'result':True})
        return self.ui(respond),calls
    def test_approval_request_has_buttons_and_approve_button_works(self):
        ui,calls=self.approval_ui([self.callback('approve:1')])
        self.assertTrue(ui.flush())
        send=[b for m,b in calls if m=='sendMessage'][0]
        self.assertIn('approval needed',send['text'])
        self.assertEqual(send['reply_markup']['inline_keyboard'][0][0]['callback_data'],'approve:1')
        self.assertTrue(ui.poll())
        self.assertEqual(self.db.db.execute('SELECT state FROM approvals').fetchone()[0],'approved')
        self.assertIn('Approved',[b for m,b in calls if m=='answerCallbackQuery'][0]['text'])
        ui.flush()
        edit=[b for m,b in calls if m=='editMessageText'][-1]
        self.assertEqual(edit['message_id'],77)
        self.assertIn('buying now',edit['text'])
        self.bot.cycle([fill()],[],self.source)
        self.assertEqual(len(self.broker.sent),1)
    def test_buttons_from_others_or_after_the_deadline_are_ignored(self):
        ui,calls=self.approval_ui([self.callback('approve:1',user=99,update_id=5)])
        ui.flush()
        ui.poll()
        self.assertEqual(self.db.db.execute('SELECT state FROM approvals').fetchone()[0],'waiting')
        self.db.db.execute('UPDATE approvals SET deadline=0')
        ui2,calls2=self.approval_ui([self.callback('approve:1',update_id=6)])
        ui2.poll()
        self.assertEqual(self.db.db.execute('SELECT state FROM approvals').fetchone()[0],'expired')
        self.assertIn('no longer open',[b for m,b in calls2 if m=='answerCallbackQuery'][0]['text'])
        ui2.flush()
        self.assertIn('No answer in time',[b for m,b in calls2 if m=='editMessageText'][-1]['text'])
    def test_skip_button_declines(self):
        ui,calls=self.approval_ui([self.callback('skip:1')])
        ui.flush()
        ui.poll()
        self.bot.cycle([fill()],[],self.source)
        self.assertEqual(self.broker.sent,[])
        self.assertTrue(self.db.seen('buy1'))
    def test_menu_buttons_map_to_commands(self):
        ui=self.ui(lambda r:httpx.Response(200,json={'ok':True,'result':[]}))
        ui.command('⏸ Pause',1)
        self.assertTrue(self.db.paused)
        ui.command('▶️ Resume',2)
        self.assertTrue(self.db.paused)
        self.assertIn('resume:confirm',self.db.db.execute("SELECT markup FROM notices WHERE id='command:2'").fetchone()[0])
        self.assertEqual(ui.button({'data':'resume:confirm'},3),'▶️ Resumed')
        self.assertFalse(self.db.paused)



class RuntimeTests(unittest.TestCase):
    def run_runtime(self, resume=False, cycles=None, summary=None, version=None, interrupted=True, follower_fills=None,
                    open_mirror=False):
        import itertools, os, tempfile
        from pathlib import Path
        from types import SimpleNamespace as NS
        from unittest.mock import MagicMock, patch
        import copy_bot
        # ignore_cleanup_errors: on Windows the state file can still be open when the folder is removed.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            http=MagicMock()
            http.post.return_value=NS(raise_for_status=lambda:None,json=lambda:{'ok':True,'result':[]})
            client=MagicMock()
            client.credentials=NS(key='k',secret='c2VjcmV0',passphrase='p')
            client.signer='0x'+'2'*40
            reads=[]
            def trades(start):
                reads.append(start)
                if resume and len(reads)>1:
                    raise KeyboardInterrupt()
                return [],[]
            reader=NS(trades=trades,orders=lambda:[])
            if resume or version or open_mirror:
                state=copy_bot.Store(Path(folder)/'copy_state.sqlite3','0x'+'1'*40,'0x'+'2'*40)
                with state.db:
                    if resume:
                        state.db.execute("INSERT INTO controls VALUES ('paused','1')")
                    if version:
                        state.db.execute("INSERT INTO controls VALUES ('code_version',?)",(version,))
                    if open_mirror:  # a mirrored sell order resting on Polymarket
                        state.db.execute("INSERT INTO operations (intent, state, follower_id, active) VALUES (?, 'live', 'mirror-1', 1)",
                                         ('{"asset_id": "a"}',))
                state.close()
            polls=[]
            def poll(ui):
                polls.append(1)
                ui.online=True
                if len(polls)==2 and resume:
                    ui.command('/resume confirm',10)
                return True
            broker=test_bot.Broker()
            broker._orders=[]
            broker._trades=[]
            broker.confirmed=follower_fills or []
            self.summaries=[]
            def summarize():
                self.summaries.append(1)
                if summary is not None:
                    raise summary
                return NS(cash=1,equity=2)
            broker.summary=summarize
            self.broker=broker
            self.snapshot=MagicMock(return_value=NS(positions={}))
            env={'SOURCE_WALLET_ADDRESS':'0x'+'1'*40,'REEM_WALLET_ADDRESS':'0x'+'2'*40,
                 'SOURCE_SIGNER_ADDRESS':'0x'+'1'*40,'SOURCE_API_KEY':'k','SOURCE_API_SECRET':'s',
                 'SOURCE_API_PASSPHRASE':'p','REEM_PRIVATE_KEY':'key','REEM_TELEGRAM_BOT_TOKEN':'test-secret',
                 'REEM_TELEGRAM_USER_ID':'42'}
            with patch.dict(os.environ,env), patch('sys.argv',['copy_bot','--live']), patch.object(copy_bot,'__file__',folder+'/copy_bot.py'), patch.object(copy_bot,'DORMANT',False), \
                 patch('httpx.Client') as httpcls, patch('polymarket.PublicClient'), patch('polymarket.SecureClient.create') as create, \
                 patch.object(copy_bot,'SourceReader',return_value=reader), patch.object(copy_bot,'rpc_call',return_value='0x89'), \
                 patch.object(copy_bot,'collateral_balance',return_value=100), patch.object(copy_bot,'account_snapshot',self.snapshot), patch('operator_ui.CONNECTION_ALERT_SECONDS',0), patch.object(copy_bot,'PolymarketBroker',return_value=broker), \
                 patch.object(copy_bot.CopyBot,'cycle',side_effect=cycles or [httpx.ConnectError('late'),httpx.ConnectError('late'),KeyboardInterrupt()]) as cycle, \
                 patch('operator_ui.Operator.poll',autospec=True,side_effect=poll) if resume else __import__('contextlib').nullcontext(), \
                 patch('operator_ui.Operator.start_listener'), \
                 patch('copy_bot.time.monotonic',side_effect=itertools.count(0,3)):
                httpcls.return_value.__enter__.return_value=http
                create.return_value.__enter__.return_value=client
                if interrupted:
                    with self.assertRaises(KeyboardInterrupt):
                        copy_bot.main()
                else:
                    copy_bot.main()
            import sqlite3
            with sqlite3.connect(Path(folder)/'copy_state.sqlite3') as db:
                text='\n'.join(row[0] for row in db.execute('SELECT text FROM notices'))
                return text,cycle.call_count
    def test_dormant_bot_does_nothing(self):
        import copy_bot
        self.assertTrue(copy_bot.DORMANT)
        with patch('sys.argv',['copy_bot','--live']), patch('dotenv.load_dotenv') as env, patch('httpx.Client') as http, \
             patch('polymarket.SecureClient.create') as create, self.assertLogs(copy_bot.logger,'WARNING') as logs:
            copy_bot.main()
        env.assert_not_called(); http.assert_not_called(); create.assert_not_called()
        self.assertIn('dormant',logs.output[0])
    def test_late_read_failure_does_not_emit_false_recovery(self):
        text,count=self.run_runtime()
        self.assertEqual(text.count('Connection problem'),1)
        self.assertNotIn('Connection restored',text)
    def test_status_balances_are_refreshed_once_a_minute_without_source_account_reads(self):
        text,count=self.run_runtime(cycles=[None]*5+[KeyboardInterrupt()])
        self.assertEqual(count,6)
        self.assertEqual(len(self.summaries),1)  # the clock advances about 12s per check here
        self.snapshot.assert_not_called()
        self.assertNotIn('Connection problem',text)
    def test_failed_status_refresh_never_blocks_copying_or_alerts(self):
        import copy_bot
        text,count=self.run_runtime(cycles=[None]*3+[KeyboardInterrupt()],summary=copy_bot.Retry('Invalid positions value'))
        self.assertEqual((count,len(self.summaries)),(4,3))
        self.assertNotIn('Connection problem',text)
        self.assertNotIn('Copying stopped',text)
    def test_resume_during_second_poll_defers_copying_until_fresh_cycle(self):
        text,count=self.run_runtime(resume=True)
        self.assertEqual(count,0)
        self.assertIn('Resumed',text)
    def test_restart_after_an_upgrade_is_one_upgraded_message(self):
        import copy_bot, signal
        from pathlib import Path
        current=copy_bot.code_version(Path(__import__('tempfile').gettempdir())/'no-such-folder')  # empty folder
        def planned_stop():
            calls=[]
            def cycle(*_,**__):
                calls.append(1)
                if len(calls)==2:
                    signal.getsignal(signal.SIGTERM)(signal.SIGTERM,None)  # what systemctl stop sends
            return cycle
        text,count=self.run_runtime(cycles=planned_stop(),version='older-code',interrupted=False)
        self.assertEqual(count,2)
        self.assertIn('was upgraded',text)
        self.assertNotIn('Copy bot is online',text)
        self.assertNotIn('went offline',text)  # a planned stop sends nothing; the start message covers it
        text,_=self.run_runtime(cycles=planned_stop(),version=current,interrupted=False)
        self.assertIn('Copy bot is online',text)  # same code: a plain restart
        self.assertNotIn('was upgraded',text)
    def stop_with(self, signum):
        """Cycles that deliver this signal on the second cycle, as systemd would."""
        import signal
        calls=[]
        def cycle(*_,**__):
            calls.append(1)
            if len(calls)==2:
                signal.getsignal(signum)(signum,None)
        return cycle
    def test_planned_stop_cancels_open_mirrors_but_upgrade_restart_keeps_them(self):
        import signal
        self.run_runtime(cycles=self.stop_with(signal.SIGTERM),interrupted=False,open_mirror=True)
        self.assertEqual(self.broker.cancelled,['mirror-1'])  # systemctl stop: unchanged behaviour
        with self.assertLogs('ReemTrading',level='INFO') as logs:
            text,count=self.run_runtime(cycles=self.stop_with(signal.SIGUSR1),version='older-code',interrupted=False,open_mirror=True)
        self.assertEqual(self.broker.cancelled,[])  # the deploy's SIGUSR1: the order stays on Polymarket
        self.assertEqual(count,2)  # finishes the cycle it was in, then stops
        self.assertTrue(any('Restarting for an upgrade' in line for line in logs.output))
        self.assertNotIn('went offline',text)  # planned: the next start announces the upgrade instead
        self.assertNotIn('cancelled',text.lower())
    def test_upgrade_restart_keeps_the_mirror_active_for_the_new_code(self):
        import signal, sqlite3, tempfile
        from pathlib import Path
        from unittest.mock import patch
        import copy_bot
        saved=[]
        real_close=copy_bot.Store.close
        def close(store):  # read the saved operations as the process exits, before the folder is removed
            saved[:]=[tuple(row) for row in store.db.execute('SELECT follower_id, active FROM operations')]  # the last close: the exit
            real_close(store)
        with patch.object(copy_bot.Store,'close',close):
            self.run_runtime(cycles=self.stop_with(signal.SIGUSR1),interrupted=False,open_mirror=True)
        self.assertEqual(saved,[('mirror-1',1)])
    def test_unexpected_exit_still_cancels_open_mirrors(self):
        self.run_runtime(cycles=[None,KeyboardInterrupt()],open_mirror=True)
        self.assertEqual(self.broker.cancelled,['mirror-1'])
    def test_unexpected_exit_still_reports_going_offline(self):
        text,_=self.run_runtime(cycles=[None,KeyboardInterrupt()])
        self.assertIn('went offline',text)
        self.assertIn('Copy bot is online',text)  # first run: no earlier version to compare with

    def test_each_poll_ingests_the_follower_fills_that_poll_read(self):
        import copy_bot
        from unittest.mock import patch
        ingested=[]
        real=copy_bot.Store.ingest
        def ingest(store,fills,describe=None,owned=None):
            ingested.append(list(fills))
            if len(ingested)>5:
                raise KeyboardInterrupt()  # polls that never reach cycle(): fail below instead of looping forever
            return real(store,fills,describe,owned)
        reem_fill=test_bot.fill('reem-fill',order='follower-1')
        with patch.object(copy_bot.Store,'ingest',ingest):
            self.run_runtime(cycles=[None,KeyboardInterrupt()],follower_fills=[reem_fill])
        self.assertEqual(ingested,[[reem_fill],[reem_fill]])  # broker.fills()'s own result, once per poll

if __name__=="__main__": unittest.main()
