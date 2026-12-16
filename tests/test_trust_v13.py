# -*- coding: utf-8 -*-
"""v1.3.0 可信度修正：统一采样上下文、metric 语义、dtype 校验、空态归因。"""

import sys
from pathlib import Path

import pytest
from flask.testing import FlaskClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402

TEMPLATE_PATH = Path(__file__).resolve().parents[1] / 'templates' / 'index.html'


class FakeCollection:
    def __init__(self, docs, total_docs=None, stats_error=False):
        self.docs = docs
        self.total_docs = total_docs
        self.stats_error = stats_error
        self.query_calls = []

    def query(self, **kwargs):
        self.query_calls.append(kwargs)
        return self.docs

    def stats(self):
        if self.stats_error:
            raise RuntimeError('stats unavailable')
        return {'total_doc_count': self.total_docs}

    def fetch(self, ids):
        wanted = set(ids)
        return [doc for doc in self.docs if doc.get('id') in wanted]


class FakeClient:
    def __init__(self, docs, dimension=2, total_docs=None, stats_error=False,
                 metric='cosine'):
        self.dimension = dimension
        self.metric = metric
        self.collection = FakeCollection(docs, total_docs, stats_error)
        self.create_calls = []

    def describe(self, name):
        return {'dimension': self.dimension, 'metric': self.metric, 'dtype': 'Float'}

    def get(self, name):
        return self.collection

    def list(self):
        return ['c1']

    def create(self, **kwargs):
        self.create_calls.append(kwargs)
        return {'message': 'ok'}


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
    def _connect(docs, dimension=2, total_docs=None, stats_error=False,
                 metric='cosine'):
        fake = FakeClient(docs, dimension, total_docs, stats_error, metric)
        monkeypatch.setattr(app_module.ConnectionState, 'client', fake)
        return fake
    return _connect


def make_docs(vectors):
    return [
        {'id': f'doc-{i}', 'vector': vec, 'fields': {'idx': i}}
        for i, vec in enumerate(vectors)
    ]


# ============================================================
#  1. 统一采样上下文
# ============================================================

def test_build_sample_context_is_stable_and_method_independent():
    first = app_module.build_sample_context('c1', 10, 'age > 18', 42, 'docs')
    second = app_module.build_sample_context('c1', 10, ' age > 18 ', 42, 'profile')

    assert first['context_key'] == second['context_key']
    assert first['collection'] == 'c1'
    assert first['topk'] == 10
    assert first['filter'] == 'age > 18'
    assert first['seed'] == 42
    assert first['method'] == 'docs'


@pytest.mark.parametrize('changed', [
    dict(collection='c2'),
    dict(topk=11),
    dict(filter_cond='age > 20'),
    dict(seed=43),
])
def test_build_sample_context_key_changes_with_each_input(changed):
    base = app_module.build_sample_context('c1', 10, 'age > 18', 42, 'docs')
    args = {
        'collection': 'c1',
        'topk': 10,
        'filter_cond': 'age > 18',
        'seed': 42,
        'method': 'docs',
    }
    args.update(changed)

    assert app_module.build_sample_context(**args)['context_key'] != base['context_key']


@pytest.mark.skipif(not app_module.NUMPY_AVAILABLE, reason='numpy 未安装')
def test_profile_and_docs_share_context_key_sample_ids(client, connect):
    fake = connect(make_docs([[1.0, 0.0], [0.0, 1.0], [1.0, 1.0]]), dimension=2)

    docs_data = client.get(
        '/api/collections/c1/docs?topk=3&filter=age%20%3E%2018&seed=4242'
    ).get_json()
    profile_data = client.get(
        '/api/collections/c1/profile?topk=3&filter=age%20%3E%2018&seed=4242'
    ).get_json()

    assert docs_data['context_key'] == profile_data['context_key']
    assert docs_data['seed'] == profile_data['seed'] == 4242
    assert docs_data['topk'] == profile_data['topk'] == 3
    assert docs_data['filter'] == profile_data['filter'] == 'age > 18'
    assert profile_data['sample_size'] == docs_data['count'] == 3
    assert [d['id'] for d in docs_data['docs']] == [
        'doc-0', 'doc-1', 'doc-2'
    ]
    # 两条路径用同一个中心向量，才是同一批采样
    assert fake.collection.query_calls[0]['vector'] == fake.collection.query_calls[1]['vector']


