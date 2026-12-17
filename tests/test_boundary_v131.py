# -*- coding: utf-8 -*-
"""v1.3.1 操作边界：写接口本地校验、连接同名确认、恢复预检、集合删除影响面。"""

import copy
import sys
from pathlib import Path

import pytest
from flask.testing import FlaskClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402

LOCAL_HEADERS = {'X-DVM-Client': '1'}
LOCAL_ORIGIN = 'http://127.0.0.1:8899'
TEMPLATE_PATH = Path(__file__).resolve().parents[1] / 'templates' / 'index.html'


# ============================================================
#  写接口统一要求 X-DVM-Client
# ============================================================

# (method, path, payload)：覆盖本轮新增校验的全部非 GET 路由
WRITE_ROUTES = [
    ('POST', '/api/connections', {'name': 'c1'}),
    ('DELETE', '/api/connections/demo', None),
    ('POST', '/api/connections/test', {}),
    ('POST', '/api/embeddings', {}),
    ('DELETE', '/api/embeddings/demo', None),
    ('POST', '/api/embeddings/test', {}),
    ('POST', '/api/embeddings/demo/embed', {'text': 'x'}),
    ('POST', '/api/connect', {}),
    ('POST', '/api/disconnect', None),
    ('POST', '/api/filter/build', {'conditions': []}),
    ('POST', '/api/collections', {'name': 'c1', 'dimension': 4}),
    ('DELETE', '/api/collections/c1', None),
    ('POST', '/api/collections/c1/docs', {'docs': []}),
    ('POST', '/api/collections/c1/docs/by_ids', {'ids': ['a']}),
    ('POST', '/api/collections/c1/docs/export', {'docs': []}),
    ('POST', '/api/collections/c1/query', {'vector': [0.1, 0.2]}),
    ('DELETE', '/api/collections/c1/docs', {'ids': ['a']}),
    ('POST', '/api/collections/c1/import/upload', None),
    ('POST', '/api/imports/token/dry-run', None),
    ('POST', '/api/imports/token/commit', {'mode': 'insert'}),
    ('POST', '/api/backups/demo.jsonl/restore', {}),
    ('DELETE', '/api/backups/demo.jsonl', None),
    ('POST', '/api/config/open_dir', {'target': 'config'}),
    ('POST', '/api/download_update', None),
    ('POST', '/api/apply_update', None),
    ('POST', '/api/open_url', {'url': 'https://github.com/dqget/DashVector-Manager'}),
]


@pytest.fixture(autouse=True)
def isolated_config(monkeypatch, tmp_path):
    """隔离 connections.json / backups 所在配置目录。"""
    monkeypatch.setattr(app_module, 'CONFIG_DIR_OVERRIDE', str(tmp_path / 'config'))
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path / 'app-root'))
    yield tmp_path


@pytest.fixture
def client():
    return app_module.app.test_client()


@pytest.fixture
def local_client():
    """默认带 X-DVM-Client 的测试客户端（等价于前端 apiCall 的本地请求）。"""

    class LocalTestClient(FlaskClient):
        def open(self, *args, **kwargs):
            headers = dict(kwargs.pop('headers', None) or {})
            headers.setdefault('X-DVM-Client', '1')
            kwargs['headers'] = headers
            return super().open(*args, **kwargs)

    return LocalTestClient(app_module.app)


@pytest.mark.parametrize('method,path,payload', WRITE_ROUTES)
def test_write_route_rejects_missing_client_header(client, method, path, payload):
    resp = client.open(path, method=method, json=payload,
                       headers={'Origin': LOCAL_ORIGIN})

    assert resp.status_code == 403
    assert '非本地来源' in resp.get_json()['error']


@pytest.mark.parametrize('method,path,payload', WRITE_ROUTES)
def test_write_route_rejects_bad_origin_even_with_header(client, method, path, payload):
    resp = client.open(
        path, method=method, json=payload,
        headers={**LOCAL_HEADERS, 'Origin': 'https://evil.example.com'},
    )

    assert resp.status_code == 403


@pytest.mark.parametrize('method,path,payload', WRITE_ROUTES)
def test_write_route_still_processes_local_client(local_client, method, path, payload):
    """本地来源 + 自定义头：不能被守卫拦下（具体状态码由各路由自己决定）。"""
    resp = local_client.open(path, method=method, json=payload,
                             headers={'Origin': LOCAL_ORIGIN})

    assert resp.status_code != 403


