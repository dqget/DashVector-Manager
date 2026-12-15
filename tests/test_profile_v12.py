# -*- coding: utf-8 -*-
"""v1.2 第三步：采样画像、向量范数与集合健康检查。"""

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402


LOCAL_HEADERS = {'X-DVM-Client': '1'}


class FakeCollection:
    """记录 query 入参，返回固定的采样文档。"""

    def __init__(self, docs, total_docs=None):
        self.docs = docs
        self.total_docs = total_docs
        self.query_calls = []
        self.insert_calls = []

    def query(self, **kwargs):
        self.query_calls.append(kwargs)
        return self.docs

    def stats(self):
        return {'total_doc_count': self.total_docs}

    def insert(self, docs):
        self.insert_calls.append([doc.id for doc in docs])
        return None

    def upsert(self, docs):
        return None


class FakeClient:
    def __init__(self, docs, dimension=4, total_docs=None):
        self.dimension = dimension
        self.collection = FakeCollection(docs, total_docs)

    def describe(self, name):
        return {'dimension': self.dimension}

    def get(self, name):
        return self.collection


@pytest.fixture(autouse=True)
def isolated_config(monkeypatch, tmp_path):
    """备份目录隔离到临时目录。"""
    monkeypatch.setattr(app_module, 'CONFIG_DIR_OVERRIDE', str(tmp_path / 'config'))
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path / 'app-root'))
    with app_module._import_lock:
        app_module._import_sessions.clear()
    yield tmp_path
    with app_module._import_lock:
        app_module._import_sessions.clear()


@pytest.fixture
def client():
    return app_module.app.test_client()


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


def make_docs(vectors, fields=None):
    return [
        {
            'id': f'doc-{i}',
            'vector': vec,
            'fields': (fields[i] if fields else {'idx': i}),
        }
        for i, vec in enumerate(vectors)
    ]


def profile_of(client, collection='c1', query=''):
    resp = client.get(f'/api/collections/{collection}/profile{query}')
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return resp.get_json()


def field_by_name(data, name):
    for item in data['fields']:
        if item['field'] == name:
            return item
    raise AssertionError(f'字段 {name} 不在画像中')


def rule_by_id(data, rule_id):
    for rule in data['health']['rules']:
        if rule['id'] == rule_id:
            return rule
    raise AssertionError(f'规则 {rule_id} 不存在')


# ============================================================
#  A. 字段画像：精确值、空值率、Top5 排序、数值分位
# ============================================================

def test_field_profile_exact_values(client, connect):
    docs = [
        {'id': 'd0', 'vector': [1.0, 0.0], 'fields': {'age': 20, 'tag': 'a', 'opt': 1}},
        {'id': 'd1', 'vector': [0.0, 1.0], 'fields': {'age': 30, 'tag': 'b'}},
        {'id': 'd2', 'vector': [1.0, 1.0], 'fields': {'age': None, 'tag': 'a'}},
        {'id': 'd3', 'vector': [2.0, 0.0], 'fields': {'age': 40, 'tag': 'a'}},
    ]
    connect(docs, dimension=2)

    data = profile_of(client)
    assert data['sample_size'] == 4
    assert data['estimated'] is True

    age = field_by_name(data, 'age')
    assert age['non_null_count'] == 3
    assert age['null_count'] == 1
    assert age['null_rate'] == 0.25
    assert age['type_distribution'] == [{'type': 'number', 'count': 3, 'ratio': 1.0}]
    assert [(item['value'], item['count']) for item in age['top_values']] == [
        (20, 1), (30, 1), (40, 1),
    ]
    assert age['numeric']['min'] == 20.0
    assert age['numeric']['max'] == 40.0
    assert age['numeric']['median'] == 30.0
    assert age['numeric']['p25'] == 25.0
    assert age['numeric']['p75'] == 35.0
    assert age['numeric']['p90'] == 38.0

    tag = field_by_name(data, 'tag')
    assert tag['null_rate'] == 0.0
    assert tag['distinct_count'] == 2
    assert tag['top_values'][0] == {'value': 'a', 'count': 3, 'ratio': 0.75}
    assert tag['numeric'] is None

    # 只在 1 条文档里出现的字段：其余 3 条都算空值
    opt = field_by_name(data, 'opt')
    assert opt['null_count'] == 3
    assert opt['null_rate'] == 0.75


