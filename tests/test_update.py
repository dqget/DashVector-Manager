# -*- coding: utf-8 -*-
"""自动更新链路回归测试：版本解析、atom tag、校验清单、失败回滚与本地请求校验。"""

import hashlib
import io
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402


EXE_NAME = app_module.UPDATE_ASSET_NAME
SUMS_NAME = app_module.UPDATE_CHECKSUMS_NAME
EXE_URL = 'https://github.com/dqget/DashVector-Manager/releases/download/v1.2.0/DashVector-Manager.exe'
SUMS_URL = 'https://github.com/dqget/DashVector-Manager/releases/download/v1.2.0/SHA256SUMS'
CLIENT_HEADERS = {app_module.UPDATE_CLIENT_HEADER: '1'}
REPO_URL = 'https://github.com/dqget/DashVector-Manager/releases'

ATOM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>tag:github.com,2008:Repository/1/v1.1.1</id>
    <link rel="alternate" type="text/html"
          href="https://github.com/dqget/DashVector-Manager/releases/tag/v1.1.1"/>
    <title>Release v1.1.1</title>
    <content type="html">&lt;p&gt;修复说明&lt;/p&gt;</content>
  </entry>
</feed>"""

# GitHub 自 2025 起把 Release 资产 302 到该主机（v1.1.3 客户端即卡在这里）
RELEASE_ASSETS_HOST = 'release-assets.githubusercontent.com'
SUMS_REDIRECT_URL = (
    'https://release-assets.githubusercontent.com/github-production-release-asset/'
    '1341721125/0b5c9ad6-47c0-4b99-978f-93eb52112d5e?sp=r&sv=2018-11-09&sr=b'
    '&spr=https&se=2026-12-16T02%3A15%3A33Z&rscd=attachment%3B+filename%3DSHA256SUMS'
    '&sig=asqQV7mTKSgsfn3lPoQvh4uz4qHAobT%2B%2Fn7HlHYUi%2F')
EXE_REDIRECT_URL = (
    'https://release-assets.githubusercontent.com/github-production-release-asset/'
    '1341721125/66ff868a-157d-47f0-92c4-7e62acf08859?sp=r&sv=2018-11-09&sr=b'
    '&spr=https&rscd=attachment%3B+filename%3DDashVector-Manager.exe'
    '&sig=WJu%2FCRuQfanX2WaCUPL%2B8IJ2qEaEwVYqu7Nl%2F8kYgN8%3D')


class FakeResponse:
    """最小化的 urlopen 响应替身（支持 with / read / headers）"""

    def __init__(self, payload=b'', headers=None):
        self._buffer = io.BytesIO(payload)
        self.headers = headers or {}

    def read(self, size=-1):
        return self._buffer.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def reset_update_module(monkeypatch):
    """每个用例都从干净的状态与缓存开始，避免相互污染"""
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
def client():
    return app_module.app.test_client()


def make_release(assets=None, tag='v1.2.0'):
    return {
        'tag_name': tag,
        'html_url': REPO_URL,
        'body': 'notes',
        'assets': assets or [],
    }


def make_sums(payload, name=EXE_NAME):
    digest = hashlib.sha256(payload).hexdigest()
    return f'{digest}  {name}\n'.encode(), digest


def fake_opener(mapping, calls=None):
    """按 URL 返回 FakeResponse；未登记的 URL 视为测试错误"""
    def _open(url, timeout, headers=None):
        if calls is not None:
            calls.append(url)
        value = mapping[url]
        if isinstance(value, Exception):
            raise value
        return value
    return _open


# ============================================================
#  版本号解析
# ============================================================

@pytest.mark.parametrize('raw,expected', [
    ('v1.2.3', (1, 2, 3)),
    ('1.2', (1, 2, 0)),
    ('v1.2.3-beta.1', (1, 2, 3)),
    ('Release v1.1.1', (0, 1, 1)),   # 旧 atom 误把标题当 tag 时的结果，作为回归基线
    ('', (0, 0, 0)),
])
def test_parse_version(raw, expected):
    assert app_module.parse_version(raw) == expected


def test_app_version_falls_back_to_repo_version_file():
    """仓库内 version.py 必须存在，避免源码运行退回 1.0.0 造成假更新"""
    root = Path(__file__).resolve().parents[1]
    assert (root / 'version.py').is_file()
    assert app_module.parse_version(app_module.APP_VERSION) >= (1, 1, 2)


# ============================================================
#  atom 回退：tag 必须从链接解析，不能用 Release 标题
# ============================================================

def test_atom_tag_comes_from_link_not_title(monkeypatch):
    monkeypatch.setattr(
        app_module, '_open_update_url',
        lambda url, timeout, headers=None: FakeResponse(ATOM_XML.encode('utf-8')))
    release = app_module._fetch_latest_release_from_atom()
    assert release['tag_name'] == 'v1.1.1'
    assert release['body'] == '修复说明'


def test_atom_rejects_unsafe_tag(monkeypatch):
    unsafe = ATOM_XML.replace('/releases/tag/v1.1.1', '/releases/tag/..%2Fevil')
    monkeypatch.setattr(
        app_module, '_open_update_url',
        lambda url, timeout, headers=None: FakeResponse(unsafe.encode('utf-8')))
    with pytest.raises(app_module.UpdateError):
        app_module._fetch_latest_release_from_atom()


def test_fetch_latest_release_falls_back_to_atom_on_403(monkeypatch):
    def _open(url, timeout, headers=None):
        if 'api.github.com' in url:
            raise urllib.error.HTTPError(url, 403, 'rate limited', {}, None)
        return FakeResponse(ATOM_XML.encode('utf-8'))

    monkeypatch.setattr(app_module, '_open_update_url', _open)
    release = app_module.fetch_latest_release()
    assert release['tag_name'] == 'v1.1.1'


# ============================================================
#  下载 URL 校验
# ============================================================

@pytest.mark.parametrize('url', [
    'http://github.com/dqget/DashVector-Manager/releases/download/v1/x.exe',
    'https://evil.example.com/DashVector-Manager.exe',
    'ftp://github.com/dqget/DashVector-Manager/x.exe',
    '',
])
def test_validate_update_url_rejects_untrusted(url):
    with pytest.raises(app_module.UpdateError):
        app_module._validate_update_url(url)


@pytest.mark.parametrize('url', [
    'https://github.com/dqget/DashVector-Manager/releases/download/v1.2.0/x.exe',
    'https://objects.githubusercontent.com/github-production-release-asset/x',
    'https://api.github.com/repos/dqget/DashVector-Manager/releases/latest',
])
def test_validate_update_url_accepts_whitelisted_hosts(url):
    assert app_module._validate_update_url(url) == url


@pytest.mark.parametrize('url', [SUMS_REDIRECT_URL, EXE_REDIRECT_URL])
def test_validate_update_url_accepts_release_assets_host(url):
    """回归：GitHub 现状会把 Release 资产 302 到 release-assets.githubusercontent.com"""
    assert urllib.parse.urlsplit(url).hostname == RELEASE_ASSETS_HOST
    assert app_module._validate_update_url(url) == url


@pytest.mark.parametrize('url', [
    # 同一主机但降级成 http，仍必须拒绝（白名单只补主机，不放宽 scheme）
    SUMS_REDIRECT_URL.replace('https://', 'http://'),
    # 只是把受信主机名拼在钓鱼域名里，不能被前缀匹配骗过
    'https://release-assets.githubusercontent.com.evil.example.com/x.exe',
    'https://sub.release-assets.githubusercontent.com/x.exe',
    'https://evil.example.com/DashVector-Manager.exe',
])
def test_validate_update_url_rejects_untrusted_host_variants(url):
    with pytest.raises(app_module.UpdateError):
        app_module._validate_update_url(url)


def test_validate_update_url_message_contains_host_and_allowlist():
    """报错必须能定位：说明实际主机与允许的主机"""
    url = 'https://unknown.example.com/DashVector-Manager.exe'
    with pytest.raises(app_module.UpdateError) as err:
        app_module._validate_update_url(url)
    message = str(err.value)
    assert 'unknown.example.com' in message
    assert RELEASE_ASSETS_HOST in message


def test_redirect_handler_accepts_release_assets_hop():
    """真实 302 由 handler 逐跳校验：跳到 release-assets 必须放行"""
    handler = app_module._SafeRedirectHandler()
    req = urllib.request.Request(SUMS_URL)
    new_req = handler.redirect_request(req, None, 302, 'Found', {}, SUMS_REDIRECT_URL)
    assert new_req.full_url == SUMS_REDIRECT_URL


def test_redirect_handler_rejects_unknown_host():
    handler = app_module._SafeRedirectHandler()
    req = urllib.request.Request(SUMS_URL)
    with pytest.raises(app_module.UpdateError) as err:
        handler.redirect_request(req, None, 302, 'Found', {},
                                 'https://evil.example.com/SHA256SUMS')
    assert 'evil.example.com' in str(err.value)


def test_redirect_handler_rejects_downgrade_in_middle_of_chain():
    """多跳链：首跳合法不算数，中途任何一跳降级都必须拒绝"""
    handler = app_module._SafeRedirectHandler()
    hop1 = handler.redirect_request(
        urllib.request.Request(SUMS_URL), None, 302, 'Found', {}, SUMS_REDIRECT_URL)
    assert hop1.full_url == SUMS_REDIRECT_URL

    downgraded = SUMS_REDIRECT_URL.replace('https://', 'http://')
    with pytest.raises(app_module.UpdateError) as err:
        handler.redirect_request(hop1, None, 302, 'Found', {}, downgraded)
    assert 'https' in str(err.value)


def test_redirect_handler_rejects_http_downgrade():
    handler = app_module._SafeRedirectHandler()
    req = urllib.request.Request(EXE_URL)
    with pytest.raises(app_module.UpdateError):
        handler.redirect_request(req, None, 302, 'Found', {}, 'http://evil.example.com/x.exe')


# ============================================================
#  下载 + 校验
# ============================================================

def test_download_success_records_checksum(monkeypatch, tmp_path):
    payload = b'MZ' + b'new-binary'
    sums, digest = make_sums(payload)
    release = make_release([
        {'name': EXE_NAME, 'browser_download_url': EXE_URL,
         'size': len(payload), 'digest': 'sha256:' + digest},
        {'name': SUMS_NAME, 'browser_download_url': SUMS_URL},
    ])
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: release)
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path))
    monkeypatch.setattr(app_module, '_open_update_url', fake_opener({
        SUMS_URL: FakeResponse(sums),
        EXE_URL: FakeResponse(payload, {'Content-Length': str(len(payload))}),
    }))

    app_module._download_update_worker()

    assert app_module.UpdateState.status == 'downloaded'
    assert app_module.UpdateState.version == '1.2.0'
    assert app_module.UpdateState.sha256 == digest
    assert app_module.UpdateState.size == len(payload)
    assert (tmp_path / (EXE_NAME + '.new')).read_bytes() == payload
    assert not (tmp_path / (EXE_NAME + '.new.part')).exists()


def test_download_rejects_hash_mismatch(monkeypatch, tmp_path):
    payload = b'MZ' + b'payload'
    sums = ('0' * 64 + f'  {EXE_NAME}\n').encode()
    release = make_release([
        {'name': EXE_NAME, 'browser_download_url': EXE_URL, 'size': len(payload)},
        {'name': SUMS_NAME, 'browser_download_url': SUMS_URL},
    ])
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: release)
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path))
    monkeypatch.setattr(app_module, '_open_update_url', fake_opener({
        SUMS_URL: FakeResponse(sums),
        EXE_URL: FakeResponse(payload, {'Content-Length': str(len(payload))}),
    }))

    app_module._download_update_worker()

    assert app_module.UpdateState.status == 'error'
    assert 'sha256' in (app_module.UpdateState.error or '')
    assert not (tmp_path / (EXE_NAME + '.new')).exists()
    assert not (tmp_path / (EXE_NAME + '.new.part')).exists()


def test_download_refuses_without_checksums(monkeypatch, tmp_path):
    release = make_release([
        {'name': EXE_NAME, 'browser_download_url': EXE_URL, 'size': 10},
    ])
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: release)
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path))
    monkeypatch.setattr(app_module, '_open_update_url', fake_opener({
        SUMS_URL: urllib.error.HTTPError(SUMS_URL, 404, 'not found', {}, None),
    }))

    app_module._download_update_worker()

    assert app_module.UpdateState.status == 'error'
    assert 'SHA256SUMS' in (app_module.UpdateState.error or '')
    assert not (tmp_path / (EXE_NAME + '.new')).exists()


def test_download_rejects_oversized_asset(monkeypatch, tmp_path):
    calls = []
    release = make_release([
        {'name': EXE_NAME, 'browser_download_url': EXE_URL,
         'size': app_module.UPDATE_MAX_BYTES + 1},
        {'name': SUMS_NAME, 'browser_download_url': SUMS_URL},
    ])
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: release)
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path))
    monkeypatch.setattr(app_module, '_open_update_url', fake_opener({}, calls))

    app_module._download_update_worker()

    assert app_module.UpdateState.status == 'error'
    assert calls == []      # 超限时不应该发起任何下载


def test_download_rejects_non_pe_payload(monkeypatch, tmp_path):
    payload = b'NOT-AN-EXE'
    sums, _ = make_sums(payload)
    release = make_release([
        {'name': EXE_NAME, 'browser_download_url': EXE_URL, 'size': len(payload)},
        {'name': SUMS_NAME, 'browser_download_url': SUMS_URL},
    ])
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: release)
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path))
    monkeypatch.setattr(app_module, '_open_update_url', fake_opener({
        SUMS_URL: FakeResponse(sums),
        EXE_URL: FakeResponse(payload, {'Content-Length': str(len(payload))}),
    }))

    app_module._download_update_worker()

    assert app_module.UpdateState.status == 'error'
    assert not (tmp_path / (EXE_NAME + '.new')).exists()


def test_download_survives_release_assets_redirect(monkeypatch, tmp_path):
    """
    回归（用户截图场景）：v1.1.3 取 SHA256SUMS 时被 302 到
    release-assets.githubusercontent.com，旧白名单直接拒掉整个更新。
    这里让假 opener 像真实重定向一样，对每一跳调用生产代码的校验函数。
    """
    payload = b'MZ' + b'new-binary'
    sums, digest = make_sums(payload)
    release = make_release([
        {'name': EXE_NAME, 'browser_download_url': EXE_URL,
         'size': len(payload), 'digest': 'sha256:' + digest},
        {'name': SUMS_NAME, 'browser_download_url': SUMS_URL},
    ])
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: release)
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path))

    def _open(url, timeout, headers=None):
        hops = {SUMS_URL: SUMS_REDIRECT_URL, EXE_URL: EXE_REDIRECT_URL}
        target = hops[url]
        app_module._validate_update_url(target)      # 与 _SafeRedirectHandler 同一处校验
        if url == SUMS_URL:
            return FakeResponse(sums)
        return FakeResponse(payload, {'Content-Length': str(len(payload))})

    monkeypatch.setattr(app_module, '_open_update_url', _open)

    app_module._download_update_worker()

    assert app_module.UpdateState.error is None
    assert app_module.UpdateState.status == 'downloaded'
    assert app_module.UpdateState.sha256 == digest
    assert (tmp_path / (EXE_NAME + '.new')).read_bytes() == payload


def test_download_reports_checksum_asset_name_mismatch(monkeypatch, tmp_path):
    """SHA256SUMS 名不精确时，报错要写出期望名与实际资产名"""
    release = make_release([
        {'name': EXE_NAME, 'browser_download_url': EXE_URL, 'size': 10},
        {'name': 'SHA256SUMS.txt', 'browser_download_url': SUMS_URL + '.txt'},
    ])
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: release)
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path))
    monkeypatch.setattr(app_module, '_open_update_url', fake_opener({}))

    app_module._download_update_worker()

    error = app_module.UpdateState.error or ''
    assert app_module.UpdateState.status == 'error'
    assert '获取 SHA256SUMS 校验清单失败' in error    # 失败步骤
    assert 'SHA256SUMS.txt' in error                 # 实际资产名
    assert EXE_NAME in error                         # 实际资产名
    assert not (tmp_path / (EXE_NAME + '.new')).exists()


def test_download_error_identifies_failing_step_and_url(monkeypatch, tmp_path):
    """取清单这一步失败时，报错要带上步骤与请求地址"""
    release = make_release([
        {'name': EXE_NAME, 'browser_download_url': EXE_URL, 'size': 10},
        {'name': SUMS_NAME, 'browser_download_url': SUMS_URL},
    ])
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: release)
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path))
    monkeypatch.setattr(app_module, '_open_update_url', fake_opener({
        SUMS_URL: urllib.error.HTTPError(SUMS_URL, 404, 'not found', {}, None),
    }))

    app_module._download_update_worker()

    error = app_module.UpdateState.error or ''
    assert error.startswith('获取 SHA256SUMS 校验清单失败')
    assert SUMS_URL in error


def test_download_accepts_checksums_hosted_on_release_assets(monkeypatch, tmp_path):
    """API 直接给出 release-assets 直链时（不再 302），也要能取到清单"""
    payload = b'MZ' + b'new-binary'
    sums, digest = make_sums(payload)
    release = make_release([
        {'name': EXE_NAME, 'browser_download_url': EXE_URL, 'size': len(payload)},
        {'name': SUMS_NAME, 'browser_download_url': SUMS_REDIRECT_URL},
    ])
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: release)
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path))
    monkeypatch.setattr(app_module, '_open_update_url', fake_opener({
        SUMS_REDIRECT_URL: FakeResponse(sums),
        EXE_URL: FakeResponse(payload, {'Content-Length': str(len(payload))}),
    }))

    app_module._download_update_worker()

    assert app_module.UpdateState.error is None
    assert app_module.UpdateState.sha256 == digest

# ============================================================
#  apply：状态机、复验、失败回滚
# ============================================================

@pytest.fixture
def fake_exe(tmp_path, monkeypatch):
    """伪造 exe 路径与 frozen 环境，返回 (exe_path, new_payload)"""
    exe = tmp_path / EXE_NAME
    exe.write_bytes(b'MZ-old-version')
    monkeypatch.setattr(app_module, '_is_frozen_windows', lambda: True)
    monkeypatch.setattr(app_module, '_current_exe_path', lambda: str(exe))
    return exe


def mark_downloaded(payload, version='1.2.0'):
    app_module.UpdateState.status = 'downloaded'
    app_module.UpdateState.version = version
    app_module.UpdateState.sha256 = hashlib.sha256(payload).hexdigest()
    app_module.UpdateState.size = len(payload)


def test_apply_rejects_non_frozen(client, monkeypatch):
    monkeypatch.setattr(app_module, '_is_frozen_windows', lambda: False)
    resp = client.post('/api/apply_update', headers=CLIENT_HEADERS)
    assert resp.status_code == 400
    assert '不支持自动更新' in resp.get_json()['error']


def test_apply_requires_downloaded_state(client, fake_exe):
    resp = client.post('/api/apply_update', headers=CLIENT_HEADERS)
    assert resp.status_code == 400
    assert '没有已下载完成' in resp.get_json()['error']




def test_apply_rejects_tampered_package(client, fake_exe):
    new_exe = Path(str(fake_exe) + '.new')
    new_exe.write_bytes(b'MZ-tampered')
    mark_downloaded(b'MZ-expected')     # 记录的是另一份内容的哈希

    resp = client.post('/api/apply_update', headers=CLIENT_HEADERS)

    assert resp.status_code == 400
    assert not new_exe.exists()          # 校验失败的包必须删除
    assert fake_exe.read_bytes() == b'MZ-old-version'


def test_apply_rolls_back_when_second_rename_fails(client, fake_exe, monkeypatch):
    payload = b'MZ-new-version'
    new_exe = Path(str(fake_exe) + '.new')
    new_exe.write_bytes(payload)
    mark_downloaded(payload)

    real_rename = app_module.os.rename

    def flaky_rename(src, dst):
        if str(src).endswith('.new'):
            raise OSError('file is locked')
        return real_rename(src, dst)

    monkeypatch.setattr(app_module.os, 'rename', flaky_rename)

    resp = client.post('/api/apply_update', headers=CLIENT_HEADERS)

    assert resp.status_code == 500
    assert app_module.UpdateState.status == 'error'
    # 回滚：原 exe 仍在原位，备份已被还原，没有留下半截安装
    assert fake_exe.read_bytes() == b'MZ-old-version'
    assert not Path(str(fake_exe) + '.old').exists()
    assert new_exe.read_bytes() == payload


def test_apply_success_replaces_exe_and_schedules_restart(client, fake_exe, monkeypatch):
    payload = b'MZ-new-version'
    Path(str(fake_exe) + '.new').write_bytes(payload)
    mark_downloaded(payload, version='9.9.9')
    restarted = []
    monkeypatch.setattr(app_module, '_schedule_restart', lambda exe: restarted.append(exe))

    resp = client.post('/api/apply_update', headers=CLIENT_HEADERS)

    assert resp.status_code == 200
    assert resp.get_json()['version'] == '9.9.9'
    assert fake_exe.read_bytes() == payload
    assert Path(str(fake_exe) + '.old').read_bytes() == b'MZ-old-version'
    assert restarted == [str(fake_exe)]
    assert app_module.UpdateState.status == 'applying'


def test_apply_is_not_reentrant(client, fake_exe, monkeypatch):
    payload = b'MZ-new-version'
    Path(str(fake_exe) + '.new').write_bytes(payload)
    mark_downloaded(payload)
    monkeypatch.setattr(app_module, '_schedule_restart', lambda exe: None)

    assert client.post('/api/apply_update', headers=CLIENT_HEADERS).status_code == 200
    second = client.post('/api/apply_update', headers=CLIENT_HEADERS)

    assert second.status_code == 400


# ============================================================
#  启动清理：.old 必须保留到健康启动之后
# ============================================================

@pytest.fixture
def cleanup_env(tmp_path, monkeypatch):
    exe = tmp_path / EXE_NAME
    exe.write_bytes(b'MZ-current')
    monkeypatch.setattr(app_module, '_is_frozen_windows', lambda: True)
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path))
    monkeypatch.setattr(app_module, '_current_exe_path', lambda: str(exe))
    for suffix in ('.old', '.new', '.new.part'):
        (tmp_path / (EXE_NAME + suffix)).write_bytes(b'x')
    return tmp_path, exe


def test_cleanup_startup_keeps_old_backup(cleanup_env):
    tmp_path, _ = cleanup_env
    app_module.cleanup_update_files()
    assert (tmp_path / (EXE_NAME + '.old')).exists()
    assert not (tmp_path / (EXE_NAME + '.new')).exists()
    assert not (tmp_path / (EXE_NAME + '.new.part')).exists()


def test_cleanup_final_removes_old_after_healthy_start(cleanup_env):
    tmp_path, _ = cleanup_env
    app_module.cleanup_update_files(final=True)
    assert not (tmp_path / (EXE_NAME + '.old')).exists()


def test_cleanup_final_keeps_old_when_exe_missing(cleanup_env, monkeypatch):
    tmp_path, exe = cleanup_env
    monkeypatch.setattr(app_module, '_current_exe_path', lambda: str(tmp_path / 'missing.exe'))
    app_module.cleanup_update_files(final=True)
    assert (tmp_path / (EXE_NAME + '.old')).exists()


def test_cleanup_is_noop_outside_frozen_windows(cleanup_env, monkeypatch):
    tmp_path, _ = cleanup_env
    monkeypatch.setattr(app_module, '_is_frozen_windows', lambda: False)
    app_module.cleanup_update_files(final=True)
    assert (tmp_path / (EXE_NAME + '.old')).exists()


# ============================================================
#  本地请求校验 / open_url 白名单
# ============================================================

@pytest.mark.parametrize('path', ['/api/download_update', '/api/apply_update'])
def test_state_changing_endpoints_require_client_header(client, path):
    assert client.post(path).status_code == 403


def test_cross_origin_request_is_rejected(client):
    resp = client.post('/api/open_url', json={'url': REPO_URL},
                       headers={**CLIENT_HEADERS, 'Origin': 'https://evil.example.com'})
    assert resp.status_code == 403


def test_cross_site_referer_is_rejected(client):
    resp = client.post('/api/open_url', json={'url': REPO_URL},
                       headers={**CLIENT_HEADERS, 'Referer': 'https://evil.example.com/page'})
    assert resp.status_code == 403


@pytest.mark.parametrize('url', [
    'file:///etc/passwd',
    'javascript:alert(1)',
    'https://evil.example.com/phish',
    'https://github.com/other/repo',
    '',
])
def test_open_url_rejects_non_repo_links(client, url):
    resp = client.post('/api/open_url', json={'url': url}, headers=CLIENT_HEADERS)
    assert resp.status_code == 400


def test_open_url_opens_repo_link(client, monkeypatch):
    opened = []
    monkeypatch.setattr(app_module.webbrowser, 'open', lambda url: opened.append(url))
    resp = client.post('/api/open_url', json={'url': REPO_URL + '/tag/v1.2.0'},
                       headers={**CLIENT_HEADERS, 'Origin': 'http://localhost:3000'})
    assert resp.status_code == 200
    assert opened == [REPO_URL + '/tag/v1.2.0']


def test_cors_allows_custom_client_header_for_local_origin(client):
    resp = client.options('/api/open_url', headers={
        'Origin': 'http://localhost:3000',
        'Access-Control-Request-Method': 'POST',
        'Access-Control-Request-Headers': 'x-dvm-client',
    })
    assert app_module.UPDATE_CLIENT_HEADER in resp.headers['Access-Control-Allow-Headers']


# ============================================================
#  检查更新接口
# ============================================================

def test_check_update_reports_available_version(client, monkeypatch):
    monkeypatch.setattr(app_module, 'APP_VERSION', '1.1.0')
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: make_release(tag='v1.2.0'))
    monkeypatch.setattr(app_module, 'can_auto_update', lambda: False)

    data = client.get('/api/check_update').get_json()

    assert data['latest_version'] == '1.2.0'
    assert data['has_update'] is True
    assert data['can_auto_update'] is False


def test_check_update_no_update_when_same_version(client, monkeypatch):
    monkeypatch.setattr(app_module, 'APP_VERSION', '1.2.0')
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: make_release(tag='v1.2.0'))

    data = client.get('/api/check_update').get_json()

    assert data['has_update'] is False


def test_check_update_rejects_invalid_tag(client, monkeypatch):
    monkeypatch.setattr(app_module, 'fetch_latest_release',
                        lambda: make_release(tag='Release v1.1.1'))
    resp = client.get('/api/check_update')
    assert resp.status_code == 502


def test_version_route_returns_app_version(client):
    assert client.get('/api/version').get_json()['version'] == app_module.APP_VERSION


# ============================================================
#  浮窗所需字段：auto_update_reason / asset_size / 下载字节数
# ============================================================

def test_check_update_reports_reason_and_asset_size(client, monkeypatch):
    monkeypatch.setattr(app_module, 'APP_VERSION', '1.1.0')
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: make_release([
        {'name': EXE_NAME, 'browser_download_url': EXE_URL, 'size': 123456},
        {'name': SUMS_NAME, 'browser_download_url': SUMS_URL},
    ], tag='v1.2.0'))
    monkeypatch.setattr(app_module, 'can_auto_update', lambda: True)

    data = client.get('/api/check_update').get_json()

    assert data['auto_update_reason'] is None
    assert data['asset_size'] == 123456


def test_check_update_reason_present_when_auto_update_unavailable(client, monkeypatch):
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: make_release(tag='v1.2.0'))
    monkeypatch.setattr(app_module, 'can_auto_update', lambda: False)
    monkeypatch.setattr(app_module, 'auto_update_block_reason', lambda: 'macos_manual')

    data = client.get('/api/check_update').get_json()

    assert data['can_auto_update'] is False
    assert data['auto_update_reason'] == 'macos_manual'


def test_check_update_asset_size_is_zero_without_assets(client, monkeypatch):
    """atom 回退不带资产列表时，asset_size 必须稳定返回 0 而不是缺字段"""
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: make_release(tag='v1.2.0'))

    data = client.get('/api/check_update').get_json()

    assert data['asset_size'] == 0


@pytest.mark.parametrize('system,reason', [
    ('darwin', 'macos_manual'),
    ('linux', 'unsupported_platform'),
])
def test_auto_update_block_reason_by_platform(monkeypatch, system, reason):
    monkeypatch.setattr(app_module.sys, 'platform', system)
    assert app_module.auto_update_block_reason() == reason


def test_auto_update_block_reason_source_run(monkeypatch, tmp_path):
    monkeypatch.setattr(app_module.sys, 'platform', 'win32')
    monkeypatch.setattr(app_module.sys, 'frozen', False, raising=False)
    assert app_module.auto_update_block_reason() == 'source_run'


def test_auto_update_block_reason_writable_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(app_module.sys, 'platform', 'win32')
    monkeypatch.setattr(app_module.sys, 'frozen', True, raising=False)
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path))
    assert app_module.auto_update_block_reason() is None


def test_auto_update_block_reason_readonly_dir(monkeypatch):
    def _fail(*args, **kwargs):
        raise OSError('read-only file system')

    monkeypatch.setattr(app_module.sys, 'platform', 'win32')
    monkeypatch.setattr(app_module.sys, 'frozen', True, raising=False)
    monkeypatch.setattr(app_module.tempfile, 'mkstemp', _fail)
    assert app_module.auto_update_block_reason() == 'readonly_dir'


def test_download_progress_exposes_byte_counts(client):
    app_module._set_update_state(
        status='downloading', progress=42.5,
        downloaded_bytes=870400, total_bytes=2048000, error=None)

    data = client.get('/api/download_progress').get_json()

    assert data['downloaded_bytes'] == 870400
    assert data['total_bytes'] == 2048000


def test_download_progress_unknown_total_reports_bytes(monkeypatch, tmp_path):
    """progress=-1（无 Content-Length）时仍要上报已下载字节数"""
    payload = b'MZ' + b'x' * 4096
    sums, _ = make_sums(payload)
    release = make_release([
        {'name': EXE_NAME, 'browser_download_url': EXE_URL, 'size': 0},
        {'name': SUMS_NAME, 'browser_download_url': SUMS_URL},
    ])
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: release)
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path))
    monkeypatch.setattr(app_module, '_open_update_url', fake_opener({
        SUMS_URL: FakeResponse(sums),
        EXE_URL: FakeResponse(payload),      # 没有 Content-Length
    }))

    snapshots = []
    real_setter = app_module._set_update_state

    def spy(**fields):
        real_setter(**fields)
        if 'progress' in fields:
            snapshots.append((fields.get('progress'),
                              fields.get('downloaded_bytes'),
                              fields.get('total_bytes')))

    monkeypatch.setattr(app_module, '_set_update_state', spy)

    app_module._download_update_worker()

    assert app_module.UpdateState.status == 'downloaded'
    assert app_module.UpdateState.downloaded_bytes == len(payload)
    assert (-1, len(payload), 0) in snapshots
    assert (100, len(payload), len(payload)) in snapshots   # 收尾时同样带字节数


def test_download_reports_byte_counts_with_known_total(monkeypatch, tmp_path):
    payload = b'MZ' + b'x' * 2048
    sums, _ = make_sums(payload)
    release = make_release([
        {'name': EXE_NAME, 'browser_download_url': EXE_URL, 'size': len(payload)},
        {'name': SUMS_NAME, 'browser_download_url': SUMS_URL},
    ])
    monkeypatch.setattr(app_module, 'fetch_latest_release', lambda: release)
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path))
    monkeypatch.setattr(app_module, '_open_update_url', fake_opener({
        SUMS_URL: FakeResponse(sums),
        EXE_URL: FakeResponse(payload, {'Content-Length': str(len(payload))}),
    }))

    snapshots = []
    real_setter = app_module._set_update_state

    def spy(**fields):
        real_setter(**fields)
        if 'progress' in fields:
            snapshots.append((fields.get('progress'),
                              fields.get('downloaded_bytes'),
                              fields.get('total_bytes')))

    monkeypatch.setattr(app_module, '_set_update_state', spy)

    app_module._download_update_worker()

    assert (100.0, len(payload), len(payload)) in snapshots
    assert app_module.UpdateState.total_bytes == len(payload)
