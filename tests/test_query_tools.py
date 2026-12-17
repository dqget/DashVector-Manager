# -*- coding: utf-8 -*-
"""执行前端 query-tools.js 纯函数：片段生成、转义、查询报告与预设存储。"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS_JS = ROOT / 'static' / 'components' / 'query' / 'query-tools.js'
NODE = shutil.which('node') or shutil.which('nodejs')

pytestmark = pytest.mark.skipif(NODE is None, reason='需要 node 执行前端纯函数模块')

RUNNER = r"""
const fs = require('fs');
const mod = require(process.argv[1]);
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
function storage() {
    const data = input.store
        ? (typeof input.store === 'string' ? JSON.parse(input.store) : input.store)
        : {};
    return {
        getItem(key) { return Object.prototype.hasOwnProperty.call(data, key) ? data[key] : null; },
        setItem(key, value) {
            if (input.failOnSet) throw new Error('quota exceeded');
            data[key] = value;
        },
        dump() { return data; }
    };
}
const st = storage();
function run() {
    switch (input.op) {
        case 'buildSnippet': return mod.buildSnippet(input.args);
        case 'buildQueryReport': return mod.buildQueryReport(input.args);
        case 'normalizePreset': return mod.normalizePreset(input.args);
        case 'validatePreset': return mod.validatePreset(input.args);
        case 'listPresets': return Object.assign(mod.listPresets(st, input.collection), { store: st.dump() });
        case 'savePreset': return Object.assign(
            mod.savePreset(st, input.collection, input.args, input.options || {}),
            { store: st.dump() });
        case 'deletePreset': return Object.assign(
            mod.deletePreset(st, input.collection, input.args), { store: st.dump() });
        case 'renamePreset': return Object.assign(
            mod.renamePreset(st, input.collection, input.args, input.name), { store: st.dump() });
        default: throw new Error('unknown op ' + input.op);
    }
}
try {
    const result = run();
    process.stdout.write(JSON.stringify({ ok: true, result: result, store: st.dump() }));
} catch (e) {
    process.stdout.write(JSON.stringify({ ok: false, error: e.message, store: st.dump() }));
}
"""


def call(op, args=None, collection='products', store=None, **extra):
    payload = {'op': op, 'args': args, 'collection': collection, 'store': store}
    payload.update(extra)
    proc = subprocess.run([NODE, '-e', RUNNER, str(TOOLS_JS)],
                          input=json.dumps(payload), capture_output=True,
                          text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def text_input(**overrides):
    data = {
        'collection': 'products',
        'mode': 'text',
        'text': '红色跑步鞋 "轻量"\n第二行',
        'doc_id': None,
        'vector': None,
        'dimension': 1024,
        'filter': "category = 'shoes' AND price > 100",
        'filter_conditions': [{'field': 'category', 'operator': '=', 'value_type': 'string', 'value': 'shoes'}],
        'filter_logic': 'and',
        'topk': 10,
        'include_vector': True,
        'embedding_model': {'name': 'qwen-embed', 'model': 'text-embedding-v3', 'provider': 'dashscope'},
        'metric': 'cosine',
        'score_semantics': {'label': '相似度', 'higher_is_better': True, 'percent_0_1': True},
        'sdk_version': '1.0.23',
    }
    data.update(overrides)
    return data


# ============================================================
#  片段
# ============================================================

def test_python_text_snippet_escapes_and_includes_context():
    result = call('buildSnippet', text_input())
    assert result['ok'] is True
    python = result['result']['python']
    assert python.startswith('# DashVector SDK 1.0.23')
    assert 'from openai import OpenAI' in python
    assert 'input="红色跑步鞋 \\"轻量\\"\\n第二行",' in python
    assert "filter=\"category = 'shoes' AND price > 100\"," in python
    assert 'topk=10,' in python
    assert 'include_vector=True,' in python
    assert '<DASHVECTOR_API_KEY>' in python and '<DASHVECTOR_ENDPOINT>' in python
    assert 'sk-' not in python


def test_python_vector_snippet_formats_eight_per_line():
    vector = [0.1 * i for i in range(1, 18)]
    result = call('buildSnippet', text_input(
        mode='vector', text=None, vector=vector, dimension=len(vector), embedding_model=None))
    python = result['result']['python']
    lines = [line for line in python.splitlines() if line.startswith('        ')]
    assert len(lines) == 3
    assert lines[0].count(',') == 8
    assert lines[-1].count(',') == 1


def test_python_id_snippet_uses_id_query():
    result = call('buildSnippet', text_input(
        mode='id', text=None, doc_id='doc-001', embedding_model=None))
    python = result['result']['python']
    assert 'id="doc-001",' in python
    assert '    vector=' not in python


def test_curl_snippet_uses_sdk_auth_header_and_two_step_text():
    result = call('buildSnippet', text_input())
    curl = result['result']['curl']
    assert 'dashvector-auth-token: <DASHVECTOR_API_KEY>' in curl
    assert '/v1/collections/products/query' in curl
    assert '# ①' in curl and '# ②' in curl
    assert '<QUERY_VECTOR>' in curl
    assert '--data @-' in curl
    assert "'shoes'" not in curl.split('JSON')[-1]


def test_snippet_is_deterministic():
    first = call('buildSnippet', text_input())['result']
    second = call('buildSnippet', text_input())['result']
    assert first == second


@pytest.mark.parametrize('overrides,message', [
    ({'vector': [], 'mode': 'vector', 'text': None, 'embedding_model': None}, '向量'),
    ({'vector': [0.1, 0.2], 'mode': 'vector', 'text': None, 'dimension': 3,
      'embedding_model': None}, '不一致'),
    ({'vector': [0.1] * 4097, 'mode': 'vector', 'text': None, 'embedding_model': None}, '4096'),
    ({'text': '', 'mode': 'text'}, '文本'),
])
def test_invalid_snippet_input_reports_reason(overrides, message):
    result = call('buildSnippet', text_input(**overrides))
    assert result['ok'] is False
    assert message in result['error']


def test_vector_exceeding_dimension_limit_does_not_generate():
    result = call('buildSnippet', text_input(
        mode='vector', text=None, vector=[0.1] * 5000, dimension=5000, embedding_model=None))
    assert result['ok'] is False
    assert '4096' in result['error']


# ============================================================
#  查询报告
# ============================================================

def test_build_query_report_shape():
    report = call('buildQueryReport', text_input(
        results=[{'id': 'doc-1', 'score': 0.9}, {'id': 'doc-2', 'score': 0.8}],
        generated_at='2026-12-17T16:30:00+08:00',
        app_version='1.4.1',
    ))['result']
    assert report['report_version'] == 1
    assert report['query']['input']['text'].startswith('红色跑步鞋')
    assert report['query']['input']['doc_id'] is None
    assert report['query']['filter_logic'] == 'and'
    assert report['result']['items'] == [
        {'id': 'doc-1', 'score': 0.9}, {'id': 'doc-2', 'score': 0.8}]
    assert report['files'] == ['docs.jsonl', 'meta.json', 'query.json', 'README.md']


# ============================================================
#  预设校验与存储
# ============================================================

def preset(**overrides):
    data = {
        'id': 'qp_test',
        'name': '跑鞋 · 价格>100',
        'mode': 'text',
        'text': '红色跑步鞋 轻量',
        'filter': "category = 'shoes' AND price > 100",
        'filter_conditions': [],
        'filter_logic': 'and',
        'topk': 10,
        'include_vector': True,
        'embedding_model': 'qwen-embed',
        'created_at': '2026-12-17T16:30:00+08:00',
    }
    data.update(overrides)
    return data


def test_normalize_preset_trims_and_defaults():
    result = call('normalizePreset', preset(name='  名称  '))['result']
    assert result['name'] == '名称'
    assert result['mode'] == 'text'
    assert result['vector_saved'] is False
    assert result['updated_at']


@pytest.mark.parametrize('overrides,message', [
    ({'name': ''}, '名称'),
    ({'name': 'x' * 41}, '40'),
    ({'topk': 0}, 'TopK'),
    ({'mode': 'vector', 'vector': [], 'text': None}, '向量'),
    ({'mode': 'id', 'doc_id': '', 'text': None}, '文档 ID'),
    ({'filter': 'x' * 4097}, '4096'),
])
def test_validate_preset_rejects_bad_input(overrides, message):
    result = call('validatePreset', preset(**overrides))['result']
    assert result['ok'] is False
    assert any(message in error for error in result['errors'])


def test_preset_save_list_rename_delete_and_collection_isolation():
    saved = call('savePreset', preset(), collection='products')
    assert saved['result']['ok'] is True
    store = saved['result']['store']
    listed = call('listPresets', collection='products', store=store)['result']
    assert len(listed['presets']) == 1
    other = call('listPresets', collection='orders', store=store)['result']
    assert other['presets'] == []

    renamed = call('renamePreset', 'qp_test', collection='products',
                   name='新名称', store=store)['result']
    assert renamed['ok'] is True
    assert renamed['presets'][0]['name'] == '新名称'

    deleted = call('deletePreset', 'qp_test', collection='products',
                   store=renamed['store'])['result']
    assert deleted['ok'] is True and deleted['presets'] == []


def test_duplicate_name_requires_overwrite():
    first = call('savePreset', preset(), collection='products')
    duplicate = call('savePreset', preset(id='qp_2'), collection='products',
                     store=first['result']['store'])['result']
    assert duplicate['ok'] is False and duplicate['duplicate'] is True
    overwritten = call('savePreset', preset(id='qp_2'), collection='products',
                       options={'overwrite': True},
                       store=duplicate['store'])['result']
    assert overwritten['ok'] is True and overwritten['overwritten'] is True


def test_preset_limit_per_collection():
    store = None
    for index in range(20):
        result = call('savePreset', preset(id=f'qp_{index}', name=f'预设 {index}'),
                      collection='products', store=store)['result']
        assert result['ok'] is True
        store = result['store']
    overflow = call('savePreset', preset(id='qp_20', name='第 21 条'),
                    collection='products', store=store)['result']
    assert overflow['ok'] is False
    assert '20' in overflow['error']


def test_storage_quota_error_does_not_write_partial():
    result = call('savePreset', preset(), collection='products', failOnSet=True)['result']
    assert result['ok'] is False
    assert '空间不足' in result['error']
    assert result['store'] == {}


def test_corrupted_store_falls_back_without_overwriting():
    # 先写坏数据，再用 list 读取：应回退空列表且不覆盖原 key
    corrupted_store = {'dvm.queryPresets.v1': '{not-json'}
    proc = subprocess.run(
        [NODE, '-e', r"""
const fs=require('fs');const mod=require(process.argv[1]);
const data={"dvm.queryPresets.v1":"{not-json"};
const storage={getItem:k=>data[k]??null,setItem:(k,v)=>{data[k]=v;}};
const listed=mod.listPresets(storage,'products');
process.stdout.write(JSON.stringify({listed:listed,after:data['dvm.queryPresets.v1']}));
""", str(TOOLS_JS)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data['listed']['presets'] == []
    assert data['listed']['ok'] is False
    assert data['after'] == '{not-json'
