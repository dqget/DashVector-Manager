# -*- coding: utf-8 -*-
"""自动更新网络健壮性：超时分离、瞬时错误有限重试、非瞬时错误不重试、残留清理。"""

import hashlib
import io
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402


EXE_NAME = app_module.UPDATE_ASSET_NAME
SUMS_NAME = app_module.UPDATE_CHECKSUMS_NAME
EXE_URL = 'https://github.com/dqget/DashVector-Manager/releases/download/v1.3.0/DashVector-Manager.exe'
SUMS_URL = 'https://github.com/dqget/DashVector-Manager/releases/download/v1.3.0/SHA256SUMS'
REPO_URL = 'https://github.com/dqget/DashVector-Manager/releases'
EVIL_URL = 'https://evil.example.com/SHA256SUMS'


class FakeResponse:
    def __init__(self, payload=b'', headers=None):
        self._buffer = io.BytesIO(payload)
        self.headers = headers or {}

    def read(self, size=-1):
        return self._buffer.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class BrokenStreamResponse(FakeResponse):
    """先吐一点数据再断流，模拟下载中途超时，留下半截 .part"""

    def __init__(self, first_chunk, headers=None):
        super().__init__(b'', headers)
        self._first = first_chunk
        self._sent = False

    def read(self, size=-1):
        if not self._sent:
            self._sent = True
            return self._first
        raise TimeoutError('read timed out')


class FakeSocket:
    """记录 settimeout 调用，模拟 urllib 响应底层的 socket。"""

    def __init__(self):
        self.timeouts = []

    def settimeout(self, value):
        self.timeouts.append(value)


class FakeRaw:
    def __init__(self, sock):
        self._sock = sock


class FakeFp:
    def __init__(self, sock):
        self.raw = FakeRaw(sock)


class ResponseWithSocket(FakeResponse):
    def __init__(self, payload=b'', headers=None):
        super().__init__(payload, headers)
        self.sock = FakeSocket()
        self.fp = FakeFp(self.sock)


class RecordingOpener:
    """替代 _UPDATE_OPENER，记录 urllib 实际收到的 timeout。"""

    def __init__(self, response):
        self.response = response
        self.calls = []

    def open(self, req, timeout=None):
        if not isinstance(timeout, (int, float)):
            # 真实 socket.settimeout 对元组的报错，用于复现线上问题
            raise TypeError("'tuple' object cannot be interpreted as an integer")
        self.calls.append((req.full_url, timeout))
        return self.response


@pytest.fixture(autouse=True)
def reset_update_module():
    app_module.UpdateState.status = 'idle'
    app_module.UpdateState.progress = 0
    app_module.UpdateState.downloaded_bytes = 0
    app_module.UpdateState.total_bytes = 0
    app_module.UpdateState.error = None
    app_module.UpdateState.version = None
    app_module.UpdateState.sha256 = None
    app_module.UpdateState.size = 0
    app_module._release_cache['time'] = 0
    app_module._release_cache['data'] = None
    yield


@pytest.fixture
def sleeps(monkeypatch):
    """记录退避等待而不真正 sleep"""
    delays = []
    monkeypatch.setattr(app_module.time, 'sleep', lambda seconds: delays.append(seconds))
    return delays


def make_release(payload=None, assets=None):
    if assets is not None:
        return {'tag_name': 'v1.3.0', 'html_url': REPO_URL, 'body': 'notes', 'assets': assets}
    return {'tag_name': 'v1.3.0', 'html_url': REPO_URL, 'body': 'notes', 'assets': []}


def make_sums(payload, name=EXE_NAME):
    digest = hashlib.sha256(payload).hexdigest()
    return f'{digest}  {name}\n'.encode(), digest


def make_assets(payload, digest):
    return [
        {'name': EXE_NAME, 'browser_download_url': EXE_URL,
         'size': len(payload), 'digest': 'sha256:' + digest},
        {'name': SUMS_NAME, 'browser_download_url': SUMS_URL},
    ]


def prepare(monkeypatch, tmp_path, release):
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: release)
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path))


# ============================================================
#  超时参数
# ============================================================

