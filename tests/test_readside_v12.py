# -*- coding: utf-8 -*-
"""v1.2 读侧改造：确定性 seed、按 ID 精确取回、导出当前视图。"""

import io
import json
import sys
import zipfile
from pathlib import Path

import pytest
from flask.testing import FlaskClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402


class FakeCollection:
    """记录每次 query 入参；fetch 只返回真实存在的 ID。"""

    def __init__(self, docs, total_docs=None):
        self.docs = docs
        self.total_docs = total_docs
        self.query_calls = []
        self.fetch_calls = []

    def query(self, **kwargs):
        self.query_calls.append(kwargs)
        return self.docs

    def fetch(self, ids, **kwargs):
        self.fetch_calls.append(ids)
        wanted = set(ids)
        return [doc for doc in self.docs if doc.get('id') in wanted]

    def stats(self):
        return {'total_doc_count': self.total_docs}


class FakeClient:
    def __init__(self, docs, dimension=4, total_docs=None):
        self.dimension = dimension
        self.collection = FakeCollection(docs, total_docs)

    def describe(self, name):
        return {'dimension': self.dimension}

    def get(self, name):
        return self.collection


class QueryOnlyCollection:
    """模拟没有批量 fetch 的 SDK：query(id) 返回近邻，首条未必是目标。"""

    def __init__(self, docs):
        self.docs = docs
        self.query_calls = []

    def query(self, **kwargs):
        self.query_calls.append(kwargs)
        doc_id = kwargs.get('id')
        if doc_id:
            matches = [doc for doc in self.docs if doc.get('id') == doc_id]
            return matches[:1] if matches else self.docs[:1]
        return self.docs

    def stats(self):
        return {'total_doc_count': len(self.docs)}


class QueryOnlyClient:
    def __init__(self, docs, dimension=4):
        self.dimension = dimension
        self.collection = QueryOnlyCollection(docs)

    def describe(self, name):
        return {'dimension': self.dimension}

    def get(self, name):
        return self.collection


class LocalTestClient(FlaskClient):
    """默认带上 X-DVM-Client 的测试客户端：模拟前端 apiCall 的本地请求。

    写接口统一要求该头，读侧用例直接复用本地客户端语义；缺头 403 的用例
    单独用裸测试客户端（见 test_boundary_v131.py）。
    """

    def open(self, *args, **kwargs):
        headers = dict(kwargs.pop('headers', None) or {})
        headers.setdefault('X-DVM-Client', '1')
        kwargs['headers'] = headers
        return super().open(*args, **kwargs)


@pytest.fixture
def client():
    return LocalTestClient(app_module.app)


@pytest.fixture
def connect(monkeypatch):
    def _connect(docs, dimension=4, total_docs=None):
        fake = FakeClient(docs, dimension, total_docs)
        monkeypatch.setattr(app_module.ConnectionState, 'client', fake)
        return fake
    return _connect


@pytest.fixture
def disconnect(monkeypatch):
    monkeypatch.setattr(app_module.ConnectionState, 'client', None)


def make_docs(count=3, dimension=4):
    return [
        {'id': f'doc-{i}', 'vector': [float(i)] * dimension, 'fields': {'idx': i}}
        for i in range(count)
    ]


# ============================================================
#  A. 同一 seed → 同一中心向量 / 同一 ID 集合
# ============================================================

def test_docs_same_seed_sends_identical_center_vector(client, connect):
    fake = connect(make_docs(3), dimension=4)

    first = client.get('/api/collections/c1/docs?topk=3&seed=12345').get_json()
    second = client.get('/api/collections/c1/docs?topk=3&seed=12345').get_json()

    assert first['seed'] == 12345
    assert second['seed'] == 12345
    assert fake.collection.query_calls[0]['vector'] == fake.collection.query_calls[1]['vector']
    assert first['docs'] == second['docs']
    assert [d['id'] for d in first['docs']] == [d['id'] for d in second['docs']]


@pytest.mark.skipif(not app_module.NUMPY_AVAILABLE, reason='numpy 未安装')
def test_visualize_same_seed_sends_identical_center_vector(client, connect):
    fake = connect(make_docs(3), dimension=4)

    first = client.get('/api/collections/c1/visualize?topk=3&seed=777').get_json()
    second = client.get('/api/collections/c1/visualize?topk=3&seed=777').get_json()

    assert first['seed'] == 777
    assert fake.collection.query_calls[0]['vector'] == fake.collection.query_calls[1]['vector']
    assert [p['id'] for p in first['points']] == [p['id'] for p in second['points']]


def test_docs_without_seed_fills_seed_and_uses_it(client, connect):
    fake = connect(make_docs(3), dimension=4)

    data = client.get('/api/collections/c1/docs?topk=3').get_json()

    seed = data['seed']
    assert isinstance(seed, int)
    assert app_module.SEED_MIN <= seed <= app_module.SEED_MAX
    # 回显的 seed 就是实际用于生成中心向量的 seed
    assert fake.collection.query_calls[0]['vector'] == app_module.build_sample_vector(4, seed)


