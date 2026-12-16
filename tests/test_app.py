# -*- coding: utf-8 -*-
"""app.py 的最小回归测试：未连接 401、维度提取兼容、PCA 可视化分支。"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402


LOCAL_HEADERS = {'X-DVM-Client': '1'}


# ============================================================
#  假客户端：绕过 dashvector SDK，直接返回 dict/list
# ============================================================

class FakeCollection:
    def __init__(self, docs):
        self.docs = docs
        self.last_query_kwargs = None

    def query(self, **kwargs):
        self.last_query_kwargs = kwargs
        return self.docs


class FakeClient:
    def __init__(self, docs, dimension):
        self.dimension = dimension
        self.collection = FakeCollection(docs)

    def describe(self, name):
        return {'dimension': self.dimension}

    def get(self, name):
        return self.collection


@pytest.fixture
def client():
    return app_module.app.test_client()


@pytest.fixture
def connect(monkeypatch):
    def _connect(docs, dimension):
        fake = FakeClient(docs, dimension)
        monkeypatch.setattr(app_module.ConnectionState, 'client', fake)
        return fake
    return _connect


def make_docs(vectors):
    return [
        {'id': f'doc-{i}', 'vector': vec, 'fields': {'idx': i}}
        for i, vec in enumerate(vectors)
    ]


# ============================================================
#  未连接 → 401
# ============================================================

@pytest.mark.parametrize('method,path,payload', [
    ('get', '/api/collections', None),
    ('get', '/api/collections/c1/docs', None),
    ('get', '/api/collections/c1/visualize', None),
    ('post', '/api/collections/c1/query', {'vector': [0.1, 0.2]}),
])
def test_requires_connection(client, method, path, payload):
    resp = getattr(client, method)(path, json=payload, headers=LOCAL_HEADERS)
    assert resp.status_code == 401
    assert resp.get_json()['error'] == '未连接到 DashVector，请先连接'


# ============================================================
#  extract_dimension：protobuf / dict 两种返回
# ============================================================

def test_extract_dimension_from_protobuf_like_object():
    class CollectionInfo:
        dimension = 768

    assert app_module.extract_dimension(CollectionInfo()) == 768


def test_extract_dimension_from_dict_variants():
    assert app_module.extract_dimension({'dimension': 512}) == 512
    assert app_module.extract_dimension({'dims': 128}) == 128
    assert app_module.extract_dimension({'dim': 64}) == 64
    # MessageToDict 的 camelCase 键名兜底
    assert app_module.extract_dimension({'collectionDimension': 256}) == 256


def test_extract_dimension_falls_back_to_default():
    assert app_module.extract_dimension(None) == 128
    assert app_module.extract_dimension({}) == 128
    assert app_module.extract_dimension({'dimension': 0}) == 128


# ============================================================
#  extract_dimension：非数字维度值不抛异常，回落默认值
# ============================================================

@pytest.mark.parametrize('info', [
    {'dimension': 'not-a-number'},
    {'dimension': '512abc'},
    {'dimension': []},
    {'dimension': {}},
    {'dimension': True},
    {'dimension': -1},
    {'collectionDimension': 'unknown'},
])
def test_extract_dimension_tolerates_invalid_values(info):
    assert app_module.extract_dimension(info) == 128


def test_extract_dimension_tolerates_invalid_protobuf_like_attribute():
    class BadCollectionInfo:
        dimension = 'invalid'

    class NoneCollectionInfo:
        dimension = None

    assert app_module.extract_dimension(BadCollectionInfo()) == 128
    assert app_module.extract_dimension(NoneCollectionInfo()) == 128
    # 自定义默认值同样生效
    assert app_module.extract_dimension(BadCollectionInfo(), default=None) is None
    assert app_module.extract_dimension({'dimension': 'x'}, default=0) == 0


@pytest.mark.parametrize('raw,expected', [
    (512, 512),
    ('512', 512),
    (512.0, 512),
    ('512.0', 512),
    (0, None),
    (-8, None),
    (None, None),
    (True, None),
    ('abc', None),
    (float('nan'), None),
    (float('inf'), None),
])
def test_normalize_dimension(raw, expected):
    assert app_module.normalize_dimension(raw) == expected


def test_fetch_docs_marks_response_as_sampled(client, connect):
    fake = connect(make_docs([[0.0, 0.0], [1.0, 1.0]]), dimension=2)

    resp = client.get('/api/collections/c1/docs?topk=7')

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['sampled'] is True
    assert data['sample_method'] == 'random_vector_topk'
    assert '随机采样' in data['sample_note']
    assert data['count'] == 2
    assert data['topk'] == 7
    # 仍是随机向量查询：向量长度等于集合维度
    assert len(fake.collection.last_query_kwargs['vector']) == 2


def test_fetch_docs_survives_non_numeric_dimension(client, connect):
    fake = connect(make_docs([[0.0], [1.0], [2.0]]), dimension='oops')

    resp = client.get('/api/collections/c1/docs')

    assert resp.status_code == 200
    # 维度解析失败回落默认值 128，不抛 500
    assert resp.get_json()['dimension'] == 128
    assert len(fake.collection.last_query_kwargs['vector']) == 128


# ============================================================
#  CORS：只放行本地来源
# ============================================================

@pytest.mark.parametrize('origin', [
    'http://127.0.0.1:8899',
    'http://localhost:8899',
    'http://localhost:5173',
    'http://127.0.0.1:3000',
])
def test_cors_allows_local_origins(client, origin):
    resp = client.get('/api/health', headers={'Origin': origin})

    assert resp.headers.get('Access-Control-Allow-Origin') == origin
    assert 'Content-Type' in resp.headers.get('Access-Control-Allow-Headers', '')


@pytest.mark.parametrize('origin', [
    'https://evil.example.com',
    'http://192.168.1.10:8899',
    'file://',
    'null',
])
def test_cors_rejects_non_local_origins(client, origin):
    resp = client.get('/api/health', headers={'Origin': origin})

    assert 'Access-Control-Allow-Origin' not in resp.headers


def test_cors_absent_origin_gets_no_cors_header(client):
    resp = client.get('/api/health')

    assert resp.status_code == 200
    assert 'Access-Control-Allow-Origin' not in resp.headers


def test_cors_preflight_for_delete_is_allowed_locally(client):
    resp = client.open(
        '/api/collections/c1/docs',
        method='OPTIONS',
        headers={
            'Origin': 'http://127.0.0.1:8899',
            'Access-Control-Request-Method': 'DELETE',
        },
    )

    assert resp.headers.get('Access-Control-Allow-Origin') == 'http://127.0.0.1:8899'
    assert 'DELETE' in resp.headers.get('Access-Control-Allow-Methods', '')


# ============================================================
#  PCA 可视化
# ============================================================

@pytest.mark.skipif(not app_module.NUMPY_AVAILABLE, reason='numpy 未安装')
def test_visualize_returns_empty_points_when_less_than_two_vectors(client, connect):
    connect([{'id': 'only', 'vector': [1.0, 0.0, 0.0, 0.0], 'fields': {}}], dimension=4)

    resp = client.get('/api/collections/c1/visualize')

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['points'] == []
    assert data['empty_reason'] == 'insufficient_vectors'
    assert data['vector_count'] == 1
    assert data['sampled'] is True
    assert data['seed'] is not None


@pytest.mark.skipif(not app_module.NUMPY_AVAILABLE, reason='numpy 未安装')
def test_visualize_pca_projects_and_explains_variance(client, connect):
    connect(make_docs([[0.0, 0.0], [1.0, 0.0], [2.0, 0.0]]), dimension=2)

    resp = client.get('/api/collections/c1/visualize')

    assert resp.status_code == 200
    data = resp.get_json()
    assert len(data['points']) == 3
    assert data['total_docs'] == 3
    # 数据完全落在第一主成分上
    assert data['explained_variance'][0] == pytest.approx(100.0)
    assert data['explained_variance'][1] == pytest.approx(0.0)


@pytest.mark.skipif(not app_module.NUMPY_AVAILABLE, reason='numpy 未安装')
def test_visualize_clamps_topk(client, connect):
    fake = connect(make_docs([[0.0, 0.0], [1.0, 1.0]]), dimension=2)

    resp = client.get('/api/collections/c1/visualize?topk=100000')

    assert resp.status_code == 200
    assert fake.collection.last_query_kwargs['topk'] == app_module.MAX_VISUALIZE_TOPK
