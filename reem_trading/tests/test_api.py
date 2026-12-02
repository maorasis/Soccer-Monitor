import base64
import hashlib
import hmac
import unittest
from decimal import Decimal as D
from types import SimpleNamespace as NS
from unittest.mock import patch

import httpx
from copy_bot import SourceReader, PolymarketBroker, account_snapshot, collateral_balance, token_balance, source_sale_before, resolve_fill_order, Fill, Halt

WALLET = '0x' + '1' * 40

class APIContractTests(unittest.TestCase):
    def test_authenticated_reads_sign_the_path_without_query_and_follow_every_page(self):
        requests = []
        def respond(request):
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(200, json={'data': [{'id': 'first'}], 'next_cursor': 'page2'})
            return httpx.Response(200, json={'data': [{'id': 'second'}], 'next_cursor': 'LTE='})
        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            reader = SourceReader(http, wallet=WALLET, signer=WALLET, key='test-key', secret='c2VjcmV0', passphrase='pass')
            with patch('copy_bot.time.time', return_value=1000):
                rows = reader.pages('/data/trades', {'after': '123'})
        self.assertEqual([r['id'] for r in rows], ['first', 'second'])
        self.assertEqual(requests[1].url.params['next_cursor'], 'page2')
        expected = base64.urlsafe_b64encode(hmac.new(b'secret', b'1000GET/data/trades', hashlib.sha256).digest()).decode()
        self.assertEqual(requests[0].headers['POLY_SIGNATURE'], expected)
        self.assertEqual(requests[0].headers['POLY_ADDRESS'], WALLET)
        self.assertEqual([r.method for r in requests], ['GET', 'GET'])
    def test_partial_source_scan_never_becomes_an_empty_order_snapshot(self):
        def respond(request):
            if 'next_cursor' not in request.url.params:
                return httpx.Response(200, json={'data': [{'id': 'first'}], 'next_cursor': 'page2'})
            return httpx.Response(503)
        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            reader = SourceReader(http, wallet=WALLET, signer=WALLET, key='k', secret='c2VjcmV0', passphrase='p')
            with self.assertRaises(httpx.HTTPStatusError):
                reader.pages('/data/orders')
    def test_pagination_loop_fails_instead_of_cancelling_orders(self):
        with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={'data': [], 'next_cursor': 'same'}))) as http:
            reader = SourceReader(http, wallet=WALLET, signer=WALLET, key='k', secret='c2VjcmV0', passphrase='p')
            from copy_bot import Retry
            with self.assertRaises(Retry):
                reader.pages('/data/orders')
    def test_account_equity_includes_cash_and_the_full_positions_value(self):
        public = NS(list_positions=lambda **kw: [NS(items=[NS(asset_id='123', current_size=D('20'))])],
                    get_portfolio_value=lambda **kw: NS(value=D('900')))
        snap = account_snapshot(public, WALLET, D('100'))
        self.assertEqual((snap.equity, snap.cash, snap.positions['123']), (D('1000'), D('100'), D('20')))
    def test_collateral_units_and_contract_read(self):
        requests=[]
        def respond(request):
            requests.append(request)
            return httpx.Response(200, json={'result': hex(123_450_000)})
        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            amount=collateral_balance(http, WALLET, 'https://rpc.example')
        self.assertEqual(amount, D('123.45'))
        self.assertIn(('70a08231' + WALLET[2:].zfill(64)).encode(), requests[0].content)
    def test_source_position_balance_reads_onchain_shares_instead_of_lagging_activity(self):
        requests=[]
        def respond(request):
            requests.append(request)
            return httpx.Response(200,json={'result':hex(20_000_000)})
        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            self.assertEqual(token_balance(http,WALLET,str(2**80),'https://rpc.example'),D('20'))
        self.assertIn(b'00fdd58e',requests[0].content)
        self.assertIn(b'4D97DCd97eC945f40cF65F87097ACe5EA0476045',requests[0].content)

    def test_sell_denominator_uses_historical_balance_and_prior_same_block_transfers(self):
        from eth_utils import keccak
        import json
        topic='0x'+keccak(text='TransferSingle(address,address,address,uint256,uint256)').hex()
        asset=str(2**80)
        wallet_topic='0x'+WALLET[2:].zfill(64)
        other='0x'+('2'*40).zfill(64)
        def log(index, sender, recipient, amount, tx):
            return {'topics':[topic,other,sender,recipient],
                    'data':'0x'+f'{int(asset):064x}'+f'{amount*1_000_000:064x}',
                    'transactionHash':tx,'logIndex':hex(index)}
        logs=[log(0,other,wallet_topic,20,'0xearlier'),
              log(1,wallet_topic,other,40,'0xsale'),
              log(2,wallet_topic,other,60,'0xlater-transfer')]
        def respond(request):
            data=json.loads(request.content)
            if data['method']=='eth_getTransactionReceipt':
                result={'blockNumber':'0x10','status':'0x1'}
            elif data['method']=='eth_getLogs':
                result=logs
            else:
                self.assertEqual(data['params'][1],'0xf')
                result=hex(80_000_000)
            return httpx.Response(200,json={'result':result})
        sale=NS(asset=asset,shares=D('40'),tx_hash='0xsale')
        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            self.assertEqual(source_sale_before(http,WALLET,sale,'https://rpc.example'),D('100'))

    def test_tied_mixed_trades_get_receipt_order(self):
        import json
        buy=Fill('z','456','BUY',D('100'),D('.5'),'buy',10,'0xbuy')
        sale=Fill('a','123','SELL',D('100'),D('.5'),'sale',10,'0xsell')
        def respond(request):
            tx=json.loads(request.content)['params'][0]
            return httpx.Response(200,json={'result':{'status':'0x1','blockNumber':'0x10','transactionIndex':'0x0' if tx=='0xbuy' else '0x1'}})
        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            rows=resolve_fill_order(http,[sale,buy],'https://rpc.example')
        self.assertEqual(rows[0].chain_sequence,(16,1))
        self.assertEqual(rows[1].chain_sequence,(16,0))

    def test_buy_above_cap_is_blocked_before_signing(self):
        from unittest.mock import Mock
        create = Mock(return_value={})
        client = NS(get_order_book=lambda **kw: NS(tick_size=D('.01'), asks=[NS(price=D('.89'), size=D('100'))]),
                    create_market_order=create)
        broker = PolymarketBroker(client, None, None, WALLET, None)
        with self.assertRaisesRegex(Halt, '10%'):
            broker.prepare(dict(kind='market', asset_id='123', side='BUY', amount='10', max_price='0.88'))
        create.assert_not_called()

    def test_buy_below_cap_keeps_signed_bound_and_rounds_down_to_tick(self):
        from unittest.mock import Mock
        for ask, maximum, tick, expected in [('.85','.88','.01','.88'), ('.88','.8833','.01','.88'),
                                              ('.99','1.045','.01','.99'), ('.8775','.88','.0025','.8800')]:
            with self.subTest(ask=ask, maximum=maximum):
                create = Mock(return_value='signed')
                client = NS(get_order_book=lambda **kw: NS(tick_size=D(tick), asks=[NS(price=D(ask), size=D('100'))]),
                            create_market_order=create)
                broker = PolymarketBroker(client, None, None, WALLET, None)
                result = broker.prepare(dict(kind='market', asset_id='123', side='BUY', amount='10', max_price=maximum))
                self.assertEqual(result, 'signed')
                self.assertEqual(D(create.call_args.kwargs['max_price']), D(expected))
                self.assertEqual(create.call_args.kwargs['order_type'], 'FOK')

    def test_source_wallet_must_belong_to_configured_owner_signer(self):
        from copy_bot import validate_source_wallet
        from eth_account import Account
        from polymarket.environments import PRODUCTION
        from polymarket._internal.wallet import derive_proxy_wallet_address
        signer = Account.create()
        wallet = derive_proxy_wallet_address(signer.address, PRODUCTION._config.wallet_derivation)
        validate_source_wallet(signer.address, wallet)
        with self.assertRaisesRegex(Halt, 'SOURCE_WALLET_ADDRESS'):
            validate_source_wallet(signer.address, '0x' + '1'*40)

    def test_exchange_error_on_cancel_must_not_be_treated_as_success(self):
        client=NS(cancel_order=lambda **kw: NS(canceled=()), get_order=lambda **kw: NS(status='LIVE'))
        broker=PolymarketBroker(client,None,None,WALLET,None)
        self.assertFalse(broker.cancel('our-order'))
    def test_cancel_of_a_gone_filled_or_resolved_order_counts_as_done(self):
        from polymarket.errors import RequestRejectedError
        def refused(**kw):
            raise RequestRejectedError('Order not found', status=400)
        def missing(**kw):
            raise RequestRejectedError('not found', status=404)
        for get in (missing, lambda **kw: NS(status='CANCELED_MARKET_RESOLVED'), lambda **kw: NS(status='MATCHED')):
            broker=PolymarketBroker(NS(cancel_order=refused, get_order=get),None,None,WALLET,None)
            self.assertTrue(broker.cancel('our-order'))
    def test_server_errors_are_transient_not_trading_errors(self):
        from polymarket.errors import RequestRejectedError, UnexpectedResponseError
        from copy_bot import transient
        self.assertTrue(transient(RequestRejectedError('busy', status=503)))
        self.assertTrue(transient(UnexpectedResponseError('bad shape')))
        self.assertFalse(transient(RequestRejectedError('bad', status=400)))
    def test_closed_market_or_empty_book_cannot_be_prepared(self):
        from polymarket.errors import RequestRejectedError
        from copy_bot import SkipBuy
        def closed(**kw):
            raise RequestRejectedError('No orderbook exists for the requested token id', status=404)
        intent={'kind':'market','side':'BUY','asset_id':'1','amount':'5','max_price':'0.5'}
        with self.assertRaisesRegex(SkipBuy,'closed'):
            PolymarketBroker(NS(get_order_book=closed),None,None,WALLET,None).prepare(intent)
        book=NS(tick_size=D('0.01'),asks=[])
        with self.assertRaisesRegex(SkipBuy,'Nobody is selling'):
            PolymarketBroker(NS(get_order_book=lambda **kw: book),None,None,WALLET,None).prepare(intent)
        sell={'kind':'market','side':'SELL','asset_id':'1','shares':'5'}
        with self.assertRaisesRegex(SkipBuy,'closed'):
            PolymarketBroker(NS(create_market_order=closed),None,None,WALLET,None).prepare(sell)
    def test_unreadable_order_book_skips_mirroring_this_cycle(self):
        from polymarket.errors import RequestRejectedError
        def busy(**kw):
            raise RequestRejectedError('busy', status=503)
        self.assertIsNone(PolymarketBroker(NS(get_order_book=busy),None,None,WALLET,None).min_order_size('1'))
    def test_delayed_follower_order_blocks_more_copying(self):
        client=NS(get_order=lambda **kw: NS(status='DELAYED',size_matched=D('0'),original_size=D('10'),order_type='FOK'))
        broker=PolymarketBroker(client,None,None,WALLET,None)
        self.assertTrue(broker.unsettled({'our-order'}))
    def test_accepted_partial_market_fill_is_reported(self):
        client=NS(get_order=lambda **kw: NS(status='MATCHED',size_matched=D('4'),original_size=D('10'),order_type='FOK'))
        broker=PolymarketBroker(client,None,None,WALLET,None)
        broker._trades=[taker('CONFIRMED','4')]
        problems=[]
        self.assertFalse(broker.unsettled({'our-order'},problems=problems))
        self.assertEqual(problems,[('partial','our-order')])
    def test_resting_limit_order_does_not_block_copying(self):
        client=NS(get_order=lambda **kw: NS(status='LIVE',size_matched=D('0'),original_size=D('10'),order_type='GTC'))
        broker=PolymarketBroker(client,None,None,WALLET,None)
        done=set()
        self.assertFalse(broker.unsettled({'our-order'},done=done))
        self.assertEqual(done,set())  # still open: checked again later
    def test_lost_send_is_found_by_amount_in_history(self):
        from datetime import datetime, timezone
        when=datetime.fromtimestamp(1_800_000_010,timezone.utc)
        trade=NS(trader_side='TAKER',asset_id='1',side='BUY',taker_order_id='lost',size=D('20'),price=D('.5'),matched_at=when,maker_orders=())
        broker=PolymarketBroker(None,None,None,WALLET,None)
        broker._trades=[trade]
        intent={'kind':'market','side':'BUY','asset_id':'1','amount':'10.00','max_price':'0.55'}
        self.assertEqual(broker.placed(intent,1_800_000_008,set()),[('lost',False)])
        self.assertEqual(broker.placed(intent,1_800_000_008,{'lost'}),[])
        self.assertEqual(broker.placed(dict(intent,amount='30.00'),1_800_000_008,set()),[])
        self.assertEqual(broker.placed(intent,1_800_000_100,set()),[])
    def test_temporary_failures_are_retried_and_pre_send_errors_are_not_placed(self):
        from polymarket.errors import RequestRejectedError, TimeoutError as SdkTimeout, UserInputError
        from copy_bot import transient, rejection, Retry
        self.assertTrue(transient(Retry('rpc')))
        self.assertTrue(transient(SdkTimeout('slow')))
        self.assertEqual(rejection(RequestRejectedError('slow down',status=429))[0],429)
        self.assertEqual(rejection(UserInputError('bad tick'))[0],400)
        self.assertIsNone(rejection(SdkTimeout('slow')))
    def test_empty_maker_legs_are_ignored(self):
        from datetime import datetime, timezone
        from copy_bot import source_fills
        maker=NS(order_id='o',asset_id='1',side='SELL',matched_amount=D('0'),price=D('.5'),maker_address=WALLET)
        trade=NS(id='t',status='CONFIRMED',trader_side='MAKER',maker_orders=[maker],matched_at=datetime.now(timezone.utc))
        self.assertEqual(source_fills([trade],WALLET),[])
    def test_zero_filled_completed_market_order_is_reported_and_reconciled(self):
        client=NS(get_order=lambda **kw: NS(status='CANCELED',size_matched=D('0'),original_size=D('10'),order_type='FOK'))
        broker=PolymarketBroker(client,None,None,WALLET,None)
        problems,done=[],set()
        self.assertFalse(broker.unsettled({'our-order'},done=done,problems=problems))
        self.assertEqual((problems,done),([('unfilled','our-order')],{'our-order'}))
    def test_failed_settlement_is_reported_and_not_waited_for(self):
        client=NS(get_order=lambda **kw: NS(status='MATCHED',size_matched=D('10'),original_size=D('10'),order_type='FOK'))
        broker=PolymarketBroker(client,None,None,WALLET,None)
        broker._trades=[taker('FAILED','10')]
        problems=[]
        self.assertFalse(broker.unsettled({'our-order'},problems=problems))
        self.assertEqual(problems,[('failed','our-order')])
    def test_purged_order_with_confirmed_fills_is_reconciled(self):
        from polymarket.errors import RequestRejectedError
        def missing(**kw):
            raise RequestRejectedError('Order our-order not found', status=404)
        broker = PolymarketBroker(NS(get_order=missing), None, None, WALLET, None)
        broker._trades = [taker('CONFIRMED', '5')]
        done = set()
        self.assertFalse(broker.unsettled({'our-order'}, done=done))
        self.assertEqual(done, {'our-order'})
        broker._trades = [taker('MATCHED', '5')]
        self.assertTrue(broker.unsettled({'our-order'}))  # still settling: wait, don't stop
        broker._trades = []
        self.assertFalse(broker.unsettled({'our-order'}))
    def test_non_404_order_lookup_failure_still_halts(self):
        from polymarket.errors import RequestRejectedError
        def denied(**kw):
            raise RequestRejectedError('forbidden', status=403)
        broker = PolymarketBroker(NS(get_order=denied), None, None, WALLET, None)
        broker._trades = [taker('CONFIRMED', '5')]
        with self.assertRaises(Halt):
            broker.unsettled({'our-order'})
    def test_other_order_lookup_failures_are_retried(self):
        from polymarket.errors import RequestRejectedError
        from copy_bot import Retry
        def odd(**kw):
            raise RequestRejectedError('bad request', status=400)
        broker = PolymarketBroker(NS(get_order=odd), None, None, WALLET, None)
        with self.assertRaises(Retry):
            broker.unsettled({'our-order'})
    def test_error_pages_and_unexpected_rows_are_temporary(self):
        import json
        from pydantic import BaseModel, ValidationError
        from copy_bot import transient
        class Row(BaseModel):
            size: int
        try:
            Row.model_validate({'size': 'many'})
        except ValidationError as exc:
            self.assertTrue(transient(exc))
        self.assertTrue(transient(json.JSONDecodeError('not json', '<html>', 0)))
        self.assertFalse(transient(KeyError('bug')))
    def test_source_leg_with_an_invalid_price_is_skipped(self):
        from datetime import datetime, timezone
        from copy_bot import source_fills
        leg=lambda price: NS(order_id='o'+price,asset_id='1',side='BUY',matched_amount=D('5'),price=D(price),maker_address=WALLET)
        trade=NS(id='t',status='CONFIRMED',trader_side='MAKER',maker_orders=[leg('0'),leg('.4')],matched_at=datetime.now(timezone.utc))
        self.assertEqual([f.price for f in source_fills([trade],WALLET)],[D('.4')])

def taker(status, size):
    return NS(trader_side='TAKER', taker_order_id='our-order', maker_orders=[], status=status, size=D(size))

if __name__=='__main__':
    unittest.main()
