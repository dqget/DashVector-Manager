# -*- coding: utf-8 -*-
"""v1.4 配置与备份可见：config/info、open_dir、备份汇总与单条删除、导出可追溯。"""

import copy
import importlib.util
import io
import json
import os
import sys
import zipfile
from pathlib import Path

import pytest
from flask.testing import FlaskClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402

LOCAL_HEADERS = {'X-DVM-Client': '1'}
LOCAL_ORIGIN = 'http://127.0.0.1:8899'
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def isolated_config(monkeypatch, tmp_path):
    """隔离配置目录、应用目录与进程级迁移状态。"""
    monkeypatch.delenv(app_module.CONFIG_DIR_ENV, raising=False)
    monkeypatch.setattr(app_module, 'CONFIG_DIR_OVERRIDE', str(tmp_path / 'config'))
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path / 'app-root'))
    monkeypatch.setattr(app_module, 'MIGRATION_STATE', {
        'checked': False,
        'at': None,
        'legacy_dir': None,
        'target_dir': None,
        'portable_skipped': False,
        'items': [],
        'error': None,
    })
    yield tmp_path


@pytest.fixture
def client():
    return app_module.app.test_client()


@pytest.fixture
def local_client():
    class LocalTestClient(FlaskClient):
        def open(self, *args, **kwargs):
            headers = dict(kwargs.pop('headers', None) or {})
            headers.setdefault('X-DVM-Client', '1')
            kwargs['headers'] = headers
            return super().open(*args, **kwargs)

    return LocalTestClient(app_module.app)


def config_info(client):
    resp = client.get('/api/config/info')
    assert resp.status_code == 200
    return resp.get_json()


def platform_directory(monkeypatch, tmp_path, system):
    if system == 'Windows':
        appdata = tmp_path / 'Roaming'
        monkeypatch.setenv('APPDATA', str(appdata))
        return str(appdata / 'DashVector-Manager')
    if system == 'Darwin':
        home = tmp_path / 'home'
        monkeypatch.setenv('HOME', str(home))
        monkeypatch.setenv('USERPROFILE', str(home))
        return os.path.join(str(home), 'Library', 'Application Support', 'DashVector-Manager')
    xdg = tmp_path / 'xdg'
    monkeypatch.setenv('XDG_CONFIG_HOME', str(xdg))
    return str(xdg / 'dashvector-manager')


# ============================================================
#  AC-R2 配置信息
# ============================================================

@pytest.mark.parametrize('system', ['Windows', 'Darwin', 'Linux'])
def test_config_info_directory_and_platform_match(
    monkeypatch, tmp_path, client, system
):
    monkeypatch.setattr(app_module, 'CONFIG_DIR_OVERRIDE', None)
    monkeypatch.setattr(app_module.platform, 'system', lambda: system)
    expected = platform_directory(monkeypatch, tmp_path, system)

    data = config_info(client)

    assert data['directory'] == app_module.get_config_dir() == expected
    assert data['platform'] == system


def test_source_env(monkeypatch, tmp_path, client):
    monkeypatch.setattr(app_module, 'CONFIG_DIR_OVERRIDE', None)
    custom = tmp_path / 'usb-config'
    monkeypatch.setenv(app_module.CONFIG_DIR_ENV, str(custom))

    data = config_info(client)

    assert data['source'] == 'env'
    assert data['source_label'] == '环境变量 DVM_CONFIG_DIR'
    assert data['directory'] == str(custom)
    assert data['env'] == {
        'name': app_module.CONFIG_DIR_ENV, 'set': True, 'value': str(custom),
    }


def test_source_portable(monkeypatch, tmp_path, client):
    monkeypatch.setattr(app_module, 'CONFIG_DIR_OVERRIDE', None)
    base = tmp_path / 'portable-app'
    base.mkdir()
    (base / app_module.PORTABLE_FLAG_NAME).write_text('', encoding='utf-8')
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(base))

    data = config_info(client)

    assert data['source'] == 'portable'
    assert data['portable']['exists'] is True
    assert data['portable']['effective'] is True
    assert data['portable']['shadowed_by'] is None
    assert data['directory'] == str(base)


def test_env_shadows_portable_flag(monkeypatch, tmp_path, client):
    monkeypatch.setattr(app_module, 'CONFIG_DIR_OVERRIDE', None)
    base = tmp_path / 'portable-app'
    base.mkdir()
    (base / app_module.PORTABLE_FLAG_NAME).write_text('', encoding='utf-8')
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(base))
    custom = tmp_path / 'env-config'
    monkeypatch.setenv(app_module.CONFIG_DIR_ENV, str(custom))

    data = config_info(client)

    assert data['source'] == 'env'
    assert data['portable']['exists'] is True
    assert data['portable']['effective'] is False
    assert data['portable']['shadowed_by'] == 'env'
    assert data['directory'] == str(custom)