def test_visualize_without_seed_fills_seed(client, connect):
    connect(make_docs(3), dimension=4)

    data = client.get('/api/collections/c1/visualize?topk=3').get_json()

    assert isinstance(data['seed'], int)
    assert app_module.SEED_MIN <= data['seed'] <= app_module.SEED_MAX


def test_query_without_seed_keeps_exact_semantics(client, connect):
    fake = connect(make_docs(2), dimension=4)

    data = client.post(
        '/api/collections/c1/query',
        json={'vector': [0.1, 0.2, 0.3, 0.4], 'topk': 2},
    ).get_json()

    # 精确检索没有采样，也没有可复现的 seed
    assert data['seed'] is None
    assert data['sampled'] is False
    assert data['method'] == 'exact_query'
    # 精确检索：传入什么向量就用什么向量，不受 seed 影响
    assert fake.collection.query_calls[0]['vector'] == [0.1, 0.2, 0.3, 0.4]


def test_query_ignores_explicit_seed(client, connect):
    connect(make_docs(2), dimension=4)

    data = client.post(
        '/api/collections/c1/query',
        json={'id': 'doc-0', 'topk': 3, 'seed': 99},
    ).get_json()

    assert data['seed'] is None
    assert data['sampled'] is False
    assert data['method'] == 'exact_query'


@pytest.mark.parametrize('raw_seed', ['abc', '1.5', '-1', '4294967296', 'true'])
def test_docs_rejects_invalid_seed(client, connect, raw_seed):
    fake = connect(make_docs(2), dimension=4)

    resp = client.get(f'/api/collections/c1/docs?seed={raw_seed}')

    assert resp.status_code == 400
    assert 'seed' in resp.get_json()['error']
    # 非法 seed 不应打到 SDK
    assert fake.collection.query_calls == []


@pytest.mark.parametrize('raw_seed', ['abc', '-1', '4294967296'])
def test_visualize_rejects_invalid_seed(client, connect, raw_seed):
    connect(make_docs(3), dimension=4)

    resp = client.get(f'/api/collections/c1/visualize?seed={raw_seed}')

    assert resp.status_code == 400


@pytest.mark.parametrize('raw_seed', ['abc', -1, 4294967296, 1.5, True])
def test_query_ignores_invalid_seed(client, connect, raw_seed):
    connect(make_docs(2), dimension=4)

    resp = client.post(
        '/api/collections/c1/query',
        json={'vector': [0.1, 0.2, 0.3, 0.4], 'seed': raw_seed},
    )

    assert resp.status_code == 200
    assert resp.get_json()['seed'] is None


@pytest.mark.parametrize('raw_seed', ['0', '4294967295', ''])
def test_docs_accepts_boundary_and_blank_seed(client, connect, raw_seed):
    connect(make_docs(2), dimension=4)

    resp = client.get(f'/api/collections/c1/docs?seed={raw_seed}')

    assert resp.status_code == 200
    assert isinstance(resp.get_json()['seed'], int)


# ============================================================
#  B. 按 ID 精确取回
# ============================================================

def test_by_ids_returns_found_and_not_found(client, connect):
    fake = connect(make_docs(3), dimension=4)

    resp = client.post(
        '/api/collections/c1/docs/by_ids',
        json={'ids': ['doc-2', 'missing', 'doc-0'], 'include_vector': True},
    )

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['requested'] == ['doc-2', 'missing', 'doc-0']
    assert [d['id'] for d in data['found']] == ['doc-2', 'doc-0']
    assert data['not_found'] == ['missing']
    assert data['count'] == 2
    assert data['sampled'] is False
    assert data['method'] == 'fetch_by_id'
    assert fake.collection.fetch_calls == [['doc-2', 'missing', 'doc-0']]


def test_by_ids_without_vector_strips_vector(client, connect):
    connect(make_docs(2), dimension=4)

    data = client.post(
        '/api/collections/c1/docs/by_ids',
        json={'ids': ['doc-0'], 'include_vector': False},
    ).get_json()

    assert len(data['found']) == 1
    assert 'vector' not in data['found'][0]
    assert data['include_vector'] is False


def test_by_ids_dedupes_ids_and_keeps_request_order(client, connect):
    connect(make_docs(3), dimension=4)

    data = client.post(
        '/api/collections/c1/docs/by_ids',
        json={'ids': ['doc-1', 'doc-1', 'doc-0']},
    ).get_json()

    assert data['requested'] == ['doc-1', 'doc-0']
    assert [d['id'] for d in data['found']] == ['doc-1', 'doc-0']


def test_by_ids_distinguishes_missing_from_empty_fields(client, connect):
    connect([{'id': 'empty-doc', 'vector': [0.0], 'fields': {}}], dimension=1)

    data = client.post(
        '/api/collections/c1/docs/by_ids',
        json={'ids': ['empty-doc', 'ghost']},
    ).get_json()

    assert [d['id'] for d in data['found']] == ['empty-doc']
    assert data['found'][0]['fields'] == {}
    assert data['not_found'] == ['ghost']


