# -*- coding: utf-8 -*-
"""NaN/Inf 净化：返回文档或统计的接口必须输出浏览器可解析的合法 JSON。"""

import json
import sys
from pathlib import Path

import pytest
from flask.testing import FlaskClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402


NAN = float('nan')
INF = float('inf')
NEG_INF = float('-inf')


class FakeCollection:
    """固定返回采样文档，记录 query 入参。"""

    def __init__(self, docs, total_docs=None):
        self.docs = docs
        self.total_docs = total_docs
        self.query_calls = []

    def query(self, **kwargs):
        self.query_calls.append(kwargs)
        return self.docs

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
    def _connect(docs, dimension=4, total_docs=None):
        fake = FakeClient(docs, dimension, total_docs)
        monkeypatch.setattr(app_module.ConnectionState, 'client', fake)
        return fake
    return _connect


def _reject_constant(value):
    raise AssertionError(f'响应包含非法 JSON 字面量：{value}')


def parse_body(resp):
    """响应必须是合法 JSON：严格解析，遇到裸 NaN / ±Infinity 直接失败。"""
    assert resp.status_code == 200, resp.get_data(as_text=True)
    raw = resp.get_data(as_text=True)
    return json.loads(raw, parse_constant=_reject_constant)


def non_finite_docs():
    """一条文档塞满 NaN/±Inf，另一条保持正常，用于验证互不影响。"""
    return [
        {
            'id': 'doc-bad',
            'vector': [NAN, INF, NEG_INF, 2.5],
            'fields': {
                'nan': NAN,
                'pos_inf': INF,
                'neg_inf': NEG_INF,
                'name': 'ok',
                'count': 7,
                'flag': True,
                'nested': {'value': NAN, 'keep': 'x'},
                'items': [INF, 1.5, 'text'],
            },
            'score': NAN,
        },
        {
            'id': 'doc-good',
            'vector': [1.0, 2.0, 3.0, 4.0],
            'fields': {'nan': 0.5, 'name': 'fine'},
            'score': 0.9,
        },
    ]


# ============================================================
#  /docs：文档列表里的 NaN/Inf -> null
# ============================================================

def test_docs_response_sanitizes_nan_and_inf(client, connect):
    connect(non_finite_docs(), dimension=4)

    data = parse_body(client.get('/api/collections/c1/docs?topk=2&seed=42'))

    bad, good = data['docs']
    assert bad['vector'] == [None, None, None, 2.5]
    assert bad['fields']['nan'] is None
    assert bad['fields']['pos_inf'] is None
    assert bad['fields']['neg_inf'] is None
    assert bad['fields']['nested'] == {'value': None, 'keep': 'x'}
    assert bad['fields']['items'] == [None, 1.5, 'text']
    assert bad['score'] is None
    # 非浮点字段/其它字段不受影响
    assert bad['fields']['name'] == 'ok'
    assert bad['fields']['count'] == 7
    assert bad['fields']['flag'] is True
    assert bad['id'] == 'doc-bad'
    # 正常文档完全不变
    assert good['vector'] == [1.0, 2.0, 3.0, 4.0]
    assert good['fields'] == {'nan': 0.5, 'name': 'fine'}
    assert good['score'] == 0.9
    # 采样元信息照常返回
    assert data['count'] == 2
    assert data['dimension'] == 4
    assert data['seed'] == 42
    assert data['sampled'] is True


# ============================================================
#  /query：搜索结果里的 NaN/Inf -> null
# ============================================================

def test_query_response_sanitizes_nan_and_inf(client, connect):
    connect(non_finite_docs(), dimension=4)

    resp = client.post(
        '/api/collections/c1/query',
        json={'vector': [1.0, 2.0, 3.0, 4.0], 'topk': 2},
    )
    data = parse_body(resp)

    bad, good = data['results']
    assert bad['vector'] == [None, None, None, 2.5]
    assert bad['fields']['nan'] is None
    assert bad['fields']['nested'] == {'value': None, 'keep': 'x'}
    assert bad['fields']['name'] == 'ok'
    assert good['fields'] == {'nan': 0.5, 'name': 'fine'}
    assert data['results'] and len(data['results']) == 2


# ============================================================
#  /visualize：点位 fields 里的 NaN/Inf -> null
# ============================================================