def test_field_type_distribution_and_top5_limit(client, connect):
    docs = [
        {
            'id': f'd{i}',
            'vector': [1.0, 0.0],
            'fields': {'mixed': value},
        }
        for i, value in enumerate([1, 'x', True, [1, 2], {'k': 1}, 'x'])
    ]
    connect(docs, dimension=2)

    data = profile_of(client)
    mixed = field_by_name(data, 'mixed')

    # 类型分布按数量倒序，同数量按类型名排序；占比相对非空值
    assert {item['type']: item['count'] for item in mixed['type_distribution']} == {
        'number': 1, 'string': 2, 'boolean': 1, 'list': 1, 'object': 1,
    }
    assert all(item['ratio'] == round(item['count'] / 6, 6)
               for item in mixed['type_distribution'])

    assert mixed['top_values'][0] == {'value': 'x', 'count': 2, 'ratio': round(2 / 6, 6)}
    assert len(mixed['top_values']) <= app_module.PROFILE_TOP_VALUES == 5


def test_top_values_are_ranked_by_count_then_value(client, connect):
    values = ['a'] * 6 + ['b'] * 3 + ['c'] * 2 + ['d', 'e', 'f']
    docs = [
        {'id': f'd{i}', 'vector': [1.0, 0.0], 'fields': {'tag': value}}
        for i, value in enumerate(values)
    ]
    connect(docs, dimension=2)

    data = profile_of(client)
    tag = field_by_name(data, 'tag')

    assert [item['value'] for item in tag['top_values']] == ['a', 'b', 'c', 'd', 'e']
    assert [item['count'] for item in tag['top_values']] == [6, 3, 2, 1, 1]


def test_profile_uses_same_sampling_context_as_docs(client, connect):
    fake = connect(make_docs([[1.0, 0.0], [0.0, 1.0], [1.0, 1.0]]), dimension=2)

    docs_data = client.get('/api/collections/c1/docs?topk=3&seed=4242').get_json()
    profile_data = client.get('/api/collections/c1/profile?topk=3&seed=4242').get_json()

    assert profile_data['seed'] == docs_data['seed'] == 4242
    assert profile_data['topk'] == docs_data['topk'] == 3
    assert fake.collection.query_calls[0]['vector'] == fake.collection.query_calls[1]['vector']
    assert profile_data['sample_size'] == len(docs_data['docs']) == 3


# ============================================================
#  B. 向量维度与范数
# ============================================================

def test_dimension_mismatch_is_detected(client, connect):
    docs = [
        {'id': 'ok', 'vector': [1.0, 2.0, 3.0], 'fields': {}},
        {'id': 'short', 'vector': [1.0, 2.0], 'fields': {}},
        {'id': 'long', 'vector': [1.0, 2.0, 3.0, 4.0], 'fields': {}},
    ]
    connect(docs, dimension=3)

    data = profile_of(client)
    assert data['dimension_check']['declared'] == 3
    assert data['dimension_check']['observed'] == [2, 3, 4]
    assert data['dimension_check']['consistent'] is False

    rule = rule_by_id(data, 'dimension_mismatch')
    assert rule['available'] is True
    assert rule['hit_count'] == 2
    assert sorted(rule['sample_ids']) == ['long', 'short']
    assert data['health']['ok'] is False


def test_norm_distribution_stats_and_histogram(client, connect):
    docs = [
        {'id': 'a', 'vector': [3.0, 4.0], 'fields': {}},
        {'id': 'b', 'vector': [0.0, 1.0], 'fields': {}},
        {'id': 'c', 'vector': [0.0, 2.0], 'fields': {}},
    ]
    connect(docs, dimension=2)

    data = profile_of(client)
    norm = data['vector']['norm']
    assert norm['available'] is True
    assert norm['count'] == 3
    assert norm['min'] == 1.0
    assert norm['median'] == 2.0
    assert norm['max'] == 5.0
    assert sum(item['count'] for item in norm['bins']) == 3
    assert norm['zero_count'] == 0
    assert norm['non_finite_count'] == 0


def test_zero_vector_and_non_finite_are_flagged(client, connect):
    docs = [
        {'id': 'zero', 'vector': [0.0, 0.0], 'fields': {}},
        {'id': 'nan', 'vector': [float('nan'), 1.0], 'fields': {}},
        {'id': 'inf', 'vector': [float('inf'), 1.0], 'fields': {}},
        {'id': 'ok', 'vector': [3.0, 4.0], 'fields': {}},
    ]
    connect(docs, dimension=2)

    data = profile_of(client)
    norm = data['vector']['norm']
    assert norm['zero_count'] == 1
    assert norm['non_finite_count'] == 2
    assert norm['count'] == 2      # 零向量范数 0 属于有限值，仍计入范数分布

    rule = rule_by_id(data, 'invalid_vectors')
    assert rule['hit_count'] == 3
    assert sorted(rule['sample_ids']) == ['inf', 'nan', 'zero']
    assert data['health']['ok'] is False

    # NaN/Inf 不能漏进 JSON：响应体里不允许出现裸 NaN / Infinity 字面量
    raw = client.get('/api/collections/c1/profile').get_data(as_text=True)
    assert ': NaN' not in raw
    assert ': Infinity' not in raw
    assert ': -Infinity' not in raw