def test_metadata_and_download_use_separate_timeouts(monkeypatch, tmp_path):
    """元数据与产物下载各自使用 (连接, 读取) 超时，且下载读取更宽"""
    payload = b'MZ' + b'binary'
    sums, digest = make_sums(payload)
    prepare(monkeypatch, tmp_path, make_release(assets=make_assets(payload, digest)))
    seen = {}

    def _open(url, timeout, headers=None):
        seen[url] = timeout
        if url == SUMS_URL:
            return FakeResponse(sums)
        return FakeResponse(payload, {'Content-Length': str(len(payload))})

    monkeypatch.setattr(app_module, '_open_update_url', _open)
    app_module._download_update_worker()

    assert seen[SUMS_URL] == app_module.UPDATE_METADATA_TIMEOUT
    assert seen[EXE_URL] == app_module.UPDATE_DOWNLOAD_TIMEOUT
    assert isinstance(seen[SUMS_URL], tuple) and len(seen[SUMS_URL]) == 2
    assert app_module.UPDATE_METADATA_TIMEOUT[1] < app_module.UPDATE_DOWNLOAD_TIMEOUT[1]


@pytest.mark.parametrize('timeout', [
    app_module.UPDATE_METADATA_TIMEOUT,
    app_module.UPDATE_DOWNLOAD_TIMEOUT,
])
def test_open_update_url_passes_numeric_connect_timeout_to_urllib(
    monkeypatch, timeout
):
    """urllib 只接受数值超时：元组必须拆开，连接后再设置读超时。"""
    response = ResponseWithSocket(b'{}')
    opener = RecordingOpener(response)
    monkeypatch.setattr(app_module, '_UPDATE_OPENER', opener)
    url = 'https://api.github.com/repos/dqget/DashVector-Manager/releases/latest'

    result = app_module._open_update_url(url, timeout)

    assert result is response
    assert opener.calls == [(url, timeout[0])]
    assert isinstance(opener.calls[0][1], int)
    assert response.sock.timeouts == [timeout[1]]


def test_open_update_url_keeps_single_numeric_timeout(monkeypatch):
    response = ResponseWithSocket(b'{}')
    opener = RecordingOpener(response)
    monkeypatch.setattr(app_module, '_UPDATE_OPENER', opener)
    url = 'https://api.github.com/repos/dqget/DashVector-Manager/releases/latest'

    app_module._open_update_url(url, 7)

    assert opener.calls == [(url, 7)]
    assert response.sock.timeouts == []


def test_fetch_latest_release_with_real_opener_does_not_crash_on_tuple_timeout(
    monkeypatch
):
    """复现检查更新路径：真实 _open_update_url + 元组常量不能再抛 tuple TypeError。"""
    payload = json.dumps(make_release()).encode('utf-8')
    response = ResponseWithSocket(payload)
    opener = RecordingOpener(response)
    monkeypatch.setattr(app_module, '_UPDATE_OPENER', opener)

    data = app_module.fetch_latest_release()

    assert data['tag_name'] == 'v1.3.0'
    assert opener.calls[0][1] == app_module.UPDATE_CONNECT_TIMEOUT
    assert response.sock.timeouts == [app_module.UPDATE_METADATA_TIMEOUT[1]]


# ============================================================
#  瞬时错误重试
# ============================================================

def test_checksums_timeout_retries_then_succeeds(monkeypatch, tmp_path, sleeps):
    payload = b'MZ' + b'binary'
    sums, digest = make_sums(payload)
    prepare(monkeypatch, tmp_path, make_release(assets=make_assets(payload, digest)))
    attempts = []

    def _open(url, timeout, headers=None):
        if url == SUMS_URL:
            attempts.append(url)
            if len(attempts) < 3:
                raise TimeoutError('timed out')
            return FakeResponse(sums)
        return FakeResponse(payload, {'Content-Length': str(len(payload))})

    monkeypatch.setattr(app_module, '_open_update_url', _open)
    app_module._download_update_worker()

    assert len(attempts) == 3
    assert sleeps == [1.0, 2.0]
    assert app_module.UpdateState.status == 'downloaded'
    assert app_module.UpdateState.sha256 == digest


def test_http_5xx_retries_then_succeeds(monkeypatch, tmp_path, sleeps):
    payload = b'MZ' + b'binary'
    sums, digest = make_sums(payload)
    prepare(monkeypatch, tmp_path, make_release(assets=make_assets(payload, digest)))
    attempts = []

    def _open(url, timeout, headers=None):
        if url == SUMS_URL:
            attempts.append(url)
            if len(attempts) < 3:
                raise urllib.error.HTTPError(url, 503, 'service unavailable', {}, None)
            return FakeResponse(sums)
        return FakeResponse(payload, {'Content-Length': str(len(payload))})

    monkeypatch.setattr(app_module, '_open_update_url', _open)
    app_module._download_update_worker()

    assert len(attempts) == 3
    assert sleeps == [1.0, 2.0]
    assert app_module.UpdateState.status == 'downloaded'