def test_every_non_get_route_has_local_guard():
    """结构性兜底：以后新增的非 GET 路由漏加装饰器会在这里失败。"""
    missing = []
    for rule in app_module.app.url_map.iter_rules():
        methods = rule.methods - {'GET', 'HEAD', 'OPTIONS'}
        if not methods:
            continue
        view = app_module.app.view_functions[rule.endpoint]
        if getattr(view, '__wrapped__', None) is None:
            missing.append(f'{sorted(methods)} {rule.rule}')

    assert missing == []


@pytest.mark.parametrize('path,method', [
    ('/api/connections', 'POST'),
    ('/api/collections/c1', 'DELETE'),
    ('/api/collections/c1/query', 'POST'),
    ('/api/embeddings/demo', 'DELETE'),
])
def test_options_preflight_is_not_blocked(client, path, method):
    resp = client.open(
        path,
        method='OPTIONS',
        headers={
            'Origin': LOCAL_ORIGIN,
            'Access-Control-Request-Method': method,
            'Access-Control-Request-Headers': 'content-type,x-dvm-client',
        },
    )

    assert resp.status_code == 200
    assert resp.headers.get('Access-Control-Allow-Origin') == LOCAL_ORIGIN
    assert method in resp.headers.get('Access-Control-Allow-Methods', '')


# ============================================================
#  连接同名覆盖需要显式确认
# ============================================================

CONNECTION = {
    'name': 'prod',
    'api_key': 'sk-1234567890',
    'endpoint': 'https://old.example.com',
}


def save_connection(client, **overrides):
    payload = {**CONNECTION, **overrides}
    return client.post('/api/connections', json=payload, headers=LOCAL_HEADERS)


def test_same_name_connection_returns_409_without_overwrite(client):
    assert save_connection(client).status_code == 200

    resp = save_connection(client, endpoint='https://new.example.com')

    assert resp.status_code == 409
    data = resp.get_json()
    assert data['existing'] is True
    assert '已存在' in data['error']
    # 未确认前不写：原配置保持不变
    assert app_module.ConnectionStore.get('prod')['endpoint'] == 'https://old.example.com'


def test_same_name_connection_overwrites_after_confirmation(client):
    assert save_connection(client).status_code == 200
    assert save_connection(client, endpoint='https://new.example.com').status_code == 409

    resp = save_connection(
        client, endpoint='https://new.example.com', allow_overwrite=True
    )

    assert resp.status_code == 200
    saved = app_module.ConnectionStore.load()
    assert len(saved) == 1
    assert saved[0]['endpoint'] == 'https://new.example.com'


def test_editing_same_connection_needs_no_overwrite_flag(client):
    assert save_connection(client).status_code == 200

    resp = save_connection(
        client, endpoint='https://edited.example.com', original_name='prod'
    )

    assert resp.status_code == 200
    assert app_module.ConnectionStore.get('prod')['endpoint'] == 'https://edited.example.com'


def test_renaming_onto_existing_name_also_asks_for_confirmation(client):
    assert save_connection(client).status_code == 200
    assert save_connection(client, name='stage', endpoint='https://stage.example.com').status_code == 200

    resp = save_connection(
        client, name='stage', endpoint='https://prod-renamed.example.com', original_name='prod'
    )

    assert resp.status_code == 409
    assert resp.get_json()['existing'] is True
    assert app_module.ConnectionStore.get('prod') is not None


def test_embedding_duplicate_name_keeps_error_semantics(local_client):
    payload = {
        'name': 'emb', 'provider': 'dashscope', 'api_key': 'sk-1',
        'model': 'text-embedding-v3', 'dimension': 1024,
    }
    assert local_client.post('/api/embeddings', json=payload).status_code == 200

    resp = local_client.post('/api/embeddings', json=payload)

    assert resp.status_code == 400
    assert '已存在' in resp.get_json()['error']


# ============================================================
#  plan_restore 纯函数
# ============================================================

RESTORE_DOCS = [
    {'id': 'a', 'vector': [1.0, 2.0], 'fields': {}},
    {'id': 'b', 'vector': [1.0, 2.0], 'fields': {}},
    {'id': 'bad', 'vector': [1.0], 'fields': {}},
]


@pytest.mark.parametrize('policy,expected', [
    ('fail', {'insert': 1, 'skip': 0, 'conflict': 1, 'dimension_mismatch': 1}),
    ('skip', {'insert': 1, 'skip': 1, 'conflict': 1, 'dimension_mismatch': 1}),
    ('upsert', {'insert': 2, 'skip': 0, 'conflict': 1, 'dimension_mismatch': 1}),
])
def test_plan_restore_counts_by_policy(policy, expected):
    plan = app_module.plan_restore(RESTORE_DOCS, {'a'}, 2, policy)

    assert plan == expected