# ============================================================
#  C. 健康检查：空值率、近重复
# ============================================================

def test_critical_field_null_rate_rule_hits(client, connect):
    docs = [
        {'id': f'd{i}', 'vector': [1.0, float(i)], 'fields': {'content': value}}
        for i, value in enumerate(['x', None, 'y', None, 'z'])
    ]
    connect(docs, dimension=2)

    data = profile_of(client)
    rule = rule_by_id(data, 'critical_null_rate')
    assert rule['available'] is True
    assert rule['threshold'] == app_module.PROFILE_NULL_RATE_THRESHOLD
    # content 空值率 2/5 = 40% > 30%，命中 2 条
    assert rule['hit_count'] == 2
    assert sorted(rule['sample_ids']) == ['d1', 'd3']
    assert [item['field'] for item in rule['details']['violating_fields']] == ['content']
    assert rule['details']['violating_fields'][0]['null_rate'] == 0.4


def test_critical_fields_can_be_overridden_by_query(client, connect):
    docs = [
        {'id': f'd{i}', 'vector': [1.0, float(i)], 'fields': {'tag': value, 'content': 'ok'}}
        for i, value in enumerate([None, None, 'x'])
    ]
    connect(docs, dimension=2)

    default = profile_of(client)
    assert rule_by_id(default, 'critical_null_rate')['hit_count'] == 0

    override = profile_of(client, query='?critical_fields=tag')
    rule = rule_by_id(override, 'critical_null_rate')
    assert rule['details']['critical_fields'] == ['tag']
    assert rule['hit_count'] == 2


def test_near_duplicate_pairs_are_reported(client, connect):
    docs = [
        {'id': 'a', 'vector': [1.0, 0.0, 0.0], 'fields': {}},
        {'id': 'b', 'vector': [2.0, 0.0, 0.0], 'fields': {}},
        {'id': 'c', 'vector': [0.0, 1.0, 0.0], 'fields': {}},
    ]
    connect(docs, dimension=3)

    data = profile_of(client)
    near = data['vector']['near_duplicate']
    assert near['available'] is True
    assert near['compared_count'] == 3
    assert near['pairs'][0]['a'] == 'a'
    assert near['pairs'][0]['b'] == 'b'
    assert near['pairs'][0]['similarity'] == 1.0
    assert near['hit_count'] == 2
    assert near['degraded'] is False

    rule = rule_by_id(data, 'near_duplicate_vectors')
    assert rule['hit_count'] == 2
    assert sorted(rule['sample_ids']) == ['a', 'b']


def test_near_duplicate_degrades_over_limit(client, connect, monkeypatch):
    monkeypatch.setattr(app_module, 'NEAR_DUP_FULL_LIMIT', 4)
    docs = [
        {'id': f'd{i}', 'vector': [1.0, float(i), 0.0], 'fields': {}}
        for i in range(10)
    ]
    connect(docs, dimension=3)

    data = profile_of(client)
    near = data['vector']['near_duplicate']
    assert near['degraded'] is True
    assert near['compared_count'] == 4
    assert '降级' in near['degraded_reason']
    assert rule_by_id(data, 'near_duplicate_vectors')['details']['degraded'] is True


# ============================================================
#  D. 样本不足 / 无采样：不崩，返回"不可用"
# ============================================================

def test_empty_sample_returns_unavailable(client, connect):
    connect([], dimension=2, total_docs=0)

    data = profile_of(client)
    assert data['available'] is False
    assert data['unavailable_reason'] == 'no_sample'
    assert data['sample_size'] == 0
    assert data['fields'] == []
    assert data['vector']['norm']['available'] is False
    assert data['vector']['norm']['min'] is None
    assert data['vector']['near_duplicate']['available'] is False
    assert data['health']['available'] is False
    assert data['health']['ok'] is None
    assert all(rule['available'] is False for rule in data['health']['rules'])
    assert all(rule['hit_count'] is None for rule in data['health']['rules'])


