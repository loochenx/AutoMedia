#!/usr/bin/env python3
"""Read-only Rex subscription configuration and anonymous endpoint checks.

Never accesses Keychain, sends a password, edits preferences or changes sync.
Only allowlisted configuration fields leave this process.
"""

from __future__ import annotations

import os
import argparse
import base64
import json
from pathlib import Path
import plistlib
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

KEY = 'rex.moviepilot.configuration.v1'
LIMIT = 8 * 1024 * 1024


def read_bytes(path: Path) -> bytes:
    with path.open('rb') as stream:
        data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError('configuration_too_large')
    return data


def address(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value.strip())
        if (parsed.scheme not in {'http', 'https'} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or parsed.path not in {'', '/'}):
            return None
        port = parsed.port
        host = parsed.hostname.lower()
        if ':' in host:
            host = '[' + host + ']'
        suffix = f':{port}' if port and port != {'http': 80, 'https': 443}[parsed.scheme] else ''
        return parsed.scheme + '://' + host + suffix
    except ValueError:
        return None


def configuration(raw: object) -> dict:
    if not isinstance(raw, bytes):
        raise ValueError('configuration_not_bytes')
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('configuration_not_object')
    # Do not return password/accessToken, their values or even their lengths.
    return {
        'serverURL': address(value.get('serverURL')),
        'username': value.get('username') if isinstance(value.get('username'), str) else None,
        'enabled': value.get('isEnabled') is True,
        'requiresAuthentication': value.get('requiresAuthentication') is True,
    }


def inspect(preferences: Path, journal: Path, expected_url: str, username: str) -> dict:
    expected = address(expected_url)
    if expected is None:
        raise ValueError('expected_address_invalid')
    checks: dict = {}
    issues: list[str] = []
    for source, path in [('local', preferences), ('sync', journal)]:
        try:
            raw = read_bytes(path)
            if source == 'local':
                public = configuration(plistlib.loads(raw)[KEY])
            else:
                entry = json.loads(raw)['entries'][KEY]
                decoded = base64.b64decode(entry['value'], validate=True)
                public = configuration(plistlib.loads(decoded)['value'])
                checks['syncPendingUpload'] = entry.get('pendingUpload') is True
            checks[source] = public
            if public['serverURL'] != expected:
                issues.append(source + '_address_mismatch')
            if public['username'] != username:
                issues.append(source + '_username_mismatch')
            if not public['enabled']:
                issues.append(source + '_disabled')
            if not public['requiresAuthentication']:
                issues.append(source + '_authentication_disabled')
        except (OSError, ValueError, KeyError, TypeError, plistlib.InvalidFileException):
            # Parser exceptions can contain input values. Never propagate them.
            checks[source] = None
            issues.append(source + '_unreadable')
    return {'readOnly': True, 'expectedAddress': expected, 'expectedUsername': username,
            'configurationConsistent': not issues, 'issues': issues, **checks}


def endpoints(base_url: str, username: str) -> dict:
    base = address(base_url)
    if base is None:
        raise ValueError('expected_address_invalid')
    opener = build_opener(ProxyHandler({}))
    statuses = {}
    health_protocol = False
    for name, path in [('health', '/healthz'), ('subscription', '/api/v1/subscribe/user/' + quote(username, safe=''))]:
        try:
            # Probe the expected server, never an arbitrary stale client URL.
            with opener.open(Request(base + path, method='GET'), timeout=3) as response:
                statuses[name] = response.status
                if name == 'health':
                    try:
                        health_protocol = json.loads(response.read(256)) == 'ok'
                    except (ValueError, UnicodeError):
                        health_protocol = False
        except HTTPError as exc:
            statuses[name] = exc.code
            exc.close()
        except (OSError, URLError):
            statuses[name] = None
    return {'endpointStatus': statuses, 'serverReachable': statuses['health'] == 200,
            'healthProtocolMatches': health_protocol,
            'subscriptionAuthenticationRequired': statuses['subscription'] == 401,
            'authenticatedListVerified': False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preferences', type=Path, default=Path.home() / 'Library/Preferences/tv.rexnow.app.plist')
    parser.add_argument('--journal', type=Path, default=Path.home() / 'Library/Application Support/RexSettingsSync/versions.json')
    parser.add_argument('--expected-url', required=True)
    parser.add_argument('--username', default=os.environ.get('MEDIAAUTO_ADMIN_USERNAME', 'automedia').strip())
    parser.add_argument('--offline', action='store_true')
    args = parser.parse_args()
    try:
        result = inspect(args.preferences, args.journal, args.expected_url, args.username)
        if not args.offline:
            result.update(endpoints(args.expected_url, args.username))
    except ValueError:
        parser.error('expected-address-invalid')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if (result['configurationConsistent'] and result.get('serverReachable', True)
                 and result.get('healthProtocolMatches', True)
                 and result.get('subscriptionAuthenticationRequired', True)) else 1


if __name__ == '__main__':
    raise SystemExit(main())
