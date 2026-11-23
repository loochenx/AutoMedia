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


def test_external_urls_are_protocol_allowlisted():
    source = frontend_source()
    assert "safeExternalUrl" in source
    assert '"http:", "https:"' in source
    assert "script-src 'self'" in (ROOT / "app" / "security.py").read_text()


def test_active_job_tracker_is_local_bounded_and_visibility_aware():
    source = frontend_source()
    styles = "\n".join(path.read_text() for path in sorted((FRONTEND / "src").rglob("*.css")))

    assert "mediaauto.activeJobs.v1" in source
    assert "slice(-20)" in source
    assert "24 * 60 * 60 * 1000" in source
    assert "/api/v1/jobs/track?" in source
    assert "visibilitychange" in source
    assert "document.hidden" in source
    assert re.search(r"\bsetTimeout\(\s*refresh\s*,", source)
    assert "sorted.slice(0, 3)" in source
    assert "typeof payload.jobId" in source
    assert "job-float" in source
    assert ".job-float" in styles
    assert re.search(r"max-height:\s*60d?vh", styles)


def test_resource_library_displays_access_code_without_persisting_it_locally():
    source = frontend_source()

    assert "/api/v1/resources/recheck-permanent" in source
    assert "/reveal-access" not in source
    assert "origin.accessCode" in source
    assert "访问码" in source
    assert "onCopy(origin.shareURL)" in source
    assert 'action.run(() => copyText(url), "已复制")' in source
    assert "safeExternalUrl(origin.sourceURL)" in source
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
