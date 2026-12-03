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

class ReadEfficiencyTests(unittest.TestCase):
    def broker(self, cash=D('100')):
        self.cash_calls, self.position_calls = [], []
        public = NS(get_portfolio_value=lambda user: NS(value=D('50')))
        broker = PolymarketBroker(None, None, public, WALLET, lambda: self.cash_calls.append(1) or cash,
                                  position_reader=lambda asset: self.position_calls.append(asset) or D('7'))
        broker._orders = [NS(side='BUY', original_size=D('10'), size_matched=D('4'), price=D('.5')),
                          NS(side='SELL', original_size=D('10'), size_matched=D('0'), price=D('.9'))]
        return broker
    def test_trading_snapshot_reads_the_chain_only_on_use_and_once(self):
        account = self.broker().snapshot()
        self.assertEqual((self.cash_calls, self.position_calls), ([], []))
        self.assertEqual((account.cash, account.cash), (D('97'), D('97')))  # $3 held by the open BUY
        self.assertEqual((account.positions.get('5'), account.positions.get('5')), (D('7'), D('7')))
        self.assertEqual((len(self.cash_calls), self.position_calls), (1, ['5']))
    def test_invalid_cash_is_a_temporary_problem(self):
        from copy_bot import Retry
        for bad in (D('-1'), D('NaN')):
            with self.assertRaises(Retry):
                self.broker(bad).snapshot().cash
            with self.assertRaises(Retry):
                self.broker(bad).summary()
    def test_status_summary_reads_cash_and_total_value_only(self):
        summary = self.broker().summary()
        self.assertEqual((summary.cash, summary.equity), (D('97'), D('150')))
        self.assertEqual(self.position_calls, [])


class FailureLogTests(unittest.TestCase):
    def test_status_error_names_host_and_status_without_url_secrets(self):
        from copy_bot import describe_failure
        request = httpx.Request('POST', 'https://polygon-mainnet.example.com/v2/secret-api-key-123')
        error = httpx.HTTPStatusError("Client error '429 Too Many Requests' for url "
                                      "'https://polygon-mainnet.example.com/v2/secret-api-key-123'",
                                      request=request, response=httpx.Response(429, request=request))
        text = describe_failure(error)
        self.assertEqual(text, 'HTTPStatusError (polygon-mainnet.example.com, HTTP 429)')
    def test_network_error_names_host_and_reason(self):
        from copy_bot import describe_failure
        error = httpx.ReadTimeout('timed out', request=httpx.Request('GET', 'https://clob.polymarket.com/data/trades'))
        self.assertEqual(describe_failure(error), 'ReadTimeout (clob.polymarket.com): timed out')
    def test_node_error_text_is_kept_for_the_log(self):
        from copy_bot import describe_failure, rpc_call, Retry
        def respond(request):
            return httpx.Response(200, json={'jsonrpc': '2.0', 'id': 1, 'error': {'code': -32005, 'message': 'rate limit exceeded'}})
        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            with self.assertRaises(Retry) as caught:
                rpc_call(http, 'https://rpc.example/key', 'eth_call', [])
        self.assertEqual(describe_failure(caught.exception),
                         'Retry: Polygon eth_call failed; no trade will be sized from missing chain data '
                         '(-32005: rate limit exceeded)')
    def test_wrapped_error_names_the_host_of_its_cause(self):
        from copy_bot import describe_failure
        from polymarket.errors import TransportError
        try:
            try:
                raise httpx.ConnectError('connection refused', request=httpx.Request('GET', 'https://data-api.polymarket.com/value'))
            except httpx.ConnectError as exc:
                raise TransportError('request failed') from exc
        except TransportError as exc:
            self.assertEqual(describe_failure(exc), 'TransportError (data-api.polymarket.com): request failed [ConnectError]')
    def test_redact_hides_url_paths_credentials_and_secret_settings(self):
        import os
        from copy_bot import redact
        with patch.dict(os.environ, {'POLYGON_RPC_URL': 'https://user:pw@rpc.example/abc', 'SOURCE_API_SECRET': 'very-secret'}):
            text = redact('failed https://user:pw@rpc.example/abc/def?k=1 and very-secret')
        self.assertEqual(text, 'failed https://rpc.example/… and [REDACTED]')


if __name__=='__main__':
    unittest.main()
