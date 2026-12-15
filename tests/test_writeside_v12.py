# -*- coding: utf-8 -*-
"""v1.2 写侧改造：小批量导入（JSONL / CSV）、删除前备份与恢复。"""

import copy
import io
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402


LOCAL_HEADERS = {'X-DVM-Client': '1'}


class FakeResponse:
    """模拟 DashVectorResponse：只有整批 code / message，没有逐条结果。"""

    def __init__(self, code=0, message='ok', output=None):
        self.code = code
        self.message = message
        self.output = output


class FakeCollection:
    def __init__(self, docs=None, fail_ids=None, fetch_error=None,
                 fetch_empty=False, dimension=4):
        self.docs = [copy.deepcopy(doc) for doc in (docs or [])]
        self.fail_ids = set(fail_ids or [])
        self.fetch_error = fetch_error
        self.fetch_empty = fetch_empty

        self.insert_calls = []
        self.upsert_calls = []
        self.delete_calls = []
        self.fetch_calls = []

    # ---- 写入 ----
    def insert(self, docs):
        self.insert_calls.append([doc.id for doc in docs])
        if self.fail_ids and any(doc.id in self.fail_ids for doc in docs):
            return FakeResponse(1, 'mock batch failure')
        existing = {doc['id'] for doc in self.docs}
        if any(doc.id in existing for doc in docs):
            return FakeResponse(1, 'duplicate id')
        self._store(docs)
        return FakeResponse()

    def upsert(self, docs):
        self.upsert_calls.append([doc.id for doc in docs])
        if self.fail_ids and any(doc.id in self.fail_ids for doc in docs):
            return FakeResponse(1, 'mock batch failure')
        self._store(docs)
        return FakeResponse()

    def _store(self, docs):
        by_id = {doc['id']: doc for doc in self.docs}
        for doc in docs:
            by_id[doc.id] = {
                'id': doc.id,
                'vector': list(doc.vector) if doc.vector is not None else None,
                'fields': dict(doc.fields or {}),
            }
        self.docs = list(by_id.values())

    # ---- 读取 / 删除 ----
    def fetch(self, ids, **kwargs):
        self.fetch_calls.append(list(ids))
        if self.fetch_error:
            raise RuntimeError(self.fetch_error)
        if self.fetch_empty:
            return []
        wanted = set(ids)
        return [copy.deepcopy(doc) for doc in self.docs if doc['id'] in wanted]

    def delete(self, ids):
        self.delete_calls.append(list(ids))
        wanted = set(ids)
        self.docs = [doc for doc in self.docs if doc['id'] not in wanted]
        return FakeResponse()


class FakeClient:
    def __init__(self, docs=None, dimension=4, schema=None, dtype='FLOAT', **kwargs):
        self.collection = FakeCollection(docs, dimension=dimension, **kwargs)
        self.dimension = dimension
        self.schema = schema or {}
        self.dtype = dtype

    def describe(self, name):
        return {
            'dimension': self.dimension,
            'fields_schema': self.schema,
            'dtype': self.dtype,
        }

    def get(self, name):
        return self.collection


@pytest.fixture
def client():
    return app_module.app.test_client()


@pytest.fixture(autouse=True)
def isolated_config(monkeypatch, tmp_path):
    """备份目录隔离到临时目录，并清空跨用例的内存导入会话。"""
    monkeypatch.setattr(app_module, 'CONFIG_DIR_OVERRIDE', str(tmp_path / 'config'))
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path / 'app-root'))
    with app_module._import_lock:
        app_module._import_sessions.clear()
    yield tmp_path
    with app_module._import_lock:
        app_module._import_sessions.clear()


@pytest.fixture
def connect(monkeypatch):
    def _connect(docs=None, dimension=4, schema=None, dtype='FLOAT', **kwargs):
        fake = FakeClient(docs, dimension=dimension, schema=schema, dtype=dtype, **kwargs)
        monkeypatch.setattr(app_module.ConnectionState, 'client', fake)
        return fake
    return _connect


