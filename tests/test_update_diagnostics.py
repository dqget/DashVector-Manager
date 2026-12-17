# -*- coding: utf-8 -*-
"""更新失败结构化错误码、诊断接口脱敏与 last_check 记录。"""

import json
import sys
import urllib.error
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402


REPO_URL = 'https://github.com/dqget/DashVector-Manager/releases'


def make_release(tag='v1.4.1'):
    return {
        'tag_name': tag,
        'html_url': f'https://github.com/dqget/DashVector-Manager/releases/tag/{tag}',
        'body': 'notes',
        'assets': [],
    }


@pytest.fixture(autouse=True)
def reset_state():
    app_module._last_update_check = None
    app_module._release_cache['time'] = 0
    app_module._release_cache['data'] = None
    app_module.UpdateState.status = 'idle'
    app_module.UpdateState.error = None
    app_module.UpdateState.error_code = None
    app_module.UpdateState.retryable = None
    yield
    app_module._last_update_check = None


@pytest.fixture
def client():
    return app_module.app.test_client()


def assert_failure(resp, code, retryable):
    data = resp.get_json()
    assert resp.status_code == 502
    assert data['error_code'] == code
    assert data['retryable'] is retryable
    assert data['current_version'] == app_module.APP_VERSION
    assert data['update_source'] == 'github.com/dqget/DashVector-Manager'
    assert data['manual_download_url'].startswith(REPO_URL)
    checked = datetime.fromisoformat(data['checked_at'])
    assert checked.tzinfo is not None
    assert 'error' in data and data['error']


@pytest.mark.parametrize('status,code,retryable', [
    (403, 'rate_limited', True),
    (404, 'not_found', False),
    (500, 'upstream_error', True),
])
def test_check_update_http_error_codes(client, monkeypatch, status, code, retryable):
    def _fail():
        raise urllib.error.HTTPError('https://api.github.com/x', status, 'err', {}, None)

    monkeypatch.setattr(app_module, 'fetch_latest_release', _fail)
    resp = client.get('/api/check_update')
    assert_failure(resp, code, retryable)
    assert f'HTTP {status}' in resp.get_json()['error'] if status == 404 else True


def test_check_update_timeout_is_network_error(client, monkeypatch):
    def _fail():
        raise TimeoutError('timed out')

    monkeypatch.setattr(app_module, 'fetch_latest_release', _fail)
    resp = client.get('/api/check_update')
    assert_failure(resp, 'network_error', True)
    assert '网络连接异常或超时' in resp.get_json()['error']


def test_check_update_invalid_tag_is_invalid_response(client, monkeypatch):
    monkeypatch.setattr(app_module, 'fetch_latest_release',
                        lambda: make_release(tag='Release v1.1.1'))
    resp = client.get('/api/check_update')
    assert_failure(resp, 'invalid_response', True)


def test_check_update_invalid_repo_is_invalid_source(client, monkeypatch):
    monkeypatch.setattr(app_module, 'GITHUB_REPO', 'no-slash')
    resp = client.get('/api/check_update')
    data = resp.get_json()
    assert resp.status_code == 500
    assert data['error_code'] == 'invalid_source'
    assert data['retryable'] is False


def test_check_update_success_adds_source_and_checked_at(client, monkeypatch):
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: make_release())
    monkeypatch.setattr(app_module, 'can_auto_update', lambda: False)
    monkeypatch.setattr(app_module, 'auto_update_block_reason', lambda: 'macos_manual')
    data = client.get('/api/check_update').get_json()

    assert data['latest_version'] == '1.4.1'
    assert data['update_source'] == 'github.com/dqget/DashVector-Manager'
    assert data['manual_download_url'].endswith('/releases/tag/v1.4.1')
    assert data['checked_at']
    assert data['can_auto_update'] is False


def test_diagnostics_whitelist_and_last_check(client, monkeypatch):
    monkeypatch.setattr(
        app_module, 'fetch_latest_release',
        lambda: (_ for _ in ()).throw(urllib.error.HTTPError(
            'https://api.github.com/x', 403, 'rate', {}, None)))
    client.get('/api/check_update')

    resp = client.get('/api/diagnostics')
    data = resp.get_json()
    assert resp.status_code == 200
    assert set(data) == {'app_version', 'platform', 'frozen', 'update', 'config', 'server'}
    assert set(data['platform']) == {'system', 'release', 'machine'}
    assert set(data['update']) == {'source', 'can_auto_update', 'auto_update_reason', 'last_check'}
    last = data['update']['last_check']
    assert last['ok'] is False
    assert last['error_code'] == 'rate_limited'
    assert last['http_status'] == 403
    assert last['at']
    assert data['config']['source'] in ('platform', 'portable', 'env', 'override')
    assert data['server'] == {'port': 8899}


def test_diagnostics_never_leaks_config_path_or_credentials(client, monkeypatch):
    monkeypatch.setattr(app_module, 'describe_config_dir',
                        lambda root=None: ('/very/secret/config/path', 'env'))
    raw = client.get('/api/diagnostics').get_data(as_text=True)
    assert '/very/secret/config/path' not in raw
    text = raw.lower()
    for forbidden in ('api_key', 'endpoint', 'cookie', 'authorization'):
        assert forbidden not in text


def test_diagnostics_last_check_none_after_restart(client):
    data = client.get('/api/diagnostics').get_json()
    assert data['update']['last_check'] is None


def test_last_check_records_success(client, monkeypatch):
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: make_release())
    client.get('/api/check_update')
    last = client.get('/api/diagnostics').get_json()['update']['last_check']
    assert last['ok'] is True
    assert last['error_code'] is None
    assert last['http_status'] is None


def test_download_progress_exposes_optional_error_fields(client):
    app_module.UpdateState.status = 'error'
    app_module.UpdateState.error = '网络连接异常或超时'
    app_module.UpdateState.error_code = 'network_error'
    app_module.UpdateState.retryable = True
    data = client.get('/api/download_progress').get_json()
    assert data['error_code'] == 'network_error'
    assert data['retryable'] is True
