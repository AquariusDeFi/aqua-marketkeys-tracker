from unittest.mock import Mock, patch

from django.test import TestCase

from stellar_sdk import xdr as stellar_xdr

from aqua_marketkeys_tracker.marketkeys.loaders.market_keys import MarketKeyLoader
from aqua_marketkeys_tracker.marketkeys.models import Asset, MarketKey
from aqua_marketkeys_tracker.marketkeys.parser import MarketKeyParser
from aqua_marketkeys_tracker.marketkeys.tests.test_parser import (
    MARKER_KEY,
    MARKET_KEY_1,
    MARKET_KEY_2,
    SOROBAN_CONTRACT_2,
    SOROBAN_CONTRACT_3,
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
