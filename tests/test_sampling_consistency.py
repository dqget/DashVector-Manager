# -*- coding: utf-8 -*-
"""v1.1.4 采样一致性：TopK 限幅、三种空态、三条取数路径的元信息。"""

import sys
from pathlib import Path

import pytest
from flask.testing import FlaskClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402


class FakeCollection:
    def __init__(self, docs, total_docs=None, stats_error=False):
        self.docs = docs
        self.total_docs = total_docs
        self.stats_error = stats_error
        self.last_query_kwargs = None

    def query(self, **kwargs):
        self.last_query_kwargs = kwargs
        return self.docs

    def stats(self):
        if self.stats_error:
            raise RuntimeError('stats unavailable')
        # DashVector stats 的真实字段名是 total_doc_count
        return {'total_doc_count': self.total_docs}


class FakeClient:
    def __init__(self, docs, dimension, total_docs=None, stats_error=False):
        self.dimension = dimension
        self.collection = FakeCollection(docs, total_docs, stats_error)

    def describe(self, name):
        return {'dimension': self.dimension}

    def get(self, name):
        return self.collection


class LocalTestClient(FlaskClient):
    """默认带 X-DVM-Client 的测试客户端：模拟前端 apiCall 的本地请求。"""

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
    def _connect(docs, dimension=2, total_docs=None, stats_error=False):
        fake = FakeClient(docs, dimension, total_docs, stats_error)
        monkeypatch.setattr(app_module.ConnectionState, 'client', fake)
        return fake
    return _connect


def make_docs(vectors):
    return [
        {'id': f'doc-{i}', 'vector': vec, 'fields': {'idx': i}}
        for i, vec in enumerate(vectors)
    ]


SAMPLE_META_FIELDS = ('collection', 'topk', 'seed', 'filter', 'sampled', 'method')


# ============================================================
#  /docs：TopK 服务端限幅并回显实际值
# ============================================================

def test_docs_topk_over_limit_is_clamped_and_echoed(client, connect):
    fake = connect(make_docs([[0.0, 0.0], [1.0, 1.0]]), dimension=2)

    resp = client.get('/api/collections/c1/docs?topk=100000')

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['topk'] == app_module.SAMPLE_TOPK_LIMIT
    assert fake.collection.last_query_kwargs['topk'] == app_module.SAMPLE_TOPK_LIMIT
    # 既有字段语义不变
    assert data['count'] == 2
    assert len(data['docs']) == 2
    assert data['dimension'] == 2


def test_docs_topk_below_minimum_is_raised(client, connect):
    fake = connect(make_docs([[0.0, 0.0]]), dimension=2)

    resp = client.get('/api/collections/c1/docs?topk=0')

    assert resp.status_code == 200
    assert resp.get_json()['topk'] == 1
    assert fake.collection.last_query_kwargs['topk'] == 1


# ============================================================
#  /docs：三种空态可由后端标识区分
# ============================================================

def test_docs_empty_reason_collection_empty(client, connect):
    connect([], dimension=2, total_docs=0)

    data = client.get('/api/collections/c1/docs').get_json()

    assert data['count'] == 0
    assert data['empty_reason'] == 'collection_empty'
    assert data['filter'] is None
    assert data['sampled'] is True


def test_docs_empty_reason_filter_no_match(client, connect):
    connect([], dimension=2, total_docs=100)

    data = client.get(
        '/api/collections/c1/docs',
        query_string={'filter': 'age > 18'},
    ).get_json()

    assert data['count'] == 0
    assert data['empty_reason'] == 'filter_no_match'
    assert data['filter'] == 'age > 18'


def test_docs_empty_reason_sample_no_hit(client, connect):
    connect([], dimension=2, total_docs=100)

    data = client.get('/api/collections/c1/docs').get_json()

    assert data['count'] == 0
    assert data['empty_reason'] == 'sample_no_hit'
    assert data['filter'] is None


def test_docs_empty_reasons_are_three_distinct_values(client, connect):
    connect([], dimension=2, total_docs=0)
    collection_empty = client.get('/api/collections/c1/docs').get_json()['empty_reason']

    connect([], dimension=2, total_docs=100)
    sample_no_hit = client.get('/api/collections/c1/docs').get_json()['empty_reason']
    filter_no_match = client.get(
        '/api/collections/c1/docs',
        query_string={'filter': 'age > 18'},
    ).get_json()['empty_reason']

    assert {collection_empty, sample_no_hit, filter_no_match} == {
        'collection_empty', 'sample_no_hit', 'filter_no_match'
    }


def test_docs_empty_reason_unknown_when_stats_unavailable(client, connect):
    connect([], dimension=2, stats_error=True)

    data = client.get('/api/collections/c1/docs').get_json()

    assert data['count'] == 0
    # 读不到总数时不能断言"集合为空"，只能说不知道
    assert data['empty_reason'] == 'unknown'


# ============================================================
#  三条取数路径返回同一组采样元信息
# ============================================================

def test_docs_returns_full_sample_meta(client, connect):
    connect(make_docs([[0.0, 0.0], [1.0, 1.0]]), dimension=2)

    data = client.get(
        '/api/collections/c1/docs',
        query_string={'topk': '7', 'filter': 'age > 18', 'seed': '42'},
    ).get_json()

    for field in SAMPLE_META_FIELDS:
        assert field in data
    assert data['collection'] == 'c1'
    assert data['topk'] == 7
    assert data['seed'] == 42
    assert data['filter'] == 'age > 18'
    assert data['sampled'] is True
    assert data['method'] == 'random_vector_topk'
    assert data['empty_reason'] is None
    # 兼容字段仍在
    assert data['sample_method'] == 'random_vector_topk'
    assert '随机采样' in data['sample_note']


@pytest.mark.skipif(not app_module.NUMPY_AVAILABLE, reason='numpy 未安装')
def test_visualize_returns_full_sample_meta(client, connect):
    fake = connect(make_docs([[0.0, 0.0], [1.0, 1.0], [2.0, 0.0]]), dimension=2)

    data = client.get('/api/collections/c1/visualize?topk=900&seed=42').get_json()

    for field in SAMPLE_META_FIELDS:
        assert field in data
    assert data['collection'] == 'c1'
    assert data['topk'] == app_module.SAMPLE_TOPK_LIMIT
    assert data['seed'] == 42
    assert data['filter'] is None
    assert data['sampled'] is True
    assert data['method'] == 'random_vector_topk'
    # 既有字段与查询参数不变
    assert data['total_docs'] == 3
    assert data['dimension'] == 2
    assert fake.collection.last_query_kwargs['topk'] == app_module.SAMPLE_TOPK_LIMIT


def test_query_returns_full_sample_meta(client, connect):
    connect(make_docs([[0.0, 0.0], [1.0, 1.0]]), dimension=2)

    resp = client.post(
        '/api/collections/c1/query',
        json={'vector': [0.1, 0.2], 'topk': 25, 'filter': 'age > 18', 'seed': 42},
    )

    assert resp.status_code == 200
    data = resp.get_json()
    for field in SAMPLE_META_FIELDS:
        assert field in data
    assert data['collection'] == 'c1'
    assert data['topk'] == 25
    # 精确检索不假装有 seed
    assert data['seed'] is None
    assert data['filter'] == 'age > 18'
    assert data['sampled'] is False
    assert data['method'] == 'exact_query'
    # 既有字段语义不变
    assert len(data['results']) == 2