def test_plan_restore_skips_dimension_check_when_unknown():
    plan = app_module.plan_restore(RESTORE_DOCS, {'a'}, None, 'skip')

    assert plan == {'insert': 2, 'skip': 1, 'conflict': 1, 'dimension_mismatch': 0}


def test_plan_restore_handles_empty_input():
    assert app_module.plan_restore([], set(), 2, 'fail') == {
        'insert': 0, 'skip': 0, 'conflict': 0, 'dimension_mismatch': 0,
    }


# ============================================================
#  恢复预检 / 冲突策略 / 维度前置校验
# ============================================================

class FakeResponse:
    def __init__(self, code=0, message='ok'):
        self.code = code
        self.message = message


class FakeCollection:
    def __init__(self, docs=None, dimension=2):
        self.docs = [copy.deepcopy(doc) for doc in (docs or [])]
        self.dimension = dimension
        self.insert_calls = []
        self.upsert_calls = []
        self.fetch_calls = []

    def insert(self, docs):
        self.insert_calls.append([doc.id for doc in docs])
        self._store(docs)
        return FakeResponse()

    def upsert(self, docs):
        self.upsert_calls.append([doc.id for doc in docs])
        self._store(docs)
        return FakeResponse()

    def _store(self, docs):
        by_id = {doc['id']: doc for doc in self.docs}
        for doc in docs:
            by_id[doc.id] = {
                'id': doc.id,
                'vector': list(doc.vector),
                'fields': dict(doc.fields or {}),
            }
        self.docs = list(by_id.values())

    def fetch(self, ids, **kwargs):
        self.fetch_calls.append(list(ids))
        wanted = set(ids)
        return [copy.deepcopy(doc) for doc in self.docs if doc['id'] in wanted]


class FakeClient:
    def __init__(self, docs=None, dimension=2):
        self.collection = FakeCollection(docs, dimension)
        self.dimension = dimension

    def describe(self, name):
        return {'dimension': self.dimension}

    def get(self, name):
        return self.collection


@pytest.fixture
def connect(monkeypatch):
    def _connect(docs=None, dimension=2):
        fake = FakeClient(docs, dimension)
        monkeypatch.setattr(app_module.ConnectionState, 'client', fake)
        return fake
    return _connect


def make_backup(docs):
    return app_module.write_delete_backup('c1', docs)


def restore(client, filename, **payload):
    return client.post(
        f'/api/backups/{filename}/restore',
        json=payload,
        headers=LOCAL_HEADERS,
    )


def test_restore_dry_run_reports_plan_without_writing(local_client, connect):
    fake = connect([{'id': 'a', 'vector': [1.0, 2.0], 'fields': {}}], dimension=2)
    backup = make_backup([
        {'id': 'a', 'vector': [1.0, 2.0], 'fields': {}},
        {'id': 'b', 'vector': [3.0, 4.0], 'fields': {}},
    ])

    resp = restore(local_client, backup['filename'], dry_run=True, on_conflict='skip')

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['dry_run'] is True
    assert data['plan'] == {
        'insert': 1, 'skip': 1, 'conflict': 1, 'dimension_mismatch': 0,
    }
    assert fake.collection.insert_calls == []
    assert fake.collection.upsert_calls == []
    assert fake.collection.fetch_calls == [['a', 'b']]


def test_restore_skip_only_writes_missing_ids(local_client, connect):
    fake = connect([{'id': 'a', 'vector': [1.0, 2.0], 'fields': {}}], dimension=2)
    backup = make_backup([
        {'id': 'a', 'vector': [1.0, 2.0], 'fields': {}},
        {'id': 'b', 'vector': [3.0, 4.0], 'fields': {}},
    ])

    resp = restore(local_client, backup['filename'], on_conflict='skip')

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['submitted'] == 1
    assert data['skipped'] == 1
    assert fake.collection.insert_calls == [['b']]
    assert {doc['id'] for doc in fake.collection.docs} == {'a', 'b'}


