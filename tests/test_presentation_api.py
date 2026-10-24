"""Admin authentication and explicit retry dispatch at the HTTP boundary."""

import app.main as main
from test_api_auth import authenticated_client


def test_presentation_retry_requires_csrf_and_enqueues_only_observation(monkeypatch):
    calls = []
    client, csrf = authenticated_client(monkeypatch)
    monkeypatch.setattr(main.services.api_jobs.presentation, 'retry', lambda identifier: (
        calls.append(identifier) or {'job':{'id':'presentation-retry','state':'queued'}, 'deduplicated':False}
    ))
    try:
        path = '/api/v1/assets/presentation-observations/observation-a/retry'
        assert client.post(path).status_code == 403
        assert calls == []
        response = client.post(path, headers={'X-CSRF-Token':csrf})
        assert response.status_code == 202
        assert response.json()['jobId'] == 'presentation-retry'
        assert calls == ['observation-a']
    finally:
        client.__exit__(None, None, None)


def test_presentation_missing_read_and_invalid_retry_have_explicit_errors(monkeypatch):
    client, csrf = authenticated_client(monkeypatch)
    def unavailable(_identifier):
        raise ValueError('当前展示观察不可重试')
    monkeypatch.setattr(main.services.api_jobs.presentation, 'retry', unavailable)
    try:
        path = '/api/v1/assets/presentation-observations/observation-missing'
        assert client.get(path).status_code == 404
        assert client.post(path + '/retry', headers={'X-CSRF-Token':csrf}).status_code == 409
    finally:
        client.__exit__(None, None, None)
