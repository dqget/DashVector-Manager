# -*- coding: utf-8 -*-
"""查询报告导出：有 / 无 query 的 zip 结构、校验、片段超限与脱敏。"""

import io
import json
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402


LOCAL_HEADERS = {'X-DVM-Client': '1'}
DOCS = [
    {'id': 'doc-001', 'score': 0.93, 'fields': {'title': '轻量跑鞋', 'price': 299}},
    {'id': 'doc-002', 'score': 0.88, 'fields': {'title': '竞速跑鞋', 'price': 429}},
]


def make_query(**overrides):
    query = {
        'mode': 'text',
        'input': {
            'text': '红色跑步鞋 轻量',
            'doc_id': None,
            'vector': None,
            'vector_dimension': 1024,
        },
        'filter': "category = 'shoes' AND price > 100",
        'filter_conditions': [
            {'field': 'category', 'operator': '=', 'value_type': 'string', 'value': 'shoes'},
        ],
        'filter_logic': 'and',
        'topk': 10,
        'include_vector': True,
        'embedding': {
            'name': 'qwen-embed',
            'provider': 'dashscope',
            'model': 'text-embedding-v3',
            'dimension': 1024,
        },
        'metric': 'cosine',
        'score_semantics': {'label': '相似度', 'higher_is_better': True, 'percent_0_1': True},
    }
    query.update(overrides)
    return query


@pytest.fixture
def client():
    test_client = app_module.app.test_client()
    test_client.environ_base['HTTP_X_DVM_CLIENT'] = '1'
    return test_client


def export(client, payload):
    resp = client.post('/api/collections/products/docs/export', json=payload,
                       headers=LOCAL_HEADERS)
    return resp


def read_zip(resp):
    assert resp.status_code == 200
    archive = zipfile.ZipFile(io.BytesIO(resp.data))
    return archive, archive.namelist()


def test_export_without_query_keeps_old_structure(client):
    resp = export(client, {
        'docs': DOCS,
        'meta': {'collection': 'products', 'topk': 10, 'source': 'search'},
        'source': 'search',
    })
    archive, names = read_zip(resp)
    assert sorted(names) == ['docs.jsonl', 'meta.json']
    meta = json.loads(archive.read('meta.json'))
    assert meta['source'] == 'search'


def test_export_query_report_files_and_content(client):
    resp = export(client, {
        'docs': DOCS,
        'meta': {'collection': 'products', 'topk': 10, 'source': 'search'},
        'source': 'search',
        'include_vector': True,
        'query': make_query(),
        'snippet': {
            'python': '# DashVector SDK 1.0.23\nprint("ok")\n',
            'curl': 'curl -X POST "https://<DASHVECTOR_ENDPOINT>/v1/collections/products/query"\n',
        },
    })
    archive, names = read_zip(resp)
    assert sorted(names) == sorted([
        'docs.jsonl', 'meta.json', 'query.json', 'README.md',
        'snippet.py', 'snippet.sh',
    ])

    report = json.loads(archive.read('query.json'))
    assert report['report_version'] == 1
    assert report['app_version'] == '1.4.1'
    assert report['collection'] == 'products'
    assert report['query']['mode'] == 'text'
    assert report['query']['input']['text'] == '红色跑步鞋 轻量'
    assert report['query']['input']['doc_id'] is None
    assert report['query']['metric'] == 'cosine'
    assert report['result']['count'] == 2
    assert report['result']['items'][0] == {'id': 'doc-001', 'score': 0.93}
    assert report['files'] == [
        'docs.jsonl', 'meta.json', 'query.json', 'README.md', 'snippet.py', 'snippet.sh',
    ]

    readme = archive.read('README.md').decode('utf-8')
    assert '# 查询报告 · products' in readme
    assert 'text-embedding-v3' in readme
    assert "category = 'shoes'" in readme
    assert '越高越好' in readme
    assert '0~1' in readme
    assert '安全提示' in readme
    assert 'dashvector==1.0.23' in readme

    raw = archive.read('query.json').decode('utf-8') + readme
    for forbidden in ('api_key', 'apikey', 'dashvector-auth-token', 'Authorization'):
        assert forbidden not in raw


def test_snippet_missing_still_generates_report(client):
    resp = export(client, {
        'docs': DOCS,
        'meta': {'collection': 'products'},
        'query': make_query(),
    })
    _, names = read_zip(resp)
    assert 'query.json' in names and 'README.md' in names
    assert 'snippet.py' not in names and 'snippet.sh' not in names


def test_oversized_snippet_is_dropped_with_warning(client):
    resp = export(client, {
        'docs': DOCS,
        'meta': {'collection': 'products'},
        'query': make_query(),
        'snippet': {'python': 'x' * (32 * 1024 + 1), 'curl': 'ok'},
    })
    archive, names = read_zip(resp)
    assert 'snippet.py' not in names and 'snippet.sh' in names
    report = json.loads(archive.read('query.json'))
    assert any('32KB' in item for item in report['warnings'])


def _mode_input_mismatch(query):
    query.update(mode='id')
    query['input'].update(text=None, vector=[0.1])


@pytest.mark.parametrize('mutate,field', [
    (lambda q: q.update(mode='bogus'), 'mode'),
    (lambda q: q.pop('input'), 'input'),
    (lambda q: q['input'].update(text=None), 'vector / doc_id / text'),
    (_mode_input_mismatch, '不匹配'),
    (lambda q: q.update(topk=0), 'topk'),
    (lambda q: q.update(topk=1001), 'topk'),
    (lambda q: q.update(filter='x' * 4097), 'filter'),
    (lambda q: q.update(filter_conditions=[{}] * 21), 'filter_conditions'),
])
def test_invalid_query_returns_400_with_field(client, mutate, field):
    query = make_query()
    mutate(query)
    resp = export(client, {'docs': DOCS, 'meta': {'collection': 'products'}, 'query': query})
    assert resp.status_code == 400
    assert field in resp.get_json()['error']


def test_query_vector_mode_and_result_items_capped(client):
    docs = [{'id': f'doc-{i:04d}', 'score': 1 - i / 10000, 'fields': {}} for i in range(1001)]
    query = make_query(mode='vector', input={
        'text': None, 'doc_id': None, 'vector': [0.1, 0.2, 0.3], 'vector_dimension': 3,
    })
    resp = export(client, {'docs': docs, 'meta': {'collection': 'products'}, 'query': query})
    archive, _ = read_zip(resp)
    report = json.loads(archive.read('query.json'))
    assert report['query']['input']['vector'] == [0.1, 0.2, 0.3]
    assert len(report['result']['items']) == 1000
    assert report['result']['count'] == 1001


def test_export_without_docs_returns_400(client):
    resp = export(client, {'meta': {'collection': 'products'}})
    assert resp.status_code == 400