def test_retry_exhausted_reports_network_error_with_manual_link(monkeypatch, tmp_path, sleeps):
    payload = b'MZ' + b'binary'
    _, digest = make_sums(payload)
    prepare(monkeypatch, tmp_path, make_release(assets=make_assets(payload, digest)))
    attempts = []

    def _open(url, timeout, headers=None):
        attempts.append(url)
        raise urllib.error.URLError(TimeoutError('timed out'))

    monkeypatch.setattr(app_module, '_open_update_url', _open)
    app_module._download_update_worker()

    assert len(attempts) == app_module.UPDATE_RETRY_ATTEMPTS + 1
    assert sleeps == list(app_module.UPDATE_RETRY_BACKOFF)
    error = app_module.UpdateState.error or ''
    assert app_module.UpdateState.status == 'error'
    assert '网络连接异常或超时' in error
    assert REPO_URL in error                 # 手动下载指引
    assert '次，' not in error and '秒后重试' not in error   # 重试细节只写日志
    assert not (tmp_path / (EXE_NAME + '.new.part')).exists()


# ============================================================
#  非瞬时错误：绝不重试
# ============================================================

@pytest.mark.parametrize('code', [403, 404])
def test_http_4xx_is_not_retried(monkeypatch, tmp_path, sleeps, code):
    prepare(monkeypatch, tmp_path, make_release(assets=make_assets(b'MZx', '0' * 64)))
    attempts = []

    def _open(url, timeout, headers=None):
        attempts.append(url)
        raise urllib.error.HTTPError(url, code, 'nope', {}, None)

    monkeypatch.setattr(app_module, '_open_update_url', _open)
    app_module._download_update_worker()

    assert len(attempts) == 1
    assert sleeps == []
    error = app_module.UpdateState.error or ''
    if code == 403:
        assert '403' in error and '限流' in error
        assert REPO_URL in error
    else:
        assert '404' in error and SUMS_URL in error


def test_hash_mismatch_is_not_retried(monkeypatch, tmp_path, sleeps):
    payload = b'MZ' + b'payload'
    prepare(monkeypatch, tmp_path, make_release(assets=[
        {'name': EXE_NAME, 'browser_download_url': EXE_URL, 'size': len(payload)},
        {'name': SUMS_NAME, 'browser_download_url': SUMS_URL},
    ]))
    exe_attempts = []

    def _open(url, timeout, headers=None):
        if url == SUMS_URL:
            return FakeResponse(('0' * 64 + f'  {EXE_NAME}\n').encode())
        exe_attempts.append(url)
        return FakeResponse(payload, {'Content-Length': str(len(payload))})

    monkeypatch.setattr(app_module, '_open_update_url', _open)
    app_module._download_update_worker()

    assert len(exe_attempts) == 1               # 下载完成但哈希不符，不重试
    assert sleeps == []
    assert app_module.UpdateState.status == 'error'
    assert '文件校验不通过' in (app_module.UpdateState.error or '')


def test_size_mismatch_is_not_retried(monkeypatch, tmp_path, sleeps):
    payload = b'MZ' + b'payload'
    sums, digest = make_sums(payload)
    prepare(monkeypatch, tmp_path, make_release(assets=[
        {'name': EXE_NAME, 'browser_download_url': EXE_URL,
         'size': len(payload) + 99, 'digest': 'sha256:' + digest},
        {'name': SUMS_NAME, 'browser_download_url': SUMS_URL},
    ]))
    exe_attempts = []

    def _open(url, timeout, headers=None):
        if url == SUMS_URL:
            return FakeResponse(sums)
        exe_attempts.append(url)
        return FakeResponse(payload, {'Content-Length': str(len(payload))})

    monkeypatch.setattr(app_module, '_open_update_url', _open)
    app_module._download_update_worker()

    assert len(exe_attempts) == 1
    assert sleeps == []
    assert app_module.UpdateState.status == 'error'
    assert '文件校验不通过' in (app_module.UpdateState.error or '')


# ============================================================
#  重定向安全：重试不放松逐跳校验
# ============================================================