@pytest.mark.skipif(not app_module.NUMPY_AVAILABLE, reason='numpy 未安装')
def test_visualize_accepts_filter_and_echoes_context(client, connect):
    fake = connect(make_docs([[0.0, 0.0], [1.0, 0.0], [2.0, 1.0]]), dimension=2)

    data = client.get(
        '/api/collections/c1/visualize?topk=2&seed=7&filter=age%20%3E%2018'
    ).get_json()

    assert data['filter'] == 'age > 18'
    assert data['seed'] == 7
    assert data['context_key']
    assert fake.collection.query_calls[0]['filter'] == 'age > 18'


# ============================================================
#  2. metric 分数语义
# ============================================================

def test_describe_metric_semantics_cosine():
    assert app_module.describe_metric_semantics('cosine') == {
        'label': '相似度',
        'higher_is_better': True,
        'percent_0_1': True,
    }


def test_describe_metric_semantics_euclidean():
    assert app_module.describe_metric_semantics('euclidean') == {
        'label': '欧氏距离',
        'higher_is_better': False,
        'percent_0_1': False,
    }


def test_describe_metric_semantics_dotproduct():
    assert app_module.describe_metric_semantics('dotproduct') == {
        'label': '内积得分',
        'higher_is_better': True,
        'percent_0_1': False,
    }


def test_describe_metric_semantics_unknown_is_not_similarity_percent():
    semantics = app_module.describe_metric_semantics('hamming')
    assert semantics['label'] == 'hamming'
    assert semantics['percent_0_1'] is False
    assert semantics['higher_is_better'] is None


@pytest.mark.parametrize('metric,label,percent', [
    ('cosine', '相似度', True),
    ('euclidean', '欧氏距离', False),
    ('dotproduct', '内积得分', False),
])
def test_query_returns_metric_contract(client, connect, metric, label, percent):
    connect(make_docs([[0.0, 0.0], [1.0, 0.0]]), dimension=2, metric=metric)

    data = client.post(
        '/api/collections/c1/query',
        json={'vector': [0.1, 0.2], 'topk': 2},
    ).get_json()

    assert data['metric'] == metric
    assert data['score_semantics'] == {
        'label': label,
        'higher_is_better': metric != 'euclidean',
        'percent_0_1': percent,
    }


def test_non_cosine_scores_are_not_percentages(client, connect):
    connect(make_docs([[0.0, 0.0], [1.0, 0.0]]), dimension=2, metric='euclidean')

    data = client.post(
        '/api/collections/c1/query',
        json={'vector': [0.1, 0.2]},
    ).get_json()

    assert data['score_semantics']['percent_0_1'] is False
    assert data['score_semantics']['label'] == '欧氏距离'


# ============================================================
#  3. dtype 不再静默降级
# ============================================================

def test_create_collection_rejects_unknown_dtype(client, connect):
    fake = connect([], dimension=2)

    resp = client.post(
        '/api/collections',
        json={'name': 'c2', 'dimension': 2, 'dtype': 'Binary'},
    )

    assert resp.status_code == 400
    message = resp.get_json()['error']
    assert 'Binary' in message
    for supported in app_module.COLLECTION_DTYPE_MAP:
        assert supported in message
    assert fake.create_calls == []


def test_create_collection_accepts_supported_dtype(client, connect):
    fake = connect([], dimension=2)

    resp = client.post(
        '/api/collections',
        json={'name': 'c2', 'dimension': 2, 'metric': 'cosine', 'dtype': 'Float'},
    )

    assert resp.status_code == 200
    assert fake.create_calls[0]['dtype'] is float


def test_create_collection_omits_dtype_when_not_provided(client, connect):
    fake = connect([], dimension=2)

    resp = client.post(
        '/api/collections',
        json={'name': 'c2', 'dimension': 2},
    )

    assert resp.status_code == 200
    assert 'dtype' not in fake.create_calls[0]


# ============================================================
#  4. 精确检索不假装有 seed
# ============================================================

def test_query_ignores_seed_and_echoes_exact_contract(client, connect):
    fake = connect(make_docs([[0.0, 0.0], [1.0, 0.0]]), dimension=2)

    resp = client.post(
        '/api/collections/c1/query',
        json={'vector': [0.1, 0.2], 'topk': 2, 'seed': 'not-a-number'},
    )

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['seed'] is None
    assert data['sampled'] is False
    assert data['method'] == 'exact_query'
    assert data['context_key']
    assert fake.collection.query_calls[0]['vector'] == [0.1, 0.2]