def test_source_platform_when_no_override(monkeypatch, client):
    monkeypatch.setattr(app_module, 'CONFIG_DIR_OVERRIDE', None)

    data = config_info(client)

    assert data['source'] == 'platform'
    assert data['source_label'] == '系统默认目录'
    assert data['portable']['exists'] is False


def test_empty_config_directory(client, tmp_path):
    data = config_info(client)

    assert data['directory'] == str(tmp_path / 'config')
    assert data['directory_exists'] is False
    assert data['writable'] is False
    assert [item['name'] for item in data['files']] == [
        'connections.json', 'embeddings.json',
    ]
    assert all(item['exists'] is False for item in data['files'])
    assert all(item['size'] is None for item in data['files'])
    assert data['backups']['count'] == 0
    assert data['backups']['total_size'] == 0
    assert data['backups']['exists'] is False


def test_file_size_and_backup_summary(client, tmp_path):
    config_dir = tmp_path / 'config'
    config_dir.mkdir()
    app_module.write_json_config(
        config_dir / 'connections.json',
        [{'name': 'c1', 'api_key': 'sk-secret'}],
    )
    first = app_module.write_delete_backup(
        'c1', [{'id': 'a', 'vector': [1.0], 'fields': {}}]
    )
    second = app_module.write_delete_backup(
        'c1', [
            {'id': 'b', 'vector': [1.0], 'fields': {}},
            {'id': 'c', 'vector': [2.0], 'fields': {}},
        ]
    )

    data = config_info(client)

    assert data['files'][0]['size'] == os.path.getsize(config_dir / 'connections.json')
    assert data['files'][0]['exists'] is True
    assert data['files'][0]['readable'] is True
    assert data['backups']['count'] == 2
    expected_total = sum(
        os.path.getsize(config_dir / 'backups' / meta['filename'])
        for meta in (first, second)
    )
    assert data['backups']['total_size'] == expected_total
    assert data['backups']['unknown_size_count'] == 0
    assert data['backups']['latest_created_at']


def test_unknown_backup_size_is_excluded_not_zero(monkeypatch, client, tmp_path):
    config_dir = tmp_path / 'config'
    config_dir.mkdir()
    first = app_module.write_delete_backup(
        'c1', [{'id': 'a', 'vector': [1.0], 'fields': {}}]
    )
    second = app_module.write_delete_backup(
        'c1', [{'id': 'b', 'vector': [1.0], 'fields': {}}]
    )
    blocked = second['filename']
    expected_total = os.path.getsize(config_dir / 'backups' / first['filename'])
    real_getsize = os.path.getsize

    def fake_getsize(path):
        if os.path.basename(str(path)) == blocked:
            raise OSError('stat failed')
        return real_getsize(path)

    monkeypatch.setattr(app_module.os.path, 'getsize', fake_getsize)

    data = config_info(client)

    assert data['backups']['count'] == 2
    assert data['backups']['unknown_size_count'] >= 1
    assert data['backups']['total_size'] == expected_total


def test_migration_state_unchecked_then_checked(monkeypatch, client, tmp_path):
    data = config_info(client)
    assert data['migration']['checked'] is False
    assert data['migration']['items'] == []

    app_root = tmp_path / 'app-root'
    app_root.mkdir()
    (app_root / 'connections.json').write_text(
        json.dumps([{'name': 'legacy', 'api_key': 'k'}]), encoding='utf-8'
    )

    app_module.init_config_storage()
    data = config_info(client)

    assert data['migration']['checked'] is True
    assert data['migration']['items'][0]['file'] == 'connections.json'
    assert data['migration']['items'][0]['action'] == 'copied'
    assert {item['action'] for item in data['migration']['items']} <= {
        'copied', 'kept_new',
    }
    assert (tmp_path / 'config' / 'connections.json').exists()


def test_config_info_never_returns_file_contents(client, tmp_path):
    config_dir = tmp_path / 'config'
    config_dir.mkdir()
    app_module.write_json_config(
        config_dir / 'connections.json',
        [{'name': 'c1', 'api_key': 'sk-super-secret-value'}],
    )

    resp = client.get('/api/config/info')
    text = resp.get_data(as_text=True)

    assert resp.status_code == 200
    assert 'sk-super-secret-value' not in text
    assert 'api_key' not in text


# ============================================================
#  AC-R3 打开目录
# ============================================================

def test_open_dir_rejects_missing_client_header(client):
    resp = client.post(
        '/api/config/open_dir', json={'target': 'config'}, headers={'Origin': LOCAL_ORIGIN}
    )

    assert resp.status_code == 403
    assert '非本地来源' in resp.get_json()['error']


def test_open_dir_rejects_unknown_target(local_client):
    resp = local_client.post('/api/config/open_dir', json={'target': 'unknown'})

    assert resp.status_code == 400
    assert '不支持的目录类型' in resp.get_json()['error']