def test_redirect_to_untrusted_host_rejected_even_after_retry(monkeypatch, tmp_path, sleeps):
    prepare(monkeypatch, tmp_path, make_release(assets=make_assets(b'MZx', '0' * 64)))
    handler = app_module._SafeRedirectHandler()
    attempts = []

    def _open(url, timeout, headers=None):
        attempts.append(url)
        if len(attempts) == 1:
            raise TimeoutError('timed out')      # 首跳瞬时失败，进入重试
        handler.redirect_request(
            urllib.request.Request(url), None, 302, 'Found', {}, EVIL_URL)

    monkeypatch.setattr(app_module, '_open_update_url', _open)
    app_module._download_update_worker()

    # 重试到第二跳时被白名单拒绝，之后不再重试
    assert len(attempts) == 2
    assert sleeps == [1.0]
    error = app_module.UpdateState.error or ''
    assert 'evil.example.com' in error
    assert app_module.UpdateState.status == 'error'


# ============================================================
#  下载重试的残留清理
# ============================================================

def test_part_file_is_removed_before_download_retry(monkeypatch, tmp_path, sleeps):
    payload = b'MZ' + b'new-binary'
    sums, digest = make_sums(payload)
    prepare(monkeypatch, tmp_path, make_release(assets=make_assets(payload, digest)))
    part = tmp_path / (EXE_NAME + '.new.part')
    exe_attempts = 0
    part_seen = []

    def _open(url, timeout, headers=None):
        nonlocal exe_attempts
        if url == SUMS_URL:
            return FakeResponse(sums)
        exe_attempts += 1
        part_seen.append(part.exists())
        if exe_attempts == 1:
            # 写到一半断流：worker 会把半截内容留在 .part 上
            return BrokenStreamResponse(payload[:7], {'Content-Length': str(len(payload))})
        return FakeResponse(payload, {'Content-Length': str(len(payload))})

    monkeypatch.setattr(app_module, '_open_update_url', _open)
    app_module._download_update_worker()

    assert exe_attempts == 2
    assert sleeps == [1.0]
    assert part_seen == [False, False]           # 每次尝试前都已清理
    assert app_module.UpdateState.status == 'downloaded'
    assert (tmp_path / (EXE_NAME + '.new')).read_bytes() == payload
    assert not part.exists()


def test_download_retry_exhausted_leaves_no_partial_files(monkeypatch, tmp_path, sleeps):
    payload = b'MZ' + b'binary'
    sums, digest = make_sums(payload)
    prepare(monkeypatch, tmp_path, make_release(assets=make_assets(payload, digest)))
    exe_attempts = []

    def _open(url, timeout, headers=None):
        if url == SUMS_URL:
            return FakeResponse(sums)
        exe_attempts.append(url)
        return BrokenStreamResponse(payload[:7], {'Content-Length': str(len(payload))})

    monkeypatch.setattr(app_module, '_open_update_url', _open)
    app_module._download_update_worker()

    assert len(exe_attempts) == app_module.UPDATE_RETRY_ATTEMPTS + 1
    assert sleeps == list(app_module.UPDATE_RETRY_BACKOFF)
    assert not (tmp_path / (EXE_NAME + '.new')).exists()
    assert not (tmp_path / (EXE_NAME + '.new.part')).exists()


# ============================================================
#  版本检查也走同一套重试
# ============================================================

def test_release_api_timeout_retries(monkeypatch, sleeps):
    attempts = []

    def _open(url, timeout, headers=None):
        attempts.append(url)
        if len(attempts) < 2:
            raise TimeoutError('timed out')
        return FakeResponse(b'{"tag_name": "v1.3.0", "html_url": "%s", "assets": []}'
                            % REPO_URL.encode())

    monkeypatch.setattr(app_module, '_open_update_url', _open)
    release = app_module.fetch_latest_release()

    assert release['tag_name'] == 'v1.3.0'
    assert len(attempts) == 2
    assert sleeps == [1.0]


def test_check_update_timeout_points_to_manual_download(monkeypatch, sleeps):
    def _open(url, timeout, headers=None):
        raise TimeoutError('timed out')

    monkeypatch.setattr(app_module, '_open_update_url', _open)
    resp = app_module.app.test_client().get('/api/check_update')

    assert resp.status_code == 502
    error = resp.get_json()['error']
    assert '网络连接异常或超时' in error
    assert REPO_URL in error

