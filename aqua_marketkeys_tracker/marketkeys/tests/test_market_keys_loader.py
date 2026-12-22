from unittest.mock import Mock, patch

from django.db import connection
from django.test import TestCase

import psycopg2
from celery.exceptions import SoftTimeLimitExceeded
from stellar_sdk import Asset as StellarAsset
from stellar_sdk import StrKey
from stellar_sdk import xdr as stellar_xdr

from aqua_marketkeys_tracker.marketkeys.loaders.market_keys import MarketKeyLoader
from aqua_marketkeys_tracker.marketkeys.models import Asset, MarketKey
from aqua_marketkeys_tracker.marketkeys.parser import MarketKeyParser
from aqua_marketkeys_tracker.marketkeys.tasks import UPDATE_MARKET_KEYS_LOCK_ID, task_update_market_keys
from aqua_marketkeys_tracker.marketkeys.tests.test_parser import (
    CLASSIC_ISSUER,
    MARKER_KEY,
    MARKET_KEY_1,
    MARKET_KEY_2,
    SOROBAN_CONTRACT_2,
    SOROBAN_CONTRACT_3,
    account_info,
    classic_asset,
    classic_market,
    soroban_market,
)


def name_simulation(name: bytes) -> Mock:
    """A successful ``name()`` simulation whose result is a string of raw bytes."""
    sc_val = stellar_xdr.SCVal(
        stellar_xdr.SCValType.SCV_STRING,
        str=stellar_xdr.SCString(name),
    )
    return Mock(error=None, results=[Mock(xdr=sc_val.to_xdr())])


class TokenNameDecodingTestCase(TestCase):
    def test_token_name_that_is_not_utf8_does_not_stop_discovery(self):
        """A token name is raw bytes on chain; invalid UTF-8 must not abort the run."""
        rpc_server = Mock()
        rpc_server.simulate_transaction.side_effect = [
            name_simulation(b'Token \xff\xfe name'),
            name_simulation(b'Another token'),
        ]
        accounts = [
            soroban_market(MARKET_KEY_1, SOROBAN_CONTRACT_2),
            soroban_market(MARKET_KEY_2, SOROBAN_CONTRACT_3),
        ]
        loader = MarketKeyLoader(MARKER_KEY, MarketKeyParser(MARKER_KEY, NotImplemented))

        with patch(
            'aqua_marketkeys_tracker.utils.stellar.soroban.get_rpc_server',
            return_value=rpc_server,
        ), patch(
            'aqua_marketkeys_tracker.marketkeys.loaders.market_keys.load_all_records',
            return_value=iter(accounts),
        ):
            loader.load_market_keys()

        self.assertEqual(rpc_server.simulate_transaction.call_count, 2)
        self.assertEqual(
            set(MarketKey.objects.values_list('account_id', flat=True)),
            {MARKET_KEY_1, MARKET_KEY_2},
        )
        # Neither name describes a classic asset, so both tokens are pure soroban assets.
        self.assertEqual(
            set(Asset.objects.filter(is_sac=False).values_list('contract_id', flat=True)),
            {SOROBAN_CONTRACT_2, SOROBAN_CONTRACT_3},
        )


MARKET_KEY_3 = StrKey.encode_ed25519_public_key(bytes.fromhex('11' * 32))
LOADER = 'aqua_marketkeys_tracker.marketkeys.loaders.market_keys'


class OneAccountDoesNotStopDiscoveryTestCase(TestCase):
    def run_discovery(self, accounts):
        with patch(f'{LOADER}.load_all_records', return_value=iter(accounts)), patch(
            'aqua_marketkeys_tracker.marketkeys.tasks.task_sync_asset_registry.delay',
        ) as registry_sync:
            task_update_market_keys()
        return registry_sync

    def good_accounts(self):
        return (
            classic_market(MARKET_KEY_1, classic_asset()),
            classic_market(MARKET_KEY_3, StellarAsset('BTC', CLASSIC_ISSUER)),
        )

    def assert_good_keys_saved_and_active(self):
        self.assertEqual(
            dict(MarketKey.objects.values_list('account_id', 'is_active')),
            {MARKET_KEY_1: True, MARKET_KEY_3: True},
        )

    def test_unexpected_parsing_error_skips_only_that_account(self):
        first, last = self.good_accounts()
        malformed = classic_market(MARKET_KEY_2, classic_asset())
        del malformed['balances'][1]['asset_issuer']

        with self.assertLogs(LOADER, level='ERROR') as logs:
            registry_sync = self.run_discovery([first, malformed, last])

        self.assert_good_keys_saved_and_active()
        registry_sync.assert_called_once_with()
        self.assertEqual(len(logs.records), 1)
        self.assertIn(MARKET_KEY_2, logs.records[0].getMessage())
        self.assertIsNotNone(logs.records[0].exc_info)

    def test_account_without_last_modified_time_is_skipped(self):
        first, last = self.good_accounts()
        never_modified = classic_market(MARKET_KEY_2, StellarAsset('ETH', CLASSIC_ISSUER))
        never_modified['last_modified_time'] = None

        with self.assertLogs(LOADER, level='WARNING') as logs:
            registry_sync = self.run_discovery([first, never_modified, last])

        self.assert_good_keys_saved_and_active()
        registry_sync.assert_called_once_with()
        self.assertEqual(
            [record.levelname for record in logs.records if MARKET_KEY_2 in record.getMessage()],
            ['WARNING'],
        )
        self.assertFalse(Asset.objects.filter(code='ETH').exists())

    def test_soft_time_limit_still_stops_the_run(self):
        first, last = self.good_accounts()

        with patch.object(MarketKeyParser, 'parse_account_info', side_effect=SoftTimeLimitExceeded()):
            with self.assertRaises(SoftTimeLimitExceeded):
                self.run_discovery([first, last])

        self.assertFalse(MarketKey.objects.exists())


