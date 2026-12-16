"""使用情况（GitHub Release 累计下载量）回归测试：纯函数汇总、缓存、限流与超时降级。"""

import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402


RELEASES_URL = (
    'https://api.github.com/repos/dqget/DashVector-Manager/releases?per_page=100'
)


class FakeResponse:
    """最小化的 urlopen 响应替身（支持 with / read）"""

    def __init__(self, payload=b''):
        self._buffer = io.BytesIO(payload)

    def read(self, size=-1):
        return self._buffer.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def reset_stats_cache():
    """每个用例都从空缓存开始，避免用例间互相命中"""
    app_module._download_stats_cache['time'] = 0.0
    app_module._download_stats_cache['data'] = None
    yield


@pytest.fixture
def client():
    return app_module.app.test_client()


def install_upstream(monkeypatch, responses):
    """
    替换 _open_stats_url。responses 为"按调用顺序消费"的响应列表，最后一项重复使用；
    每项可以是 bytes（原始响应体）/ dict 或 list（序列化为 JSON）/ Exception（抛出）。
    返回调用记录列表，供断言请求次数与请求头。
    """
    calls = []

    def _open(url, timeout=None, headers=None):
        calls.append({'url': url, 'timeout': timeout, 'headers': dict(headers or {})})
        value = responses[min(len(calls) - 1, len(responses) - 1)]
        if isinstance(value, Exception):
            raise value
        if isinstance(value, bytes):
            return FakeResponse(value)
        return FakeResponse(json.dumps(value).encode('utf-8'))

    monkeypatch.setattr(app_module, '_open_stats_url', _open)
    return calls


def make_release(tag, assets, published_at='2026-01-01T00:00:00Z'):
    return {'tag_name': tag, 'published_at': published_at, 'assets': assets}


def make_asset(name, count):
    return {'name': name, 'download_count': count}


def http_error(code):
    return urllib.error.HTTPError(RELEASES_URL, code, f'HTTP {code}', {}, None)


# ============================================================
#  纯函数：汇总多个 Release / 多个资产
# ============================================================

def test_summarize_multiple_releases_and_assets():
    releases = [
        make_release('v1.2.0', [
            make_asset('DashVector-Manager.exe', 30),
            make_asset('SHA256SUMS', 5),
        ], published_at='2026-02-02T08:00:00Z'),
        make_release('v1.1.0', [
            make_asset('DashVector-Manager.exe', 12),
            make_asset('DashVector-Manager.dmg', 3),
        ], published_at='2026-01-01T08:00:00Z'),
    ]

    result = app_module.summarize_release_downloads(releases)

    assert result['total_downloads'] == 50
    assert [r['tag'] for r in result['releases']] == ['v1.2.0', 'v1.1.0']
    assert result['releases'][0]['downloads'] == 35
    assert result['releases'][0]['published_at'] == '2026-02-02T08:00:00Z'
    assert result['releases'][0]['assets'] == [
        {'name': 'DashVector-Manager.exe', 'download_count': 30},
        {'name': 'SHA256SUMS', 'download_count': 5},
    ]
    assert result['releases'][1]['downloads'] == 15


def test_summarize_skips_assets_without_download_count():
    releases = [
        make_release('v1.0.0', [
            make_asset('ok.exe', 7),
            {'name': 'no-count.exe'},                 # 缺字段
            {'name': 'none-count.exe', 'download_count': None},
            {'name': 'text-count.exe', 'download_count': '9'},
            {'download_count': 4},                    # 缺资产名
        ]),
    ]

    result = app_module.summarize_release_downloads(releases)

    assert result['total_downloads'] == 11
    assert result['releases'][0]['downloads'] == 11
    assert [a['name'] for a in result['releases'][0]['assets']] == ['ok.exe', '']


def test_summarize_empty_list_is_zero():
    assert app_module.summarize_release_downloads([]) == {
        'total_downloads': 0,
        'releases': [],
    }
    assert app_module.summarize_release_downloads(None) == {
        'total_downloads': 0,
        'releases': [],
    }


# ============================================================
#  路由：正常返回结构与缓存
# ============================================================

def test_route_returns_full_structure(client, monkeypatch):
    calls = install_upstream(monkeypatch, [[
        make_release('v1.2.0', [make_asset('DashVector-Manager.exe', 4)]),
    ]])

    resp = client.get('/api/stats/downloads')

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['available'] is True
    assert data['total_downloads'] == 4
    assert data['source'] == 'github_releases'
    assert data['repo'] == app_module.GITHUB_REPO
    assert data['cached'] is False
    assert data['fetched_at']
    assert data['releases'][0]['tag'] == 'v1.2.0'
    assert data['releases'][0]['assets'][0]['name'] == 'DashVector-Manager.exe'
    # 匿名请求：不发 token，带 5 秒超时，只打白名单主机
    assert len(calls) == 1
    assert calls[0]['url'] == RELEASES_URL
    assert calls[0]['timeout'] == app_module.STATS_TIMEOUT == 5
    assert 'Authorization' not in calls[0]['headers']


