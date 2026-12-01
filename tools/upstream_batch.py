"""Independent official updates share a durable batch without suite rollback."""
from pathlib import Path
import shutil
import subprocess

from app.contracts.system_updates import UpdateStep


def run_upstreams(owner):
    transaction=owner.state['transaction']
    if transaction.get('kind')!='upstreams':raise ValueError('not_an_upstream_batch')
    owner.suite_mode=True
    batch=owner.private/str(owner.status.run.id)
    batch.mkdir(mode=0o700,exist_ok=True)
    failed=False
    for service in ('drivemby-agent','pansou'):
        if service not in transaction['images']:continue
        step=next(item for item in owner.status.run.steps if item.service==service)
        pending=owner.current_transaction()
        pending_service=('drivemby-agent' if pending.get('kind')=='agent' else 'pansou') if pending else None
        if step.state in {'succeeded','skipped','recovered','failed'} and pending_service!=service:
            failed |= step.state not in {'succeeded','skipped'}
            continue
        child=batch/service
        child.mkdir(exist_ok=True)
        try:
            component=owner.current_transaction()
            if component:
                if component.get('verified'):
                    owner.cleanup(child,[component['previous']])
                    step.state='succeeded'
                else:
                    owner.record_failure(RuntimeError('update_interrupted'))
                    owner.recover_transaction(child)
                    owner.status.available=True;owner.status.reason=None
                    step.state,step.message='recovered','执行被中断，已恢复原版本'
                    failed=True
            elif step.state=='running':
                owner.record_failure(RuntimeError('update_interrupted'))
                step.state,step.message='failed','执行被中断，尚未切换服务'
                failed=True
            elif service == 'drivemby-agent':
                step.state,step.message='skipped','Agent 使用自身更新'
            else:
                step.state='running';owner.persist();owner.last_recovery=False
                owner.update_pansou(child,pinned=transaction['images'][service])
                step.state='succeeded'
        except Exception as error:
            failure=owner.record_failure(error)
            step.state='recovered' if owner.last_recovery and not owner.current_transaction() else 'failed'
            step.message=failure.message if failure else '组件更新未完成'
            failed=True
            if owner.current_transaction():
                owner.status.available=False;owner.status.reason='组件恢复尚未完成，已停止后续更新'
                owner.finish(False,'组件恢复失败；已停止后续更新并保留现场');return
        owner.persist()
    # Successful component backups can be removed even if an independent peer
    # failed. The failed peer's directory is retained for diagnosis.
    owner.phase('cleaning','清理已验收组件的本批备份')
    for record in transaction.get('deferred',[]):
        path=Path(record['batch'])
        if not path.is_relative_to(batch) or path==batch or path.is_symlink():raise ValueError('upstream_cleanup_path_invalid')
        shutil.rmtree(path,ignore_errors=True)
        for image in record['images']:
            try:
                if not owner.docker.call('ps','-aq','--filter','ancestor='+image,capture=True).strip():owner.docker.call('image','rm',image)
            except (OSError,subprocess.SubprocessError):pass
    owner.suite_mode=False
    owner.state['transaction']=None
    owner.refresh(pull=False)
    owner.finish(not failed,'更新完成并通过验收' if not failed else '部分组件未完成更新；其他已验收组件保持当前版本')
    if not failed:shutil.rmtree(batch)


def begin_upstreams(owner, images, *, preserve_steps=False):
    if not images or set(images) - {'pansou'}:
        raise ValueError('unavailable_update_target')
    if not preserve_steps:
        owner.status.run.steps=[UpdateStep(service=name) for name in images]
    owner.state['transaction']={'kind':'upstreams','images':images,'component':None,'deferred':[]}
    owner.persist()
    run_upstreams(owner)