@pytest.mark.skipif(not app_module.NUMPY_AVAILABLE, reason='numpy 未安装')
def test_visualize_response_sanitizes_nan_and_inf(client, connect):
    docs = [
        {
            'id': 'p0',
            'vector': [0.0, 0.0],
            'fields': {'nan': NAN, 'inf': INF, 'nested': {'v': NAN}, 'tag': 'a'},
        },
        {'id': 'p1', 'vector': [1.0, 0.0], 'fields': {'tag': 'b'}},
        {'id': 'p2', 'vector': [2.0, 1.0], 'fields': {'tag': 'c'}},
    ]
    connect(docs, dimension=2)

    data = parse_body(client.get('/api/collections/c1/visualize'))

    point = data['points'][0]
    assert point['fields']['nan'] is None
    assert point['fields']['inf'] is None
    assert point['fields']['nested'] == {'v': None}
    assert point['fields']['tag'] == 'a'
    assert data['points'][1]['fields'] == {'tag': 'b'}
    # 坐标与方差贡献仍是有限数值
    assert all(isinstance(item['x'], float) and isinstance(item['y'], float)
               for item in data['points'])
    assert all(isinstance(value, float) for value in data['explained_variance'])


# ============================================================
#  /profile：字段统计里的 NaN/Inf -> null
# ============================================================

def test_profile_response_sanitizes_nan_and_inf(client, connect):
    docs = [
        {
            'id': 'a',
            'vector': [NAN, 1.0],
            'fields': {'age': NAN, 'name': 'a'},
        },
        {'id': 'b', 'vector': [1.0, 2.0], 'fields': {'age': 3.0, 'name': 'b'}},
        {'id': 'c', 'vector': [1.0, 3.0], 'fields': {'age': INF, 'name': 'c'}},
        {'id': 'd', 'vector': [1.0, 4.0], 'fields': {'age': 5.0, 'name': 'd'}},
    ]
    connect(docs, dimension=2)

    data = parse_body(client.get('/api/collections/c1/profile'))

    age = next(item for item in data['fields'] if item['field'] == 'age')
    # NaN/Inf 不计入数值统计，只计数
    assert age['numeric']['sample_size'] == 2
    assert age['numeric']['min'] == 3.0
    assert age['numeric']['max'] == 5.0
    assert age['numeric']['non_finite_count'] == 2
    # Top 取值里的非有限值同样为 null，正常数值保留
    top_values = [item['value'] for item in age['top_values']]
    assert top_values.count(None) == 2
    assert sorted(value for value in top_values if value is not None) == [3.0, 5.0]
    # 健康检查照常给出非有限向量结论
    rule = next(item for item in data['health']['rules']
                if item['id'] == 'invalid_vectors')
    assert rule['hit_count'] == 1
    assert rule['sample_ids'] == ['a']


# ============================================================
#  序列化工具本身的递归净化
# ============================================================

def test_to_jsonable_recursively_replaces_non_finite_floats():
    payload = {
        'nan': NAN,
        'inf': INF,
        'neg_inf': NEG_INF,
        'finite': 1.25,
        'int': 3,
        'bool': False,
        'none': None,
        'text': 'nan',
        'list': [NAN, {'deep': [INF, 2.0]}],
    }

    cleaned = app_module.to_jsonable(payload)

    assert cleaned == {
        'nan': None,
        'inf': None,
        'neg_inf': None,
        'finite': 1.25,
        'int': 3,
        'bool': False,
        'none': None,
        'text': 'nan',
        'list': [None, {'deep': [None, 2.0]}],
    }
    # 净化后的对象可以被严格编码（不允许 NaN 的编码器也不会报错）
    assert json.loads(json.dumps(cleaned, allow_nan=False)) == cleaned


@pytest.mark.skipif(not app_module.NUMPY_AVAILABLE, reason='numpy 未安装')
def test_to_jsonable_handles_numpy_non_finite_values():
    np = pytest.importorskip('numpy')

    cleaned = app_module.to_jsonable({
        'array': np.array([np.nan, np.inf, 1.5]),
        'scalar': np.float64(np.nan),
        'integer': np.int64(4),
    })

    assert cleaned['array'] == [None, None, 1.5]
    assert cleaned['scalar'] is None
    assert cleaned['integer'] == 4