def test_cache_hit_only_calls_upstream_once(client, monkeypatch):
    calls = install_upstream(monkeypatch, [[
        make_release('v1.2.0', [make_asset('a.exe', 8)]),
    ]])

    first = client.get('/api/stats/downloads').get_json()
    second = client.get('/api/stats/downloads').get_json()
    third = app_module.fetch_download_stats()

    assert len(calls) == 1
    assert first['cached'] is False
    assert second['cached'] is True
    assert third['cached'] is True
    assert second['total_downloads'] == first['total_downloads'] == 8


def test_cache_expires_after_ttl(client, monkeypatch):
    calls = install_upstream(monkeypatch, [
        [make_release('v1.2.0', [make_asset('a.exe', 8)])],
        [make_release('v1.2.0', [make_asset('a.exe', 9)])],
    ])

    assert client.get('/api/stats/downloads').get_json()['total_downloads'] == 8
    app_module._download_stats_cache['time'] -= app_module.STATS_CACHE_TTL
    refreshed = client.get('/api/stats/downloads').get_json()

    assert len(calls) == 2
    assert refreshed['total_downloads'] == 9
    assert refreshed['cached'] is False


def test_empty_release_list_is_available_zero(client, monkeypatch):
    install_upstream(monkeypatch, [[]])

    data = client.get('/api/stats/downloads').get_json()

    assert data['available'] is True
    assert data['total_downloads'] == 0
    assert data['releases'] == []
    assert data['cached'] is False


# ============================================================
#  路由：限流 / 超时 / 异常降级（状态码仍 200）
# ============================================================

@pytest.mark.parametrize('code', [403, 429])
def test_rate_limited_returns_200_unavailable(client, monkeypatch, code):
    install_upstream(monkeypatch, [http_error(code)])

    resp = client.get('/api/stats/downloads')

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['available'] is False
    assert data['reason'] == 'rate_limited'
    assert data['total_downloads'] is None
    assert data['releases'] == []
    assert data['error']


def test_timeout_degrades_to_network_error(client, monkeypatch):
    install_upstream(monkeypatch, [TimeoutError('timed out')])

    resp = client.get('/api/stats/downloads')

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['available'] is False
    assert data['reason'] == 'network_error'


def test_url_error_degrades_to_network_error(client, monkeypatch):
    install_upstream(
        monkeypatch,
        [urllib.error.URLError(ConnectionResetError('connection reset'))],
    )

    data = client.get('/api/stats/downloads').get_json()

    assert data['available'] is False
    assert data['reason'] == 'network_error'


def test_invalid_payload_degrades_without_exception(client, monkeypatch):
    install_upstream(monkeypatch, [b'not-json'])
    assert client.get('/api/stats/downloads').get_json()['reason'] == 'bad_response'

    install_upstream(monkeypatch, [{'message': 'Not Found'}])   # 非列表响应
    assert client.get('/api/stats/downloads').get_json()['reason'] == 'bad_response'


def test_upstream_error_status_is_not_rate_limited(client, monkeypatch):
    install_upstream(monkeypatch, [http_error(500)])

    data = client.get('/api/stats/downloads').get_json()

    assert data['available'] is False
    assert data['reason'] == 'upstream_error'


def test_failure_is_not_cached_so_retry_hits_upstream_again(client, monkeypatch):
    calls = install_upstream(monkeypatch, [
        http_error(403),
        [make_release('v1.2.0', [make_asset('a.exe', 6)])],
    ])

    failed = client.get('/api/stats/downloads').get_json()
    retried = client.get('/api/stats/downloads').get_json()

    assert failed['available'] is False
    assert retried['available'] is True
    assert retried['total_downloads'] == 6
    assert retried['cached'] is False
    assert len(calls) == 2


# ============================================================
#  统计源地址白名单
# ============================================================

@pytest.mark.parametrize('url', [
    'http://api.github.com/repos/x/y/releases',        # 非 HTTPS
    'https://evil.example.com/repos/x/y/releases',     # 非白名单主机
    'https://raw.githubusercontent.com/x/y/releases',  # 其它 GitHub 主机也不放行
])
def test_validate_stats_url_rejects_untrusted(url):
    with pytest.raises(app_module.StatsSourceError):
        app_module._validate_stats_url(url)


def test_validate_stats_url_accepts_github_api():
    assert app_module._validate_stats_url(RELEASES_URL) == RELEASES_URL
