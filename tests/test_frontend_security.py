from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_no_inline_event_handlers():
    source = (ROOT / "WebFrontend" / "index.html").read_text() + (ROOT / "WebFrontend" / "js" / "app.js").read_text()
    for handler in ["onclick=", "onerror=", "onload=", "onmouseover=", "onmouseout="]:
        assert handler not in source.lower()


def test_external_results_are_escaped_and_urls_are_validated():
    source = (ROOT / "WebFrontend" / "js" / "app.js").read_text()
    assert ".textContent" in source
    assert "safeURL(" in source
    assert "innerHTML" not in source
    assert "insertAdjacentHTML" not in source
    assert "script-src 'self'" in (ROOT / "app" / "security.py").read_text()


def test_active_job_tracker_is_local_bounded_and_visibility_aware():
    source = (ROOT / "WebFrontend" / "js" / "app.js").read_text()
    markup = (ROOT / "WebFrontend" / "index.html").read_text()
    styles = (ROOT / "WebFrontend" / "css" / "style.css").read_text()

    assert "mediaVaultTrackedJobs" in source
    assert "slice(-20)" in source
    assert "24*60*60*1000" in source
    assert "/api/v1/jobs/track?" in source
    assert "visibilitychange" in source
    assert "setInterval(()=>this.tick(),3000)" in source
    assert "items.slice(0,3)" in source
    assert "App.jobRefresh" in source
    assert "result?.jobId" in source
    assert 'id="job-float"' in markup
    assert ".job-float" in styles
    assert "max-height:60vh" in styles


def test_resource_library_uses_explicit_short_lived_secret_reveal():
    source = (ROOT / "WebFrontend" / "js" / "app.js").read_text()
    markup = (ROOT / "WebFrontend" / "index.html").read_text()

    assert 'data-page="resources"' in markup
    assert "/api/v1/resources/recheck-permanent" in source
    assert "/reveal-access" in source
    assert "60000" in source
    assert "accessRevealTimers" in source
    assert "safeURL(item.shareURL)" in source
    assert "localStorage.setItem(secret" not in source
