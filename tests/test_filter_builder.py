# -*- coding: utf-8 -*-
"""过滤表达式构造器单元测试：拼接、字段/值校验、接口透传。"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402
from app import (  # noqa: E402
    FilterExpressionError,
    build_filter_condition,
    build_filter_expression,
    validate_filter_expression,
    validate_filter_field,
)


LOCAL_HEADERS = {'X-DVM-Client': '1'}


# ============================================================
#  表达式拼接
# ============================================================

def test_single_string_condition():
    expr = build_filter_expression([
        {'field': 'name', 'operator': '=', 'value': 'lisi'}
    ])
    assert expr == 'name = "lisi"'


def test_condition_value_types():
    assert build_filter_condition('age', '>', '18', 'number') == 'age > 18'
    assert build_filter_condition('age', '>=', 18.0, 'number') == 'age >= 18'
    assert build_filter_condition('male', '=', True, 'boolean') == 'male = true'
    assert build_filter_condition('male', '!=', 'false', 'boolean') == 'male != false'


def test_multiple_conditions_with_and():
    expr = build_filter_expression([
        {'field': 'age', 'operator': '>', 'value': 18, 'value_type': 'number'},
        {'field': 'male', 'operator': '=', 'value': True, 'value_type': 'boolean'},
    ], logic='and')
    assert expr == '(age > 18 and male = true)'


def test_multiple_conditions_with_or():
    expr = build_filter_expression([
        {'field': 'age', 'operator': '<', 'value': 10, 'value_type': 'number'},
        {'field': 'age', 'operator': '>', 'value': 30, 'value_type': 'number'},
    ], logic='OR')
    assert expr == '(age < 10 or age > 30)'


def test_empty_conditions_produce_empty_expression():
    assert build_filter_expression([]) == ''
    assert build_filter_expression(None) == ''
    assert build_filter_expression([], logic='or') == ''


def test_like_operator_and_escaping():
    assert build_filter_expression([
        {'field': 'name', 'operator': 'like', 'value': 'li%'}
    ]) == 'name like "li%"'

    # 双引号和反斜杠需要转义，避免破坏表达式结构
    assert build_filter_condition('name', '=', 'he said "hi"') == 'name = "he said \\"hi\\""'
    assert build_filter_condition('path', '=', 'C:\\tmp') == 'path = "C:\\\\tmp"'


def test_list_values():
    # in / not in 默认按字符串列表处理，也支持逗号分隔字符串
    assert build_filter_expression([
        {'field': 'name', 'operator': 'in', 'value': 'lisi, zhangsan'}
    ]) == 'name in ("lisi", "zhangsan")'

    assert build_filter_condition(
        'age', 'not in', [10, '20'], 'number_list'
    ) == 'age not in (10, 20)'


# ============================================================
#  字段名 / 运算符 / 值校验
# ============================================================

@pytest.mark.parametrize('field', ['', '   ', '1age', 'user-name', 'and', '字段', 'a' * 129])
def test_invalid_field_names(field):
    assert validate_filter_field(field) is not None
    with pytest.raises(FilterExpressionError):
        build_filter_condition(field, '=', 'x')


@pytest.mark.parametrize('field', ['age', '_age', 'user_name', 'a1'])
def test_valid_field_names(field):
    assert validate_filter_field(field) is None


@pytest.mark.parametrize('operator', ['==', '', 'contains', None])
def test_invalid_operators(operator):
    with pytest.raises(FilterExpressionError):
        build_filter_condition('age', operator, 1, 'number')


def test_value_type_mismatch():
    with pytest.raises(FilterExpressionError):
        build_filter_condition('name', 'like', 1, 'number')
    with pytest.raises(FilterExpressionError):
        build_filter_condition('name', 'in', 'a,b', 'string')
    with pytest.raises(FilterExpressionError):
        build_filter_condition('name', '=', 'a,b', 'string_list')
    with pytest.raises(FilterExpressionError):
        build_filter_condition('male', '>', True, 'boolean')


def test_invalid_values():
    with pytest.raises(FilterExpressionError):
        build_filter_condition('age', '>', 'abc', 'number')
    with pytest.raises(FilterExpressionError):
        build_filter_condition('male', '=', 'yes', 'boolean')
    with pytest.raises(FilterExpressionError):
        build_filter_condition('name', 'in', '', 'string_list')
    with pytest.raises(FilterExpressionError):
        build_filter_condition('name', '=', 'line\nbreak', 'string')


def test_too_many_conditions():
    conditions = [
        {'field': f'f{i}', 'operator': '=', 'value': 'x'}
        for i in range(app_module.FILTER_MAX_CONDITIONS + 1)
    ]
    with pytest.raises(FilterExpressionError):
        build_filter_expression(conditions)


def test_invalid_logic():
    with pytest.raises(FilterExpressionError):
        build_filter_expression([
            {'field': 'age', 'operator': '>', 'value': 1, 'value_type': 'number'}
        ], logic='xor')


# ============================================================
#  最终表达式基础校验
# ============================================================

def test_validate_expression_accepts_valid_input():
    assert validate_filter_expression('') is None
    assert validate_filter_expression(None) is None
    assert validate_filter_expression('age > 18 and male = true') is None
    assert validate_filter_expression('(age > 18 or age < 10) and name = "lisi"') is None
    assert validate_filter_expression("name like 'li%'") is None


def test_validate_expression_rejects_broken_syntax():
    assert '括号' in validate_filter_expression('(age > 18')
    assert '括号' in validate_filter_expression('age > 18)')
    assert '引号' in validate_filter_expression('name = "lisi')
    assert '运算符' in validate_filter_expression('age')
    assert validate_filter_expression(123) == '过滤表达式必须是字符串'


# ============================================================
#  接口：/api/filter/build 与 filter 参数透传
# ============================================================

class FakeCollection:
    def __init__(self):
        self.last_query_kwargs = None

    def query(self, **kwargs):
        self.last_query_kwargs = kwargs
        return []


class FakeClient:
    def __init__(self):
        self.collection = FakeCollection()

    def describe(self, name):
        return {'dimension': 4}

    def get(self, name):
        return self.collection


@pytest.fixture
def client():
    return app_module.app.test_client()


@pytest.fixture
def fake_client(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(app_module.ConnectionState, 'client', fake)
    return fake


def test_build_filter_endpoint(client):
    resp = client.post('/api/filter/build', json={
        'conditions': [
            {'field': 'age', 'operator': '>', 'value': 18, 'value_type': 'number'},
            {'field': 'name', 'operator': '=', 'value': 'lisi', 'value_type': 'string'},
        ],
        'logic': 'and'
    }, headers=LOCAL_HEADERS)
    assert resp.status_code == 200
    data = resp.get_json()
    assert data['valid'] is True
    assert data['expression'] == '(age > 18 and name = "lisi")'


def test_build_filter_endpoint_returns_error(client):
    resp = client.post('/api/filter/build', json={
        'conditions': [{'field': '1bad', 'operator': '=', 'value': 'x'}]
    }, headers=LOCAL_HEADERS)
    assert resp.status_code == 400
    data = resp.get_json()
    assert data['valid'] is False
    assert '字段名' in data['error']


def test_build_filter_endpoint_empty(client):
    resp = client.post('/api/filter/build', json={'conditions': []}, headers=LOCAL_HEADERS)
    assert resp.status_code == 200
    assert resp.get_json()['expression'] == ''


def test_docs_endpoint_passes_filter(client, fake_client):
    resp = client.get('/api/collections/c1/docs', query_string={'filter': 'age > 18'})

    assert resp.status_code == 200
    assert fake_client.collection.last_query_kwargs['filter'] == 'age > 18'


def test_docs_endpoint_rejects_invalid_filter(client, fake_client):
    resp = client.get('/api/collections/c1/docs', query_string={'filter': '(age > 18'})

    assert resp.status_code == 400
    assert fake_client.collection.last_query_kwargs is None


def test_query_endpoint_passes_filter(client, fake_client):
    resp = client.post('/api/collections/c1/query', json={
        'vector': [0.1, 0.2, 0.3, 0.4],
        'filter': 'age > 18 and male = true'
    }, headers=LOCAL_HEADERS)

    assert resp.status_code == 200
    assert fake_client.collection.last_query_kwargs['filter'] == 'age > 18 and male = true'


def test_query_endpoint_rejects_invalid_filter(client, fake_client):
    resp = client.post('/api/collections/c1/query', json={
        'vector': [0.1, 0.2, 0.3, 0.4],
        'filter': 'age >'
    }, headers=LOCAL_HEADERS)

    assert resp.status_code == 400
    assert fake_client.collection.last_query_kwargs is None
