import base64
import json
import plistlib
from urllib.error import HTTPError
from unittest.mock import MagicMock

from tools import rex_subscription_diagnostic as diagnostic


def documents(tmp_path, *, sync_url='http://192.168.0.4:1158'):
    def payload(url):
        return json.dumps({'serverURL': url, 'username': 'luochen', 'isEnabled': True,
                           'requiresAuthentication': True, 'password': 'secret-password-fixture',
                           'accessToken': 'secret-token-fixture'}).encode()
    preferences, journal = tmp_path/'preferences', tmp_path/'journal'
    preferences.write_bytes(plistlib.dumps({diagnostic.KEY: payload('http://192.168.0.4:1158/')}))
    journal.write_text(json.dumps({'version': 1, 'entries': {diagnostic.KEY: {
        'value': base64.b64encode(plistlib.dumps({'value': payload(sync_url)})).decode(),
        'modifiedAt': 1, 'pendingUpload': True,
    }}}))
    return preferences, journal


def test_consistent_configuration_is_read_only_and_never_returns_credentials(tmp_path):
    preferences, journal = documents(tmp_path)
    before = [p.read_bytes() for p in (preferences, journal)]
    report = diagnostic.inspect(preferences, journal, 'http://192.168.0.4:1158', 'luochen')
    assert report['configurationConsistent'] and report['syncPendingUpload']
    assert report['local'] == report['sync']
    assert 'secret-' not in json.dumps(report)
    assert before == [p.read_bytes() for p in (preferences, journal)]


def test_stale_sync_entry_is_reported_without_changing_it(tmp_path):
    preferences, journal = documents(tmp_path, sync_url='http://192.168.0.4:18716')
    report = diagnostic.inspect(preferences, journal, 'http://192.168.0.4:1158', 'luochen')
    assert not report['configurationConsistent']
    assert report['issues'] == ['sync_address_mismatch']


def test_invalid_sync_payload_does_not_echo_parser_input(tmp_path):
    preferences, journal = documents(tmp_path)
    journal.write_text('{secret-password-fixture')
    report = diagnostic.inspect(preferences, journal, 'http://192.168.0.4:1158', 'luochen')
    assert report['sync'] is None and report['issues'] == ['sync_unreadable']
    assert 'secret-' not in json.dumps(report)
    assert diagnostic.address('http://username:secret@host/') is None
    assert diagnostic.address('http://host/?token=secret') is None


def test_endpoint_checks_are_anonymous_get_only_and_do_not_read_error_body(monkeypatch):
    opener = MagicMock()
    response = MagicMock(status=200)
    response.read.return_value = b'"ok"'
    response.__enter__.return_value = response
    error = HTTPError('http://server', 401, 'Unauthorized', {}, None)
    opener.open.side_effect = [response, error]
    monkeypatch.setattr(diagnostic, 'build_opener', lambda *_: opener)
    result = diagnostic.endpoints('http://192.168.0.4:1158', 'luochen')
    assert result['serverReachable'] and result['subscriptionAuthenticationRequired'] and result['healthProtocolMatches']
    assert not result['authenticatedListVerified']
    assert all(call.args[0].method == 'GET' and call.args[0].data is None for call in opener.open.call_args_list)
