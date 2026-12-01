"""Pure durable enqueue shared by request and pipeline owners."""
from uuid import NAMESPACE_URL,uuid5
from .store import JobStore


def enqueue_share_scan(jobs: JobStore,subscription: dict,url: str,source: str='manual') -> dict:
    title='手动补集扫描'+(f" · {subscription['title']}" if subscription.get('title') else '')
    result=jobs.enqueue(module='resources',kind='share_cherry_pick',title=title,source=source,
        target_type='subscription',target_id=subscription['id'],mode=str(uuid5(NAMESPACE_URL,url)),priority=10,
        metadata={'url':url,'subscriptionId':subscription['id']},progress_total=None,progress_unit='目录',indeterminate=True)
    return {'jobId':result['job']['id'],'state':result['job']['state'],'deduplicated':result['deduplicated']}