def test_open_dir_rejects_missing_config_directory(local_client, tmp_path):
    resp = local_client.post('/api/config/open_dir', json={'target': 'config'})

    assert resp.status_code == 400
    assert str(tmp_path / 'config') in resp.get_json()['error']


@pytest.mark.parametrize('target,path_kind', [
    ('config', 'config'),
    ('backups', 'backups'),
    ('app', 'app-root'),
])
def test_open_dir_calls_launcher_with_resolved_path(
    monkeypatch, local_client, tmp_path, target, path_kind
):
    calls = []
    monkeypatch.setattr(app_module, '_launch_directory', lambda path: calls.append(path))
    config_dir = tmp_path / 'config'
    (config_dir / 'backups').mkdir(parents=True)
    expected = {
        'config': str(config_dir),
        'backups': str(config_dir / 'backups'),
        'app-root': str(tmp_path / 'app-root'),
    }[path_kind]

    resp = local_client.post('/api/config/open_dir', json={'target': target})

    assert resp.status_code == 200
    assert resp.get_json() == {'ok': True, 'target': target, 'directory': expected}
    assert calls == [expected]


def test_open_dir_launcher_failure_reports_path(monkeypatch, local_client, tmp_path):
    config_dir = tmp_path / 'config'
    config_dir.mkdir()

    def boom(path):
        raise FileNotFoundError('xdg-open not found')

    monkeypatch.setattr(app_module, '_launch_directory', boom)

    resp = local_client.post('/api/config/open_dir', json={'target': 'config'})

    assert resp.status_code == 500
    error = resp.get_json()['error']
    assert '无法打开目录' in error
    assert str(config_dir) in error


# ============================================================
#  AC-R4/R5 备份汇总与单条删除
# ============================================================

def make_backup(docs=None, collection='c1'):
    return app_module.write_delete_backup(
        collection,
        docs or [{'id': 'a', 'vector': [1.0], 'fields': {}}],
    )


def test_backups_endpoint_includes_summary(client, tmp_path):
    make_backup()
    make_backup([{'id': 'b', 'vector': [1.0], 'fields': {}}])

    data = client.get('/api/backups').get_json()
    summary = data['summary']

    assert summary['count'] == len(data['backups']) == 2
    assert summary['total_size'] == sum(item['size'] for item in data['backups'])
    assert summary['unknown_size_count'] == 0
    assert summary['latest_created_at'] == max(
        item['created_at'] for item in data['backups']
    )
    assert data['directory'] == str(tmp_path / 'config' / 'backups')


def test_delete_backup_removes_main_and_meta(local_client, tmp_path):
    meta = make_backup([
        {'id': 'a', 'vector': [1.0], 'fields': {}},
        {'id': 'b', 'vector': [2.0], 'fields': {}},
    ])
    path = tmp_path / 'config' / 'backups' / meta['filename']
    meta_path = path.with_suffix('.json')
    freed = os.path.getsize(path)

    resp = local_client.delete(f'/api/backups/{meta["filename"]}')

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['deleted'] == meta['filename']
    assert data['freed_bytes'] == freed
    assert data['remaining'] == 0
    assert data['total_size'] == 0
    assert data['meta_removed'] is True
    assert not path.exists()
    assert not meta_path.exists()


def test_delete_backup_twice_returns_not_found(local_client):
    meta = make_backup()
    assert local_client.delete(f'/api/backups/{meta["filename"]}').status_code == 200

    resp = local_client.delete(f'/api/backups/{meta["filename"]}')

    assert resp.status_code == 400
    assert '备份文件不存在' in resp.get_json()['error']


@pytest.mark.parametrize('filename', [
    'not-a-backup.jsonl',
    '..%2Fconnections.json',
    'dv-backup-c1.jsonl.bak',
])
def test_delete_backup_rejects_illegal_filename(local_client, filename):
    meta = make_backup()

    resp = local_client.delete(f'/api/backups/{filename}')

    assert resp.status_code == 400
    assert '备份文件名不合法' in resp.get_json()['error']
    # 目录内其他文件不受影响
    assert (Path(app_module.get_backups_dir()) / meta['filename']).exists()


def test_delete_backup_requires_local_client(client):
    meta = make_backup()

    resp = client.delete(f'/api/backups/{meta["filename"]}')

    assert resp.status_code == 403


def test_delete_backup_meta_failure_still_deletes_main(
    monkeypatch, local_client, tmp_path
):
    meta = make_backup()
    path = tmp_path / 'config' / 'backups' / meta['filename']
    meta_path = path.with_suffix('.json')
    real_remove = os.remove

    def fake_remove(target):
        if str(target).endswith('.json'):
            raise OSError('meta locked')
        return real_remove(target)

    monkeypatch.setattr(app_module.os, 'remove', fake_remove)

    resp = local_client.delete(f'/api/backups/{meta["filename"]}')

    assert resp.status_code == 200
    assert resp.get_json()['meta_removed'] is False
    assert not path.exists()
    assert meta_path.exists()