def test_restore_upsert_overwrites_existing_ids(local_client, connect):
    fake = connect([{'id': 'a', 'vector': [9.0, 9.0], 'fields': {'old': True}}], dimension=2)
    backup = make_backup([
        {'id': 'a', 'vector': [1.0, 2.0], 'fields': {}},
        {'id': 'b', 'vector': [3.0, 4.0], 'fields': {}},
    ])

    resp = restore(local_client, backup['filename'], on_conflict='upsert')

    assert resp.status_code == 200
    assert fake.collection.upsert_calls == [['a', 'b']]
    assert fake.collection.insert_calls == []
    stored = {doc['id']: doc for doc in fake.collection.docs}
    assert stored['a']['vector'] == [1.0, 2.0]
    assert stored['a']['fields'] == {}


def test_restore_rejects_dimension_mismatch_before_writing(local_client, connect):
    fake = connect([], dimension=3)
    backup = make_backup([
        {'id': 'a', 'vector': [1.0, 2.0], 'fields': {}},
    ])

    resp = restore(local_client, backup['filename'], on_conflict='skip')

    assert resp.status_code == 400
    data = resp.get_json()
    assert data['plan']['dimension_mismatch'] == 1
    assert '维度' in data['error']
    assert fake.collection.insert_calls == []
    assert fake.collection.upsert_calls == []


def test_restore_dry_run_reports_dimension_mismatch(local_client, connect):
    fake = connect([], dimension=3)
    backup = make_backup([{'id': 'a', 'vector': [1.0, 2.0], 'fields': {}}])

    resp = restore(local_client, backup['filename'], dry_run=True, on_conflict='skip')

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['dry_run'] is True
    assert data['plan']['dimension_mismatch'] == 1
    assert data['plan']['insert'] == 0
    assert fake.collection.insert_calls == []


def test_restore_dry_run_with_default_policy_still_previews(local_client, connect):
    """预检本身不写集合，因此即便默认 fail 也返回计数而不是 409。"""
    fake = connect([{'id': 'a', 'vector': [1.0, 2.0], 'fields': {}}], dimension=2)
    backup = make_backup([{'id': 'a', 'vector': [1.0, 2.0], 'fields': {}}])

    resp = restore(local_client, backup['filename'], dry_run=True)

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['on_conflict'] == 'fail'
    assert data['plan']['conflict'] == 1
    assert fake.collection.insert_calls == []


def test_restore_fail_mode_aborts_before_any_write(local_client, connect):
    """默认 fail：即使不冲突的文档排在前面，也不能先写一半才发现冲突。"""
    fake = connect([{'id': 'a', 'vector': [1.0, 2.0], 'fields': {}}], dimension=2)
    backup = make_backup([
        {'id': 'b', 'vector': [3.0, 4.0], 'fields': {}},
        {'id': 'a', 'vector': [1.0, 2.0], 'fields': {}},
    ])

    resp = restore(local_client, backup['filename'])

    assert resp.status_code == 409
    data = resp.get_json()
    assert data['plan']['conflict'] == 1
    assert '未写入' in data['error']
    assert fake.collection.insert_calls == []
    assert {doc['id'] for doc in fake.collection.docs} == {'a'}


def test_restore_rejects_unknown_conflict_policy(local_client, connect):
    connect([], dimension=2)
    backup = make_backup([{'id': 'a', 'vector': [1.0, 2.0], 'fields': {}}])

    resp = restore(local_client, backup['filename'], on_conflict='merge')

    assert resp.status_code == 400
    assert '冲突策略' in resp.get_json()['error']


def test_restore_default_policy_writes_when_no_conflict(local_client, connect):
    fake = connect([], dimension=2)
    backup = make_backup([{'id': 'a', 'vector': [1.0, 2.0], 'fields': {}}])

    resp = restore(local_client, backup['filename'])

    assert resp.status_code == 200
    assert resp.get_json()['plan']['insert'] == 1
    assert fake.collection.insert_calls == [['a']]


# ============================================================
#  前端契约：恢复预检、集合删除强确认
# ============================================================

def test_frontend_restore_flow_preflights_and_offers_policies():
    html = TEMPLATE_PATH.read_text(encoding='utf-8')

    assert '恢复（可先预检）' in html
    assert 'dry_run: true' in html
    assert "confirmRestore('skip')" in html
    assert "confirmRestore('upsert')" in html
    assert '将插入' in html and '已存在' in html and '维度不符' in html
    assert '一键恢复' not in html


def test_frontend_delete_collection_requires_typed_name_and_shows_count():
    html = TEMPLATE_PATH.read_text(encoding='utf-8')

    assert 'requireText: name' in html
    assert "docCount = '未知'" in html
    assert '没有集合级备份' in html