# ============================================================
#  5. 空态归因：unknown / 可视化结构化空态
# ============================================================

def test_classify_docs_empty_reason_unknown_when_stats_fail():
    collection = FakeCollection([], total_docs=None, stats_error=True)

    assert app_module.classify_docs_empty_reason(collection, None, 0) == 'unknown'


def test_classify_docs_empty_reason_keeps_other_cases():
    failing = FakeCollection([], stats_error=True)
    empty = FakeCollection([], total_docs=0)
    non_empty = FakeCollection([], total_docs=10)

    assert app_module.classify_docs_empty_reason(failing, 'age > 18', 0) == 'filter_no_match'
    assert app_module.classify_docs_empty_reason(empty, None, 0) == 'collection_empty'
    assert app_module.classify_docs_empty_reason(non_empty, None, 0) == 'sample_no_hit'
    assert app_module.classify_docs_empty_reason(empty, None, 3) is None


def test_docs_empty_reason_unknown(client, connect):
    connect([], dimension=2, stats_error=True)

    data = client.get('/api/collections/c1/docs').get_json()

    assert data['empty_reason'] == 'unknown'
    assert data['context_key']


@pytest.mark.skipif(not app_module.NUMPY_AVAILABLE, reason='numpy 未安装')
def test_visualize_empty_collection_is_structured_200(client, connect):
    connect([], dimension=2, total_docs=0)

    resp = client.get('/api/collections/c1/visualize?topk=10&seed=5')

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['points'] == []
    assert data['empty_reason'] == 'collection_empty'
    assert data['seed'] == 5
    assert data['topk'] == 10
    assert data['context_key']
    assert data['sampled'] is True


@pytest.mark.skipif(not app_module.NUMPY_AVAILABLE, reason='numpy 未安装')
def test_visualize_single_vector_is_structured_200(client, connect):
    connect([{'id': 'only', 'vector': [1.0, 2.0], 'fields': {}}], dimension=2)

    resp = client.get('/api/collections/c1/visualize?seed=5')

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['points'] == []
    assert data['empty_reason'] == 'insufficient_vectors'
    assert data['sample_count'] == 1
    assert data['vector_count'] == 1


@pytest.mark.skipif(not app_module.NUMPY_AVAILABLE, reason='numpy 未安装')
def test_visualize_filter_no_match_is_structured_200(client, connect):
    fake = connect([], dimension=2, total_docs=10)

    resp = client.get('/api/collections/c1/visualize?filter=age%20%3E%2018')

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['points'] == []
    assert data['empty_reason'] == 'filter_no_match'
    assert data['filter'] == 'age > 18'
    assert fake.collection.query_calls[0]['filter'] == 'age > 18'


@pytest.mark.skipif(not app_module.NUMPY_AVAILABLE, reason='numpy 未安装')
def test_visualize_unknown_when_stats_fail(client, connect):
    connect([], dimension=2, stats_error=True)

    data = client.get('/api/collections/c1/visualize?seed=9').get_json()

    assert data['points'] == []
    assert data['empty_reason'] == 'unknown'


# ============================================================
#  6. 前端契约（静态检查关键文案 / 移除 seed 与 Binary）
# ============================================================

def test_frontend_removes_search_seed_and_binary_dtype():
    html = TEMPLATE_PATH.read_text(encoding='utf-8')

    assert 'id="search-seed"' not in html
    assert 'Binary' not in html
    assert "COLLECTION_DTYPE_OPTIONS" in html
    assert "['Float'" in html and "['Integer'" in html and "['Float32'" in html


def test_frontend_sampling_copy_contract():
    html = TEMPLATE_PATH.read_text(encoding='utf-8')

    assert '重放当前采样' in html
    assert '换一批' in html
    assert '用当前视图重算画像' in html
    assert '画像基于旧采样' in html
    assert '本次采样为空，且无法读取集合总数' in html
    assert '这不代表集合为空' in html
    assert '向量未保存' in html
    assert '按 ID 找相似（近邻）' in html
    assert '要精确取回文档请用文档页的按 ID 取回' in html
    assert '按 ID 取回' in html
