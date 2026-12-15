# -*- coding: utf-8 -*-
"""app.py 的最小回归测试：未连接 401、维度提取兼容、PCA 可视化分支。"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402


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
    resp = getattr(client, method)(path, json=payload)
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
#  PCA 可视化
# ============================================================

@pytest.mark.skipif(not app_module.NUMPY_AVAILABLE, reason='numpy 未安装')
def test_visualize_requires_at_least_two_vectors(client, connect):
    connect([{'id': 'only', 'vector': [1.0, 0.0, 0.0, 0.0], 'fields': {}}], dimension=4)

    resp = client.get('/api/collections/c1/visualize')

    assert resp.status_code == 400
    assert '向量数量不足' in resp.get_json()['error']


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