@pytest.mark.parametrize('payload', [
    {},
    {'ids': []},
    {'ids': '   '},
    {'ids': [None]},
    {'ids': [{'bad': 1}]},
    {'ids': [str(i) for i in range(201)]},
])
def test_by_ids_rejects_bad_payload(client, connect, payload):
    connect(make_docs(1), dimension=1)

    resp = client.post('/api/collections/c1/docs/by_ids', json=payload)

    assert resp.status_code == 400


def test_by_ids_falls_back_to_query_and_verifies_returned_id(client, monkeypatch):
    fake = QueryOnlyClient(make_docs(2), dimension=4)
    monkeypatch.setattr(app_module.ConnectionState, 'client', fake)

    data = client.post(
        '/api/collections/c1/docs/by_ids',
        json={'ids': ['doc-1', 'missing'], 'include_vector': True},
    ).get_json()

    # query 对 missing 会返回近邻 doc-0，但 id 不匹配，必须判为 not_found
    assert [d['id'] for d in data['found']] == ['doc-1']
    assert data['not_found'] == ['missing']
    assert fake.collection.query_calls[0]['id'] == 'doc-1'
    assert fake.collection.query_calls[0]['topk'] == 1


# ============================================================
#  C. 导出当前视图
# ============================================================

def read_export(resp):
    archive = zipfile.ZipFile(io.BytesIO(resp.data))
    meta = json.loads(archive.read('meta.json').decode('utf-8'))
    lines = archive.read('docs.jsonl').decode('utf-8').splitlines()
    rows = [json.loads(line) for line in lines]
    return archive, meta, rows


def test_export_zip_contains_meta_and_matching_rows(client, connect):
    connect(make_docs(3), dimension=2)
    view = client.get('/api/collections/c1/docs?topk=3&seed=2024').get_json()

    resp = client.post(
        '/api/collections/c1/docs/export',
        json={'docs': view['docs'], 'meta': view, 'format': 'jsonl'},
    )

    assert resp.status_code == 200
    assert resp.mimetype == 'application/zip'
    archive, meta, rows = read_export(resp)
    assert sorted(archive.namelist()) == ['docs.jsonl', 'meta.json']
    assert meta['collection'] == 'c1'
    assert meta['topk'] == 3
    assert meta['seed'] == 2024
    assert meta['filter'] is None
    assert meta['sampled'] is True
    assert meta['method'] == 'random_vector_topk'
    assert meta['include_vector'] is False
    assert meta['row_count'] == len(rows) == 3
    assert meta['exported_at']
    assert [row['id'] for row in rows] == ['doc-0', 'doc-1', 'doc-2']


def test_export_excludes_vector_by_default(client):
    docs = [{'id': 'a', 'vector': [1.0, 2.0], 'fields': {'k': 'v'}}]

    resp = client.post(
        '/api/collections/c1/docs/export',
        json={'docs': docs, 'meta': {'collection': 'c1', 'topk': 1}},
    )

    assert resp.status_code == 200
    _, meta, rows = read_export(resp)
    assert meta['include_vector'] is False
    assert 'vector' not in rows[0]
    assert rows[0]['fields'] == {'k': 'v'}


def test_export_include_vector_switch(client):
    docs = [{'id': 'a', 'vector': [1.0, 2.0], 'fields': {}}]

    resp = client.post(
        '/api/collections/c1/docs/export',
        json={'docs': docs, 'meta': {'collection': 'c1'}, 'include_vector': True},
    )

    _, meta, rows = read_export(resp)
    assert meta['include_vector'] is True
    assert rows[0]['vector'] == [1.0, 2.0]


def test_export_does_not_resample_or_require_connection(client, disconnect):
    docs = [{'id': 'from-view', 'vector': [0.0], 'fields': {'x': 1}}]

    resp = client.post(
        '/api/collections/c1/docs/export',
        json={'docs': docs, 'meta': {'collection': 'c1', 'seed': 5}},
    )

    assert resp.status_code == 200
    _, meta, rows = read_export(resp)
    assert [row['id'] for row in rows] == ['from-view']
    assert meta['seed'] == 5


def test_export_keeps_score_for_search_results(client):
    docs = [{'id': 'a', 'vector': [1.0], 'fields': {}, 'score': 0.9}]

    resp = client.post(
        '/api/collections/c1/docs/export',
        json={'docs': docs, 'meta': {'collection': 'c1', 'method': 'exact_query'}},
    )

    _, meta, rows = read_export(resp)
    assert rows[0]['score'] == 0.9
    assert meta['method'] == 'exact_query'


@pytest.mark.parametrize('payload', [
    {},
    {'docs': 'not-a-list'},
    {'docs': [{'id': 'a'}], 'format': 'csv'},
    {'docs': [None]},
])
def test_export_rejects_bad_payload(client, payload):
    resp = client.post('/api/collections/c1/docs/export', json=payload)

    assert resp.status_code == 400
