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
    styles = (FRONTEND / "src" / "styles.css").read_text()

    assert "mediavault.activeJobs.v1" in source
    assert "slice(-20)" in source
    assert "24 * 60 * 60 * 1000" in source
    assert "/api/v1/jobs/track?" in source
    assert "visibilitychange" in source
    assert "setTimeout(refresh, 3000)" in source
    assert "sorted.slice(0, 3)" in source
    assert "typeof payload.jobId" in source
    assert "job-float" in source
    assert ".job-float" in styles
    assert "max-height: 60vh" in styles


def test_resource_library_displays_access_code_without_persisting_it_locally():
    source = frontend_source()

    assert "/api/v1/resources/recheck-permanent" in source
    assert "/reveal-access" not in source
    assert "origin.accessCode" in source
    assert "访问码" in source
    assert "copyText(origin.shareURL)" in source
    assert "safeExternalUrl(origin.sourceURL)" in source
    assert "localStorage.setItem(secret" not in source
