import logging

from django.conf import settings
from django.db import connection

from aqua_marketkeys_tracker.marketkeys.loaders.market_keys import MarketKeyLoader
from aqua_marketkeys_tracker.marketkeys.parser import MarketKeyParser
from aqua_marketkeys_tracker.taskapp import app as celery_app


logger = logging.getLogger(__name__)

MARKET_KEYS_PAGE_LIMIT = 200

ASSETS_ENDPOINT = '/api/v1/assets/'
ASSETS_CHUNK_SIZE = 100

# PostgreSQL advisory lock key held while task_update_market_keys runs.
UPDATE_MARKET_KEYS_LOCK_ID = 7_301_209_001


@celery_app.task(ignore_result=True)
def task_update_market_keys():
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_lock(%s)', [UPDATE_MARKET_KEYS_LOCK_ID])
        acquired = cursor.fetchone()[0]

    if not acquired:
        logger.info('Market key update skipped: another update is running.')
        return

    try:
        marker_key = settings.UPVOTE_MARKET_KEY_MARKER
        parser = MarketKeyParser(marker_key, NotImplemented)
        loader = MarketKeyLoader(marker_key, parser)
        loader.load_market_keys()

        if parser.created_new_assets:
            # Newly discovered assets have in_asset_registry=False until the
            # registry sync runs (scheduled daily). Trigger it right away so
            # whitelisted assets don't spend up to a day flagged as unlisted.
            task_sync_asset_registry.delay()
    finally:
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_unlock(%s)', [UPDATE_MARKET_KEYS_LOCK_ID])


@celery_app.task(ignore_result=True)
def task_sync_asset_registry():
    from aqua_marketkeys_tracker.marketkeys.loaders.asset_registry import AssetRegistryLoader

    AssetRegistryLoader().run()