def test_single_sample_returns_insufficient(client, connect):
    connect(make_docs([[1.0, 2.0]]), dimension=2)

    data = profile_of(client)
    assert data['available'] is False
    assert data['unavailable_reason'] == 'insufficient_sample'
    assert data['sample_size'] == 1
    assert data['estimated'] is True


def test_sample_size_is_present_in_every_section(client, connect):
    connect([
        {'id': 'a', 'vector': [1.0, 0.0], 'fields': {'n': 1}},
        {'id': 'b', 'vector': [0.0, 1.0], 'fields': {'n': 2}},
    ], dimension=2)

    data = profile_of(client)
    assert data['sample_size'] == 2
    assert data['dimension_check']['sample_size'] == 2
    assert data['vector']['norm']['sample_size'] == 2
    assert data['vector']['near_duplicate']['sample_size'] == 2
    assert all(item['sample_size'] == 2 for item in data['fields'])
    assert all(rule['sample_size'] == 2 for rule in data['health']['rules'])


def test_profile_requires_connection(client, disconnect):
    resp = client.get('/api/collections/c1/profile')
    assert resp.status_code == 401


@pytest.mark.parametrize('query', ['?seed=abc', '?seed=-1', '?filter=bad%%20expr'])
def test_profile_rejects_bad_params(client, connect, query):
    fake = connect(make_docs([[1.0, 0.0]]), dimension=2)

    resp = client.get(f'/api/collections/c1/profile{query}')

    assert resp.status_code == 400
    assert fake.collection.query_calls == []


# ============================================================
#  E. 恢复接口：目标集合必须与备份元信息一致
# ============================================================

def test_restore_rejects_collection_mismatch(client, connect):
    fake = connect([], dimension=2)
    backup = app_module.write_delete_backup('c1', [
        {'id': 'a', 'vector': [1.0, 2.0], 'fields': {'title': 'hello'}},
    ])

    resp = client.post(
        f'/api/backups/{backup["filename"]}/restore',
        json={'collection': 'c2'},
        headers=LOCAL_HEADERS,
    )

    assert resp.status_code == 400
    assert '不一致' in resp.get_json()['error']
    assert fake.collection.insert_calls == []


def test_restore_accepts_matching_collection(client, connect):
    fake = connect([], dimension=2)
    backup = app_module.write_delete_backup('c1', [
        {'id': 'a', 'vector': [1.0, 2.0], 'fields': {'title': 'hello'}},
    ])

    resp = client.post(
        f'/api/backups/{backup["filename"]}/restore',
        json={'collection': 'c1'},
        headers=LOCAL_HEADERS,
    )

    assert resp.status_code == 200
    assert resp.get_json()['submitted'] == 1
    assert fake.collection.insert_calls == [['a']]


def test_restore_without_collection_uses_backup_meta(client, connect):
    fake = connect([], dimension=2)
    backup = app_module.write_delete_backup('c1', [
        {'id': 'a', 'vector': [1.0, 2.0], 'fields': {}},
    ])

    resp = client.post(
        f'/api/backups/{backup["filename"]}/restore',
        json={},
        headers=LOCAL_HEADERS,
    )

    assert resp.status_code == 200
    assert resp.get_json()['collection'] == 'c1'
    assert fake.collection.insert_calls == [['a']]


# ============================================================
#  F. 性能：500 × 1536 的画像 + 范数 + 近重复
# ============================================================

@pytest.mark.skipif(not app_module.NUMPY_AVAILABLE, reason='numpy 未安装')
def test_profile_performance_500_by_1536():
    rng = app_module.np.random.RandomState(20240101)
    matrix = rng.random_sample((500, 1536))
    docs = [
        {
            'id': f'doc-{i}',
            'vector': [float(v) for v in matrix[i]],
            'fields': {
                'idx': i,
                'tag': f'tag-{i % 7}',
                'score': float(i % 100) / 100,
                'title': f'title-{i}',
                'empty': None if i % 3 else 'x',
            },
        }
        for i in range(500)
    ]

    started = time.perf_counter()
    profile = app_module.build_collection_profile(docs, 1536)
    elapsed = time.perf_counter() - started

    assert profile['sample_size'] == 500
    assert profile['available'] is True
    assert profile['vector']['norm']['count'] == 500
    assert profile['vector']['near_duplicate']['compared_count'] == 500
    # 宽松阈值，避免 CI 抖动；实测远低于该值
    assert elapsed < 1.5, f'画像耗时 {elapsed:.3f}s 超过 1.5s'