# ============================================================
#  AC-R8 导出 meta.json 可追溯
# ============================================================

class FakeCollection:
    def __init__(self, docs):
        self.docs = docs

    def fetch(self, ids):
        wanted = list(ids)
        return [copy.deepcopy(doc) for doc in self.docs if doc['id'] in wanted]


class FakeClient:
    def __init__(self, docs):
        self.collection = FakeCollection(docs)

    def get(self, name):
        return self.collection


def read_export(resp):
    archive = zipfile.ZipFile(io.BytesIO(resp.data))
    meta = json.loads(archive.read('meta.json').decode('utf-8'))
    lines = archive.read('docs.jsonl').decode('utf-8').splitlines()
    return meta, [json.loads(line) for line in lines if line.strip()]


def test_by_ids_export_meta_records_source_and_not_found(monkeypatch, local_client):
    docs = [
        {'id': 'doc-0', 'vector': [1.0, 2.0], 'fields': {'k': 'v0'}},
        {'id': 'doc-1', 'vector': [3.0, 4.0], 'fields': {'k': 'v1'}},
    ]
    monkeypatch.setattr(app_module.ConnectionState, 'client', FakeClient(docs))

    by_ids = local_client.post(
        '/api/collections/c1/docs/by_ids',
        json={'ids': ['doc-0', 'ghost', 'doc-1'], 'include_vector': True},
    )
    assert by_ids.status_code == 200
    view = by_ids.get_json()
    assert view['not_found'] == ['ghost']

    resp = local_client.post(
        '/api/collections/c1/docs/export',
        json={
            'docs': view['found'],
            'meta': view,
            'include_vector': True,
            'format': 'jsonl',
            'source': 'documents',
        },
    )

    assert resp.status_code == 200
    meta, rows = read_export(resp)
    assert meta['source'] == 'documents'
    assert meta['requested_count'] == 3
    assert meta['not_found'] == ['ghost']
    assert meta['not_found_count'] == 1
    assert meta['row_count'] == len(rows) == 2
    assert [row['id'] for row in rows] == ['doc-0', 'doc-1']
    assert 'ghost' not in [row['id'] for row in rows]


def test_sampled_export_keeps_existing_fields_and_empty_trace(local_client):
    docs = [{'id': 'a', 'vector': [1.0], 'fields': {'k': 'v'}}]

    resp = local_client.post(
        '/api/collections/c1/docs/export',
        json={
            'docs': docs,
            'meta': {
                'collection': 'c1', 'topk': 1, 'seed': 7, 'filter': None,
                'sampled': True, 'method': 'random_vector_topk', 'source': 'search',
            },
            'format': 'jsonl',
        },
    )

    assert resp.status_code == 200
    meta, rows = read_export(resp)
    assert meta['source'] == 'search'
    assert meta['requested_count'] == 0
    assert meta['not_found'] == []
    assert meta['not_found_count'] == 0
    assert meta['topk'] == 1 and meta['seed'] == 7
    assert meta['sampled'] is True
    assert meta['method'] == 'random_vector_topk'
    assert len(rows) == 1


def test_export_without_source_sets_null(local_client):
    resp = local_client.post(
        '/api/collections/c1/docs/export',
        json={'docs': [{'id': 'a', 'fields': {}}], 'meta': {'source': 'bogus'}},
    )

    assert resp.status_code == 200
    meta, _ = read_export(resp)
    assert meta['source'] is None


# ============================================================
#  前端静态断言
# ============================================================

def test_frontend_by_id_limit_and_copy_affordance():
    html = (ROOT / 'templates' / 'index.html').read_text(encoding='utf-8')

    assert '单次最多 200 个 ID，重复自动去重' in html
    assert '单次最多取回 200 个 ID，当前' in html
    assert '复制未找到的 ID' in html


def test_settings_component_has_data_pane_contract():
    js = (ROOT / 'static' / 'components' / 'settings' / 'settings.js').read_text(
        encoding='utf-8'
    )

    for token in [
        '数据与配置', 'data-tab="data"', '打开目录', '打开备份目录',
        '本次启动未执行迁移检查',
    ]:
        assert token in js


def test_write_routes_include_new_endpoints():
    path = ROOT / 'tests' / 'test_boundary_v131.py'
    spec = importlib.util.spec_from_file_location('boundary_v131_module', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert len(module.WRITE_ROUTES) == 26
    assert ('POST', '/api/config/open_dir', {'target': 'config'}) in module.WRITE_ROUTES
    assert ('DELETE', '/api/backups/demo.jsonl', None) in module.WRITE_ROUTES
