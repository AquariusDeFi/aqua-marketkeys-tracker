from datetime import datetime, timezone
from decimal import Decimal

from django.conf import settings
from django.test import TestCase

from stellar_sdk import Asset as StellarAsset

from aqua_marketkeys_tracker.marketkeys.models import Asset, MarketKey
from aqua_marketkeys_tracker.marketkeys.tests.test_parser import (
    CLASSIC_CODE,
    CLASSIC_ISSUER,
    MARKET_KEY_1,
    MARKET_KEY_2,
    classic_asset,
)


def create_asset(stellar_asset: StellarAsset) -> Asset:
    return Asset.objects.create(
        code=stellar_asset.code,
        issuer=stellar_asset.issuer or '',
        contract_id=stellar_asset.contract_id(settings.STELLAR_PASSPHRASE),
        is_sac=True,
    )


class ApiTestCase(TestCase):
    def setUp(self):
        # Answer server errors as responses instead of re-raising them in the test.
        self.client.raise_request_exception = False
        self.native = create_asset(StellarAsset.native())
        self.aqua = create_asset(classic_asset())

    def create_market_key(self, account_id: str, locked_at: datetime, asset1=None, asset2=None) -> MarketKey:
        return MarketKey.objects.create(
            account_id=account_id,
            asset1=asset1 or self.native,
            asset2=asset2 or self.aqua,
            locked_at=locked_at,
            is_active=True,
        )


class ListAccountIdFilterTestCase(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.create_market_key(MARKET_KEY_1, datetime(2026, 7, 1, tzinfo=timezone.utc))

    def assert_malformed(self, query: str):
        response = self.client.get(f'/api/market-keys/?{query}')

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {'detail': 'Malformed request.'})

    def test_nul_account_id_is_a_malformed_request(self):
        self.assert_malformed('account_id=%00')

    def test_account_id_containing_nul_is_a_malformed_request(self):
        self.assert_malformed('account_id=a%00b')

    def test_nul_next_to_a_known_account_id_is_a_malformed_request(self):
        self.assert_malformed(f'account_id={MARKET_KEY_1}&account_id=%00')

    def test_unknown_account_id_returns_an_empty_list(self):
        response = self.client.get('/api/market-keys/?account_id=unknown')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['results'], [])

    def test_known_account_id_is_returned(self):
        response = self.client.get(f'/api/market-keys/?account_id={MARKET_KEY_1}')

        self.assertEqual(response.status_code, 200)
        self.assertEqual([key['account_id'] for key in response.json()['results']], [MARKET_KEY_1])


class OtherParametersWithNulTestCase(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.create_market_key(MARKET_KEY_1, datetime(2026, 7, 1, tzinfo=timezone.utc))

    def test_search_asset_with_nul_returns_an_empty_list(self):
        response = self.client.get(f'/api/market-keys/search/?asset={CLASSIC_CODE}:{CLASSIC_ISSUER}%00')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['results'], [])

    def test_pair_path_with_nul_is_not_found(self):
        response = self.client.get(f'/api/market-keys/native-{CLASSIC_CODE}:{CLASSIC_ISSUER}%00/')

        self.assertEqual(response.status_code, 404)

    def test_page_with_nul_is_not_found(self):
        response = self.client.get('/api/market-keys/?page=%00')

        self.assertEqual(response.status_code, 404)


class RetrievePairWithTwoActiveKeysTestCase(ApiTestCase):
    url = f'/api/market-keys/native-{CLASSIC_CODE}:{CLASSIC_ISSUER}/'

    def test_earlier_locked_key_is_returned(self):
        self.create_market_key(MARKET_KEY_1, datetime(2026, 7, 2, tzinfo=timezone.utc))
        self.create_market_key(MARKET_KEY_2, datetime(2026, 7, 1, tzinfo=timezone.utc))

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['account_id'], MARKET_KEY_2)

    def test_lowest_id_is_returned_for_the_same_lock_time(self):
        locked_at = datetime(2026, 7, 1, tzinfo=timezone.utc)
        first = self.create_market_key(MARKET_KEY_2, locked_at)
        self.create_market_key(MARKET_KEY_1, locked_at)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['id'], first.id)

    def test_pair_without_active_key_is_not_found(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {'detail': 'No MarketKey matches the given query.'})


class VotingBoostTestCase(ApiTestCase):
    def test_boost_sum_of_ten_is_serialized(self):
        Asset.objects.filter(pk=self.native.pk).update(voting_boost=Decimal('9.9999'))
        Asset.objects.filter(pk=self.aqua.pk).update(voting_boost=Decimal('0.0001'))
        self.create_market_key(MARKET_KEY_1, datetime(2026, 7, 1, tzinfo=timezone.utc))

        response = self.client.get('/api/market-keys/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual([key['voting_boost'] for key in response.json()['results']], ['10.0000'])
