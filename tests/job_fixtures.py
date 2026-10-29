"""Complete job capability doubles; unarranged operations fail explicitly."""

from types import SimpleNamespace
from app.db import SubscriptionRepo
from app.pipeline_store import PipelineStore
from app.resource_catalog import ResourceCatalog
from app.services.library_inventory import LibraryInventory
from app.services.organizer import AutoOrganizer
from app.services.season_alias import SeasonAliasStore


def pipeline_double(conn, fixture):
    config = getattr(fixture, 'config', SimpleNamespace(inventory={}, jobRetentionDays=30))
    for name, value in [('inventory', {}), ('jobRetentionDays', 30)]:
        if not hasattr(config, name):
            setattr(config, name, value)
    services = {
        'config': config, 'subscription_repo': SubscriptionRepo(conn),
        'store': PipelineStore(conn), 'resources': ResourceCatalog(conn),
        'snapshots': LibraryInventory(conn, lambda: config),
        'organizer': AutoOrganizer(), 'season_aliases': SeasonAliasStore(conn), 'tmdb': None,
    }
    def unused(*args, **kwargs):
        raise AssertionError('This job capability was not arranged by the test')
    methods = (
        'category', 'titles', 'classify_collected_resources', 'default_drive',
        'check_links', 'process_resource_fetch', 'manual_pack_gaps',
        'resource_prewarm_queries', 'resource_refresh_candidates', 'record_resource_refresh',
        'prewarm_allowed', 'prewarm_subscription', 'reconcile_subscription',
        'refresh_awaiting_selection_candidates', 'retry_task',
        '_refresh_pansou_health_if_due', '_prune_caches_if_due',
        '_prune_task_events_if_due', '_flush_ingest_notices',
    )
    for name, value in {**services, **dict.fromkeys(methods, unused)}.items():
        if not hasattr(fixture, name):
            setattr(fixture, name, value)
    return fixture