def upload(client, content, filename='docs.jsonl', collection='c1',
           headers=None, as_bytes=False):
    payload = content if as_bytes else content.encode('utf-8')
    return client.post(
        f'/api/collections/{collection}/import/upload',
        data={'file': (io.BytesIO(payload), filename)},
        headers=LOCAL_HEADERS if headers is None else headers,
        content_type='multipart/form-data',
    )


def make_jsonl(rows):
    return '\n'.join(json.dumps(row, ensure_ascii=False) for row in rows) + '\n'


def wait_progress(client, token, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = client.get(f'/api/imports/{token}/progress').get_json()
        if data.get('state') != 'running':
            return data
        time.sleep(0.01)
    raise AssertionError('导入进度轮询超时')


def import_all(client, content, filename='docs.jsonl', mode='insert'):
    """上传 -> dry-run -> commit -> 轮询，返回 (preview, dry_run, progress)。"""
    preview = upload(client, content, filename=filename)
    assert preview.status_code == 200, preview.get_json()
    token = preview.get_json()['token']

    dry_run = client.post(f'/api/imports/{token}/dry-run', headers=LOCAL_HEADERS)
    assert dry_run.status_code == 200, dry_run.get_json()

    commit = client.post(
        f'/api/imports/{token}/commit', json={'mode': mode}, headers=LOCAL_HEADERS
    )
    assert commit.status_code in (200, 202), commit.get_json()
    return preview.get_json(), dry_run.get_json(), wait_progress(client, token)


# ============================================================
#  A. 解析与 preview
# ============================================================

def test_jsonl_preview_returns_columns_total_and_first_50(client, connect):
    connect(dimension=4)
    rows = [
        {'id': f'doc-{i}', 'vector': [1, 2, 3, 4], 'fields': {'idx': i}}
        for i in range(60)
    ]

    resp = upload(client, make_jsonl(rows))

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['format'] == 'jsonl'
    assert data['total_rows'] == 60
    assert data['preview_count'] == 50
    assert data['preview_limit'] == 50
    assert len(data['rows']) == 50
    assert data['columns'] == ['id', 'vector', 'idx']
    assert data['rows'][0]['id'] == 'doc-0'
    assert data['rows'][0]['vector_length'] == 4
    assert data['batch_size'] == app_module.IMPORT_BATCH_SIZE
    assert data['token']


def test_jsonl_supports_flat_fields(client, connect):
    connect(dimension=2)

    data = upload(
        client,
        make_jsonl([{'id': 'a', 'vector': [1, 2], 'title': 'hello', 'age': 3}]),
    ).get_json()

    assert data['columns'] == ['id', 'vector', 'title', 'age']
    assert data['rows'][0]['fields'] == {'title': 'hello', 'age': 3}


def test_csv_parses_columns_and_type_coerces_on_commit(client, connect):
    fake = connect(dimension=4, schema={'age': 'INT', 'name': 'STRING'})
    csv_text = (
        'id,vector,age,name\n'
        'a,"[1,2,3,4]",42,alice\n'
        'b,"[1,2,3,4]",oops,bob\n'
    )

    preview = upload(client, csv_text, filename='docs.csv')
    assert preview.status_code == 200
    data = preview.get_json()
    assert data['format'] == 'csv'
    assert data['columns'] == ['id', 'vector', 'age', 'name']
    assert data['total_rows'] == 2

    token = data['token']
    dry = client.post(f'/api/imports/{token}/dry-run', headers=LOCAL_HEADERS).get_json()
    assert dry['valid'] == 1
    assert dry['invalid'] == 1
    assert dry['errors'][0]['row'] == 2
    assert dry['errors'][0]['code'] == 'field_type'

    client.post(f'/api/imports/{token}/commit', json={'mode': 'insert'}, headers=LOCAL_HEADERS)
    progress = wait_progress(client, token)
    assert progress['submitted'] == 1
    assert progress['failed'] == 1
    assert fake.collection.insert_calls == [['a']]
    assert any(
        doc['id'] == 'a' and doc['fields']['age'] == 42
        for doc in fake.collection.docs
    )


def test_csv_rejects_bad_vector_json(client, connect):
    connect(dimension=4)
    data = upload(
        client,
        'id,vector,title\na,"not-an-array",x\n',
        filename='docs.csv',
    ).get_json()

    token = data['token']
    dry = client.post(f'/api/imports/{token}/dry-run', headers=LOCAL_HEADERS).get_json()
    assert dry['valid'] == 0
    assert dry['errors'][0]['code'] == 'vector_invalid'


def test_upload_rejects_file_over_20mb(client, connect):
    connect(dimension=4)

    resp = upload(client, b'x' * (app_module.IMPORT_MAX_BYTES + 1), as_bytes=True)

    assert resp.status_code == 413
    assert '20MB' in resp.get_json()['error']


def test_upload_rejects_unknown_extension(client, connect):
    connect(dimension=4)

    resp = upload(client, 'id,vector\na,"[1,2,3,4]"\n', filename='docs.txt')

    assert resp.status_code == 400
    assert '无法识别' in resp.get_json()['error']


# ============================================================
#  B. dry-run 校验
# ============================================================

def test_dry_run_reports_dimension_mismatch_with_row_number(client, connect):
    connect(dimension=4)
    preview = upload(client, make_jsonl([
        {'id': 'a', 'vector': [1, 2, 3, 4]},
        {'id': 'b', 'vector': [1, 2, 3]},
    ])).get_json()

    dry = client.post(
        f'/api/imports/{preview["token"]}/dry-run', headers=LOCAL_HEADERS
    ).get_json()

    assert dry['total'] == 2
    assert dry['valid'] == 1
    assert dry['invalid'] == 1
    assert dry['errors'][0]['row'] == 2
    assert dry['errors'][0]['code'] == 'vector_invalid'
    assert '维度' in dry['errors'][0]['message']
    assert dry['batches'] == 1


def test_dry_run_rejects_duplicate_ids_inside_file(client, connect):
    connect(dimension=2)
    preview = upload(client, make_jsonl([
        {'id': 'same', 'vector': [1, 2]},
        {'id': 'same', 'vector': [3, 4]},
    ])).get_json()

    dry = client.post(
        f'/api/imports/{preview["token"]}/dry-run', headers=LOCAL_HEADERS
    ).get_json()

    assert dry['valid'] == 1
    assert dry['errors'][0]['code'] == 'duplicate_id'
    assert dry['errors'][0]['row'] == 2


def test_dry_run_rejects_empty_id_vector_and_type_conflict(client, connect):
    connect(dimension=2, schema={'age': 'INT'})
    preview = upload(client, make_jsonl([
        {'id': '', 'vector': [1, 2], 'fields': {'age': 1}},
        {'id': 'b', 'vector': [], 'fields': {'age': 'abc'}},
        {'id': 'c', 'vector': [1, 2], 'fields': {'age': None}},
    ])).get_json()

    dry = client.post(
        f'/api/imports/{preview["token"]}/dry-run', headers=LOCAL_HEADERS
    ).get_json()

    codes_by_row = {}
    for error in dry['errors']:
        codes_by_row.setdefault(error['row'], set()).add(error['code'])
    assert 'id_invalid' in codes_by_row[1]
    assert 'vector_invalid' in codes_by_row[2]
    assert 'field_type' in codes_by_row[2]
    assert 'field_type' in codes_by_row[3]
    assert dry['valid'] == 0
    assert dry['invalid'] == 3


def test_dry_run_does_not_write(client, connect):
    fake = connect(dimension=2)
    preview = upload(client, make_jsonl([{'id': 'a', 'vector': [1, 2]}])).get_json()

    client.post(f'/api/imports/{preview["token"]}/dry-run', headers=LOCAL_HEADERS)

    assert fake.collection.insert_calls == []
    assert fake.collection.upsert_calls == []


def test_dry_run_unknown_token_returns_404(client, connect):
    connect(dimension=2)

    resp = client.post('/api/imports/not-a-token/dry-run', headers=LOCAL_HEADERS)

    assert resp.status_code == 404


# ============================================================
#  C. 分批写入 / 失败处理 / 回读
# ============================================================

def test_commit_uses_batches_of_100(client, connect):
    fake = connect(dimension=2)
    rows = [{'id': f'doc-{i}', 'vector': [1, 2]} for i in range(250)]

    _, _, progress = import_all(client, make_jsonl(rows))

    assert progress['state'] == 'done'
    assert progress['submitted'] == 250
    assert progress['batches_total'] == 3
    assert progress['batches_done'] == 3
    assert [len(call) for call in fake.collection.insert_calls] == [100, 100, 50]
    assert progress['batch_size'] == 100


def test_failed_batch_falls_back_to_per_row_and_continues(client, connect):
    fake = connect(dimension=2, fail_ids={'doc-4'})
    rows = [{'id': f'doc-{i}', 'vector': [1, 2]} for i in range(150)]

    _, _, progress = import_all(client, make_jsonl(rows))

    assert progress['state'] == 'done'
    assert progress['submitted'] == 149
    assert progress['failed'] == 1
    assert progress['failed_rows_available'] is True
    assert any(item['id'] == 'doc-4' for item in progress['errors'])
    # 第一批整批失败后逐条重试，第二批仍正常批量写入
    assert len(fake.collection.insert_calls) == 1 + 100 + 1
    assert fake.collection.insert_calls[-1] == [f'doc-{i}' for i in range(100, 150)]


def test_commit_reports_validation_failures_without_writing_them(client, connect):
    fake = connect(dimension=4)

    _, dry, progress = import_all(client, make_jsonl([
        {'id': 'ok', 'vector': [1, 2, 3, 4]},
        {'id': 'bad-dim', 'vector': [1, 2]},
    ]))

    assert dry['invalid'] == 1
    assert progress['submitted'] == 1
    assert progress['failed'] == 1
    assert progress['invalid'] == 1
    assert fake.collection.insert_calls == [['ok']]


def test_commit_without_valid_rows_does_not_call_sdk(client, connect):
    fake = connect(dimension=4)
    preview = upload(client, make_jsonl([
        {'id': 'bad', 'vector': [1, 2]},
    ])).get_json()

    resp = client.post(
        f'/api/imports/{preview["token"]}/commit',
        json={'mode': 'insert'},
        headers=LOCAL_HEADERS,
    )

    assert resp.status_code == 200
    assert resp.get_json()['state'] == 'done'
    assert resp.get_json()['valid'] == 0
    assert fake.collection.insert_calls == []


def test_commit_supports_upsert_mode(client, connect):
    fake = connect(dimension=2)

    _, _, progress = import_all(
        client,
        make_jsonl([{'id': 'a', 'vector': [1, 2]}]),
        mode='upsert',
    )

    assert progress['submitted'] == 1
    assert fake.collection.insert_calls == []
    assert fake.collection.upsert_calls == [['a']]
    assert progress['mode'] == 'upsert'


def test_commit_rejects_unknown_mode(client, connect):
    connect(dimension=2)
    preview = upload(client, make_jsonl([{'id': 'a', 'vector': [1, 2]}])).get_json()

    resp = client.post(
        f'/api/imports/{preview["token"]}/commit',
        json={'mode': 'replace'},
        headers=LOCAL_HEADERS,
    )

    assert resp.status_code == 400


def test_commit_cannot_be_repeated(client, connect):
    connect(dimension=2)
    preview = upload(client, make_jsonl([{'id': 'a', 'vector': [1, 2]}])).get_json()
    token = preview['token']

    first = client.post(
        f'/api/imports/{token}/commit', json={'mode': 'insert'}, headers=LOCAL_HEADERS
    )
    assert first.status_code == 202
    wait_progress(client, token)

    second = client.post(
        f'/api/imports/{token}/commit', json={'mode': 'insert'}, headers=LOCAL_HEADERS
    )
    assert second.status_code == 409


def test_readback_samples_10_ids_and_reports_confirmed(client, connect):
    fake = connect(dimension=2)
    rows = [{'id': f'doc-{i}', 'vector': [1, 2]} for i in range(25)]

    _, _, progress = import_all(client, make_jsonl(rows))

    verify = progress['verify']
    assert verify['error'] is None
    assert len(verify['requested']) == app_module.IMPORT_VERIFY_SAMPLE == 10
    assert verify['confirmed'] == 10
    assert verify['missing'] == []
    assert fake.collection.fetch_calls[-1] == verify['requested']


def test_readback_failure_is_reported_honestly(client, connect):
    connect(dimension=2, fetch_error='mock fetch failure')
    rows = [{'id': f'doc-{i}', 'vector': [1, 2]} for i in range(3)]

    _, _, progress = import_all(client, make_jsonl(rows))

    assert progress['submitted'] == 3
    assert progress['verify']['confirmed'] is None
    assert 'mock fetch failure' in progress['verify']['error']
    assert progress['state'] == 'done'


def test_readback_missing_docs_are_not_reported_as_confirmed(client, connect):
    connect(dimension=2, fetch_empty=True)
    rows = [{'id': f'doc-{i}', 'vector': [1, 2]} for i in range(3)]

    _, _, progress = import_all(client, make_jsonl(rows))

    assert progress['submitted'] == 3
    assert progress['verify']['confirmed'] == 0
    assert sorted(progress['verify']['missing']) == ['doc-0', 'doc-1', 'doc-2']


# ============================================================
#  D. 失败行下载 + 重新导入
# ============================================================

def test_failed_rows_download_can_be_reimported(client, connect):
    connect(dimension=4)
    preview, _, progress = import_all(client, make_jsonl([
        {'id': 'ok', 'vector': [1, 2, 3, 4], 'fields': {'k': 'v'}},
        {'id': 'bad-dim', 'vector': [1, 2], 'fields': {'k': 'v'}},
    ]))
    token = preview['token']

    assert progress['failed'] == 1
    failed = client.get(f'/api/imports/{token}/failed')
    assert failed.status_code == 200
    assert 'attachment' in failed.headers['Content-Disposition']

    lines = [line for line in failed.data.decode('utf-8').splitlines() if line.strip()]
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row['id'] == 'bad-dim'
    assert row['vector'] == [1, 2]
    assert row['fields'] == {'k': 'v'}

    # 下载内容是合法 JSONL，可以直接再次上传
    retry = upload(client, '\n'.join(lines) + '\n', filename='retry.jsonl')
    assert retry.status_code == 200
    assert retry.get_json()['total_rows'] == 1


def test_failed_download_returns_404_when_no_failures(client, connect):
    connect(dimension=2)
    preview, _, progress = import_all(
        client, make_jsonl([{'id': 'a', 'vector': [1, 2]}])
    )

    assert progress['failed'] == 0
    resp = client.get(f'/api/imports/{preview["token"]}/failed')
    assert resp.status_code == 404


# ============================================================
#  E. 删除前备份
# ============================================================

def test_delete_backs_up_complete_docs_before_deleting(client, connect):
    fake = connect(docs=[
        {'id': 'a', 'vector': [1.0, 2.0], 'fields': {'title': 'hello', 'n': 3}},
        {'id': 'b', 'vector': [3.0, 4.0], 'fields': {}},
    ], dimension=2)

    resp = client.delete(
        '/api/collections/c1/docs', json={'ids': ['a']}, headers=LOCAL_HEADERS
    )

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['deleted'] == ['a']
    assert fake.collection.delete_calls == [['a']]

    backup = data['backup']
    assert backup['collection'] == 'c1'
    assert backup['count'] == 1
    assert backup['filename'].startswith('dv-backup-c1-')
    assert backup['filename'].endswith('.jsonl')

    path = Path(app_module.get_backups_dir()) / backup['filename']
    rows = [json.loads(line) for line in path.read_text('utf-8').splitlines() if line]
    assert rows == [{'id': 'a', 'vector': [1.0, 2.0], 'fields': {'title': 'hello', 'n': 3}}]

    meta_path = path.with_suffix('.json')
    meta = json.loads(meta_path.read_text('utf-8'))
    assert meta['collection'] == 'c1'
    assert meta['count'] == 1
    assert meta['created_at']


def test_delete_aborts_when_vector_not_retrieved(client, connect):
    fake = connect(docs=[{'id': 'a', 'fields': {'x': 1}}], dimension=2)

    resp = client.delete(
        '/api/collections/c1/docs', json={'ids': ['a']}, headers=LOCAL_HEADERS
    )

    assert resp.status_code == 400
    assert '未取回向量' in resp.get_json()['error']
    assert fake.collection.delete_calls == []
    assert not list(Path(app_module.get_backups_dir()).glob('*.jsonl'))


def test_delete_reports_ids_not_found(client, connect):
    fake = connect(docs=[
        {'id': 'a', 'vector': [1.0, 2.0], 'fields': {}},
    ], dimension=2)

    resp = client.delete(
        '/api/collections/c1/docs',
        json={'ids': ['a', 'ghost']},
        headers=LOCAL_HEADERS,
    )

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['not_found'] == ['ghost']
    assert data['deleted'] == ['a']
    assert fake.collection.delete_calls == [['a']]


def test_restore_backup_inserts_original_docs(client, connect):
    fake = connect(docs=[
        {'id': 'a', 'vector': [1.5, 2.5], 'fields': {'title': 'hello'}},
    ], dimension=2)
    delete_resp = client.delete(
        '/api/collections/c1/docs', json={'ids': ['a']}, headers=LOCAL_HEADERS
    ).get_json()

    resp = client.post(
        f'/api/backups/{delete_resp["backup"]["filename"]}/restore',
        json={'collection': 'c1'},
        headers=LOCAL_HEADERS,
    )

    assert resp.status_code == 200
    data = resp.get_json()
    assert data['submitted'] == 1
    assert data['failed'] == 0
    assert fake.collection.insert_calls == [['a']]
    assert fake.collection.docs[0]['vector'] == [1.5, 2.5]
    assert fake.collection.docs[0]['fields'] == {'title': 'hello'}


def test_backup_list_shows_file_collection_count_and_time(client, connect):
    connect(docs=[{'id': 'a', 'vector': [1.0], 'fields': {}}], dimension=1)
    client.delete(
        '/api/collections/c1/docs', json={'ids': ['a']}, headers=LOCAL_HEADERS
    )

    resp = client.get('/api/backups?collection=c1')

    assert resp.status_code == 200
    data = resp.get_json()
    assert len(data['backups']) == 1
    item = data['backups'][0]
    assert item['collection'] == 'c1'
    assert item['count'] == 1
    assert item['created_at']
    assert item['filename'].endswith('.jsonl')


@pytest.mark.parametrize('filename', [
    '../connections.json',
    '..%2Fconnections.json',
    'not-a-backup.jsonl',
])
def test_restore_rejects_bad_backup_filename(client, connect, filename):
    connect(dimension=2)

    resp = client.post(
        f'/api/backups/{filename}/restore',
        json={'collection': 'c1'},
        headers=LOCAL_HEADERS,
    )

    assert resp.status_code in (400, 404)


# ============================================================
#  F. 本地来源校验
# ============================================================

@pytest.mark.parametrize('path', [
    '/api/collections/c1/import/upload',
    '/api/imports/any-token/dry-run',
    '/api/imports/any-token/commit',
])
def test_import_write_endpoints_reject_non_local_origin(client, connect, path):
    connect(dimension=2)
    headers = {'Origin': 'https://evil.example.com', 'X-DVM-Client': '1'}

    resp = client.post(path, headers=headers)

    assert resp.status_code == 403
    assert '拒绝非本地来源' in resp.get_json()['error']


def test_import_upload_rejects_missing_client_header(client, connect):
    connect(dimension=2)

    resp = client.post(
        '/api/collections/c1/import/upload',
        data={'file': (io.BytesIO(b''), 'docs.jsonl')},
        content_type='multipart/form-data',
    )

    assert resp.status_code == 403


def test_delete_rejects_non_local_origin(client, connect):
    fake = connect(docs=[{'id': 'a', 'vector': [1.0], 'fields': {}}], dimension=1)

    resp = client.delete(
        '/api/collections/c1/docs',
        json={'ids': ['a']},
        headers={'Origin': 'https://evil.example.com', 'X-DVM-Client': '1'},
    )

    assert resp.status_code == 403
    assert fake.collection.delete_calls == []