class RejectedAccountAssetsTestCase(TestCase):
    def test_valid_account_after_a_rejected_one_that_shares_an_asset(self):
        # Both trustline assets are resolved before the time is parsed, so this
        # account is rejected after it has created them.
        rejected = account_info(
            MARKET_KEY_1,
            balances=[
                {'asset_type': 'native'},
                {'asset_type': 'credit_alphanum4', 'asset_code': 'AQUA', 'asset_issuer': CLASSIC_ISSUER},
                {'asset_type': 'credit_alphanum4', 'asset_code': 'BTC', 'asset_issuer': CLASSIC_ISSUER},
            ],
        )
        rejected['last_modified_time'] = 'not a time'
        valid = classic_market(MARKET_KEY_2, classic_asset())
        parser = MarketKeyParser(MARKER_KEY, NotImplemented)

        with patch(f'{LOADER}.load_all_records', return_value=iter([rejected, valid])), self.assertLogs(
            LOADER, level='ERROR',
        ):
            MarketKeyLoader(MARKER_KEY, parser).load_market_keys()

        market_key = MarketKey.objects.get()
        self.assertEqual(market_key.account_id, MARKET_KEY_2)
        self.assertTrue(market_key.is_active)
        self.assertTrue(parser.created_new_assets)
        self.assertEqual(
            set(Asset.objects.values_list('pk', flat=True)),
            {market_key.asset1_id, market_key.asset2_id},
        )
        self.assertFalse(Asset.objects.filter(code='BTC').exists())
        self.assertTrue(Asset.objects.filter(pk=market_key.asset1_id).exists())
        self.assertTrue(Asset.objects.filter(pk=market_key.asset2_id).exists())


class UpdateMarketKeysLockTestCase(TestCase):
    """Only one market key update runs at a time."""

    def setUp(self):
        db = connection.settings_dict
        self.other_session = psycopg2.connect(
            dbname=db['NAME'], user=db['USER'], password=db['PASSWORD'], host=db['HOST'], port=db['PORT'],
        )
        self.other_session.autocommit = True
        self.addCleanup(self.other_session.close)

    def other_session_lock(self, function: str) -> bool:
        with self.other_session.cursor() as cursor:
            cursor.execute(f'SELECT {function}(%s)', [UPDATE_MARKET_KEYS_LOCK_ID])
            return cursor.fetchone()[0]

    def run_task(self, loader_class):
        with patch('aqua_marketkeys_tracker.marketkeys.tasks.MarketKeyLoader', loader_class), patch(
            'aqua_marketkeys_tracker.marketkeys.tasks.task_sync_asset_registry.delay',
        ):
            task_update_market_keys()

    def test_run_is_skipped_while_another_run_holds_the_lock(self):
        self.assertTrue(self.other_session_lock('pg_try_advisory_lock'))
        loader_class = Mock()

        with self.assertLogs('aqua_marketkeys_tracker.marketkeys.tasks', level='INFO'):
            self.run_task(loader_class)

        loader_class.assert_not_called()

    def test_run_loads_after_the_other_run_releases_the_lock(self):
        self.assertTrue(self.other_session_lock('pg_try_advisory_lock'))
        self.assertTrue(self.other_session_lock('pg_advisory_unlock'))
        loader_class = Mock()

        self.run_task(loader_class)

        loader_class.return_value.load_market_keys.assert_called_once_with()
        # The finished run released the lock.
        self.assertTrue(self.other_session_lock('pg_try_advisory_lock'))
        self.assertTrue(self.other_session_lock('pg_advisory_unlock'))

    def test_lock_is_released_when_the_run_fails(self):
        loader_class = Mock()
        loader_class.return_value.load_market_keys.side_effect = RuntimeError('horizon unavailable')

        with self.assertRaises(RuntimeError):
            self.run_task(loader_class)

        loader_class.return_value.load_market_keys.assert_called_once_with()
        self.assertTrue(self.other_session_lock('pg_try_advisory_lock'))
        self.assertTrue(self.other_session_lock('pg_advisory_unlock'))
