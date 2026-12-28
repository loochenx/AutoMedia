import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "WebFrontend"


def frontend_source() -> str:
    files = [FRONTEND / "index.html", *sorted((FRONTEND / "src").rglob("*.ts*"))]
    return "\n".join(path.read_text(encoding="utf-8") for path in files)


def test_no_unsafe_html_or_inline_event_handlers():
    source = frontend_source()
    markup = (FRONTEND / "index.html").read_text(encoding="utf-8").lower()
    for handler in ["onclick=", "onerror=", "onload=", "onmouseover=", "onmouseout="]:
        assert handler not in markup
    assert "dangerouslySetInnerHTML" not in source
    assert "innerHTML" not in source
    assert "insertAdjacentHTML" not in source


def test_active_job_tracker_bounds_storage_and_scopes_rendering():
    tracker = (FRONTEND / "src/features/jobs/JobTrackerContext.tsx").read_text(encoding="utf-8")
    shell = (FRONTEND / "src/app/shell/AppShell.tsx").read_text(encoding="utf-8")
    jobs = (FRONTEND / "src/features/jobs/pages/JobsPage.tsx").read_text(encoding="utf-8")
    source = frontend_source()
    styles = "\n".join(path.read_text() for path in sorted((FRONTEND / "src").rglob("*.css")))

    # Both reload and insertion trim the same stored IDs; the full set of
    # bounded jobs is not a floating overlay. Browser checks exercise the
    # cutoff, request count, storage, main navigation and rendered case.
    assert tracker.count("slice(-20)") == 2
    assert "const MAX_AGE = 24 * 60 * 60 * 1000" in tracker
    assert "Number(item?.addedAt || 0) > cutoff" in tracker
    assert "trackedIds.includes(item.id)" in tracker
    assert "typeof payload.jobId" in source
    assert 'to={to}' in shell and 'to="/jobs?follow=1"' not in shell
    assert "follow.content" in jobs and "follow.content" not in shell
    assert ".job-float" not in styles


def test_resource_library_displays_access_code_without_persisting_it_locally():
    resource = (FRONTEND / "src/features/resources/pages/ResourceDetailPage.tsx").read_text(encoding="utf-8")
    source = frontend_source()

    assert "/api/v1/resources/recheck-permanent" in resource
    assert "/reveal-access" not in source
    assert "origin.accessCode" in resource
    assert "访问码" in resource
    # The clicked origin supplies the full authorized link; its ID only places feedback on that row.
    compact = re.sub(r"\s+", "", resource)
    assert "onCopy(origin.shareURL,origin.id,event.currentTarget)" in compact
    assert "onCopy={copyResource}" in resource
    assert "if(window.isSecureContext&&navigator.clipboard?.writeText)" in compact
    assert "awaitnavigator.clipboard.writeText(target.clipboard)" in compact
    assert "setCopyFallback({manual:target.manual,trimmedMagnet:target.trimmedMagnet})" in compact
    assert "setCopyFallback({manual:target.clipboard" not in compact
    assert "safeExternalUrl(origin.sourceURL)" in resource
    assert not re.search(r"localStorage|sessionStorage|writeStored|indexedDB", resource)
    assert "localStorage.setItem(secret" not in source


def test_every_triggerable_operation_has_a_chinese_name():
    """后端目录表与前端标签表的 id 必须一一对应。

    「计划与维护」页的每一行都来自 /api/v1/operations，显示名却归
    uiLabels.ts —— 中文文案集中在一处是本项目的约定。代价是目录表被拆成
    两半，可能各自演化：后端加一条作业，页面上就冒出一个 `strm.rebuild`
    这样的原始 id；前端删一条，那个动作就再也没人能触发。两边都不会报错，
    所以在这里守住。
    """
    from app.job_center.operations import OPERATIONS_BY_ID

    labels = (FRONTEND / "src" / "uiLabels.ts").read_text(encoding="utf-8")
    body = labels.split("operationLabels", 1)[1].split("export const", 1)[0]
    declared = set(re.findall(r'"([a-z0-9.]+)":\s*\{', body))

    assert declared == set(OPERATIONS_BY_ID), (
        f"后端多出 {set(OPERATIONS_BY_ID) - declared}；"
        f"前端多出 {declared - set(OPERATIONS_BY_ID)}"
    )
