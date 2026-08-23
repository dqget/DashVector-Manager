#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
DashVector 可视化工具 — Flask 后端
提供阿里云 DashVector 向量数据库的可视化管理 API
"""

import json
import os
import random
import sys
import threading
import traceback
from flask import Flask, request, jsonify, render_template

# 尝试导入 numpy（用于 PCA 降维可视化）
try:
    import numpy as np
    NUMPY_AVAILABLE = True
except ImportError:
    NUMPY_AVAILABLE = False

# 尝试导入 dashvector SDK
try:
    import dashvector
    from dashvector import Doc
    from dashvector.common.types import DashVectorCode
    DASHVECTOR_AVAILABLE = True
except ImportError:
    DASHVECTOR_AVAILABLE = False
    dashvector = None
    Doc = None
    DashVectorCode = None

app = Flask(__name__, template_folder='templates')


# ============================================================
#  CORS 支持 - 允许预览代理页面跨域访问 8899 服务
# ============================================================

@app.after_request
def add_cors_headers(resp):
    """为所有响应添加跨域头，使静态预览页面也能调用本服务 API"""
    resp.headers['Access-Control-Allow-Origin'] = '*'
    resp.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS'
    resp.headers['Access-Control-Allow-Headers'] = 'Content-Type'
    return resp


# ============================================================
#  全局连接状态
# ============================================================

class ConnectionState:
    """管理 DashVector 客户端连接状态（全局同时只允许一个活跃连接）"""
    client = None
    api_key = None
    endpoint = None
    connection_name = None  # 当前连接对应的本地保存连接名称


def get_client():
    """获取当前已连接的 DashVector 客户端"""
    return ConnectionState.client


def require_client():
    """
    检查客户端连接状态。
    返回 (client, error) — client 为 None 时 error 不为 None
    """
    client = get_client()
    if client is None:
        return None, (jsonify({'error': '未连接到 DashVector，请先连接'}), 401)
    return client, None


def reset_connection():
    """断开当前活跃连接"""
    ConnectionState.client = None
    ConnectionState.api_key = None
    ConnectionState.endpoint = None
    ConnectionState.connection_name = None


# ============================================================
#  本地连接配置存储（connections.json）
# ============================================================

def get_base_dir():
    """应用根目录：PyInstaller 打包后取 exe 所在目录"""
    if getattr(sys, 'frozen', False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


CONNECTIONS_FILE = os.path.join(get_base_dir(), 'connections.json')


class ConnectionStore:
    """管理本地保存的 DashVector 连接配置（name / api_key / endpoint）"""
    _lock = threading.Lock()

    @staticmethod
    def load():
        """读取全部连接配置，文件不存在或损坏时返回空列表"""
        try:
            with open(CONNECTIONS_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    @staticmethod
    def save(connections):
        with open(CONNECTIONS_FILE, 'w', encoding='utf-8') as f:
            json.dump(connections, f, ensure_ascii=False, indent=2)

    @staticmethod
    def get(name):
        """按名称查找连接配置"""
        for conn in ConnectionStore.load():
            if conn.get('name') == name:
                return conn
        return None

    @staticmethod
    def upsert(conn):
        """添加连接（同名覆盖）"""
        with ConnectionStore._lock:
            connections = [c for c in ConnectionStore.load() if c.get('name') != conn['name']]
            connections.append(conn)
            ConnectionStore.save(connections)

    @staticmethod
    def delete(name):
        """删除指定连接，返回剩余数量"""
        with ConnectionStore._lock:
            connections = [c for c in ConnectionStore.load() if c.get('name') != name]
            ConnectionStore.save(connections)
        return len(connections)


def mask_api_key(key):
    """API Key 脱敏展示"""
    if not key:
        return ''
    if len(key) <= 8:
        return '*' * len(key)
    return key[:4] + '****' + key[-4:]


# ============================================================
#  工具函数
# ============================================================

def doc_to_dict(doc):
    """
    将 SDK 返回的 Doc 对象转为可序列化 dict。
    非 Doc 对象原样返回。
    """
    if doc is None or isinstance(doc, (dict, list, str, int, float, bool)):
        return doc
    # Doc 对象: 提取 id / vector / fields / score 属性
    if hasattr(doc, 'id') and hasattr(doc, 'fields'):
        return {
            'id': getattr(doc, 'id', None),
            'vector': getattr(doc, 'vector', None),
            'fields': getattr(doc, 'fields', None) or {},
            'score': getattr(doc, 'score', None)
        }
    return str(doc)


def format_response(resp):
    """
    统一格式化 DashVector SDK 响应对象。
    SDK 1.0.x: DashVectorResponse 含 code/message/output，
    code == DashVectorCode.Success(0) 表示成功。
    返回 (success: bool, output_or_message)
    """
    if resp is None:
        return True, None

    # DashVectorResponse 对象
    if hasattr(resp, 'code'):
        code = resp.code
        # Success 枚举可能为 0 或字符串，做兼容判断
        success = (code == 0) or (hasattr(DashVectorCode, 'Success') and code == DashVectorCode.Success)
        if success:
            output = getattr(resp, 'output', None)
            # output 为 Doc 列表时逐个转 dict
            if isinstance(output, list):
                return True, [doc_to_dict(d) for d in output]
            if isinstance(output, dict):
                return True, {k: doc_to_dict(v) for k, v in output.items()}
            return True, output
        else:
            return False, f'[{code}] {getattr(resp, "message", "未知错误")}'

    # 直接返回字典或列表
    if isinstance(resp, (dict, list)):
        return True, resp

    return True, str(resp)


def to_jsonable(obj):
    """
    通用可序列化转换：
    - protobuf Message -> dict（json_format.MessageToDict）
    - DashVector 包装对象（CollectionMeta/CollectionStats）-> dict（其 __dict__() 返回可序列化 dict）
    - numpy 数组/标量 -> list/float
    - 其他 -> str
    """
    # protobuf 消息对象
    if hasattr(obj, 'DESCRIPTOR'):
        try:
            from google.protobuf.json_format import MessageToDict
            return MessageToDict(obj, preserving_proto_field_name=True)
        except Exception:
            return str(obj)
    # DashVector 包装对象：describe/stats 返回的 CollectionMeta/CollectionStats
    # 定义了 __dict__() 方法返回可序列化 dict（普通对象的 __dict__ 是 dict 属性，不可调用）
    dict_method = getattr(obj, '__dict__', None)
    if callable(dict_method):
        try:
            return dict_method()
        except Exception:
            pass
    # 兜底：__str__ 输出 JSON 字符串的包装对象（如 Group/Doc 等）
    try:
        parsed = json.loads(str(obj))
        if isinstance(parsed, (dict, list)):
            return parsed
    except (TypeError, ValueError):
        pass
    # numpy 数组和标量
    if NUMPY_AVAILABLE:
        if isinstance(obj, np.ndarray):
            return obj.tolist()
        if isinstance(obj, (np.integer,)):
            return int(obj)
        if isinstance(obj, (np.floating,)):
            return float(obj)
    return str(obj)


def safe_jsonify(data):
    """安全序列化 JSON 响应，处理 protobuf/numpy/Doc 等不可序列化对象"""
    try:
        return jsonify(data)
    except Exception:
        return jsonify(json.loads(json.dumps(data, default=to_jsonable)))


def extract_dimension(info, default=128):
    """
    从集合详情（dict 或 protobuf CollectionInfo）提取向量维度。
    protobuf 对象直接访问 .dimension；dict 走多字段兼容。
    """
    if info is None:
        return default
    # protobuf CollectionInfo: 有 dimension 属性
    if hasattr(info, 'dimension') and info.dimension:
        return int(info.dimension)
    # dict: 兼容多种字段名
    if isinstance(info, dict):
        for key in ('dimension', 'dims', 'dim'):
            v = info.get(key)
            if v:
                return int(v)
        # MessageToDict 转出的 camelCase 键名兜底
        for key in info:
            if 'dimension' in key.lower() and info[key]:
                return int(info[key])
    return default


# ============================================================
#  路由 — 页面
# ============================================================

@app.route('/')
def index():
    """返回前端页面"""
    return render_template('index.html')


# ============================================================
#  路由 - 已保存连接管理
# ============================================================

@app.route('/api/connections', methods=['GET'])
def list_saved_connections():
    """列出本地保存的连接（API Key 脱敏，不返回明文）"""
    connections = [{
        'name': c.get('name', ''),
        'endpoint': c.get('endpoint', ''),
        'api_key_masked': mask_api_key(c.get('api_key', '')),
        'connected': (ConnectionState.client is not None
                      and ConnectionState.connection_name == c.get('name'))
    } for c in ConnectionStore.load()]
    return jsonify({'connections': connections})


@app.route('/api/connections', methods=['POST'])
def add_saved_connection():
    """添加/编辑连接配置（同名覆盖；编辑时携带 original_name）"""
    data = request.get_json(force=True)
    name = (data.get('name') or '').strip()
    api_key = (data.get('api_key') or '').strip()
    endpoint = (data.get('endpoint') or '').strip()
    original_name = (data.get('original_name') or '').strip()

    if not name or not endpoint:
        return jsonify({'error': '连接名称和 Endpoint 不能为空'}), 400

    # 编辑模式下 API Key 可留空，沿用原连接已保存的 Key
    if not api_key and original_name:
        old = ConnectionStore.get(original_name)
        if old:
            api_key = old.get('api_key', '')

    if not api_key:
        return jsonify({'error': 'API Key 不能为空'}), 400

    ConnectionStore.upsert({'name': name, 'api_key': api_key, 'endpoint': endpoint})

    # 编辑时重命名：删除旧配置；若旧连接正活跃则同步断开
    if original_name and original_name != name:
        ConnectionStore.delete(original_name)
        if ConnectionState.connection_name == original_name and ConnectionState.client is not None:
            reset_connection()

    return jsonify({'message': f'连接 {name} 已保存'})


@app.route('/api/connections/<name>', methods=['DELETE'])
def delete_saved_connection(name):
    """删除已保存的连接；若为当前活跃连接则同时断开"""
    if ConnectionStore.get(name) is None:
        return jsonify({'error': f'连接 {name} 不存在'}), 404

    ConnectionStore.delete(name)
    if ConnectionState.connection_name == name and ConnectionState.client is not None:
        reset_connection()
    return jsonify({'message': f'连接 {name} 已删除'})


@app.route('/api/connections/test', methods=['POST'])
def test_saved_connection():
    """测试连接是否可用（不影响当前活跃连接）"""
    if not DASHVECTOR_AVAILABLE:
        return jsonify({'error': 'dashvector SDK 未安装，请运行: pip install dashvector'}), 500

    data = request.get_json(force=True)
    name = (data.get('name') or '').strip()

    if name:
        # 按名称测试已保存的连接
        conn = ConnectionStore.get(name)
        if conn is None:
            return jsonify({'error': f'连接 {name} 不存在'}), 404
        api_key = conn.get('api_key', '')
        endpoint = conn.get('endpoint', '')
    else:
        # 直接测试表单输入的凭据
        api_key = (data.get('api_key') or '').strip()
        endpoint = (data.get('endpoint') or '').strip()
        # 编辑模式下 Key 可留空，沿用原连接已保存的 Key
        if not api_key:
            original_name = (data.get('original_name') or '').strip()
            if original_name:
                old = ConnectionStore.get(original_name)
                if old:
                    api_key = old.get('api_key', '')
                    endpoint = endpoint or old.get('endpoint', '')

    if not api_key or not endpoint:
        return jsonify({'error': 'API Key 和 Endpoint 不能为空'}), 400

    try:
        client = dashvector.Client(api_key=api_key, endpoint=endpoint)
        resp = client.list()
        ok, output = format_response(resp)
        if ok:
            return jsonify({'success': True, 'message': '连接成功'})
        return jsonify({'error': f'连接失败: {output}'}), 400
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


# ============================================================
#  路由 - 健康检查与连接管理
# ============================================================

@app.route('/api/health')
def health():
    """健康检查"""
    return jsonify({
        'status': 'ok',
        'dashvector_available': DASHVECTOR_AVAILABLE,
        'numpy_available': NUMPY_AVAILABLE
    })


@app.route('/api/connect', methods=['POST'])
def connect():
    """
    连接到 DashVector 服务。
    支持两种方式：
    - name: 使用本地保存的连接配置
    - api_key + endpoint: 直接连接（兼容旧用法）
    全局仅一个活跃连接，连接成功即自动替换（断开）旧连接。
    """
    if not DASHVECTOR_AVAILABLE:
        return jsonify({'error': 'dashvector SDK 未安装，请运行: pip install dashvector'}), 500

    data = request.get_json(force=True)
    name = (data.get('name') or '').strip()

    if name:
        conn = ConnectionStore.get(name)
        if conn is None:
            return jsonify({'error': f'连接 {name} 不存在'}), 404
        api_key = conn.get('api_key', '')
        endpoint = conn.get('endpoint', '')
    else:
        api_key = (data.get('api_key') or '').strip()
        endpoint = (data.get('endpoint') or '').strip()
        name = None

    if not api_key or not endpoint:
        return jsonify({'error': 'API Key 和 Endpoint 不能为空'}), 400

    try:
        client = dashvector.Client(api_key=api_key, endpoint=endpoint)
        # 通过列出集合来验证连接是否成功
        resp = client.list()
        ok, output = format_response(resp)

        if ok:
            # 覆盖全局唯一连接，旧连接随之断开
            ConnectionState.client = client
            ConnectionState.api_key = api_key
            ConnectionState.endpoint = endpoint
            ConnectionState.connection_name = name
            collections = output if isinstance(output, list) else []
            return safe_jsonify({
                'connected': True,
                'connection_name': name,
                'endpoint': endpoint,
                'collections': collections
            })
        else:
            return jsonify({'error': f'连接失败: {output}'}), 400
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/disconnect', methods=['POST'])
def disconnect():
    """断开连接"""
    reset_connection()
    return jsonify({'disconnected': True})


@app.route('/api/status')
def status():
    """获取当前连接状态"""
    connected = ConnectionState.client is not None
    return jsonify({
        'connected': connected,
        'connection_name': ConnectionState.connection_name if connected else None,
        'endpoint': ConnectionState.endpoint if connected else None,
        'dashvector_available': DASHVECTOR_AVAILABLE,
        'numpy_available': NUMPY_AVAILABLE
    })


# ============================================================
#  路由 — 集合管理
# ============================================================

@app.route('/api/collections')
def list_collections():
    """列出所有集合"""
    client, err = require_client()
    if err:
        return err

    try:
        resp = client.list()
        ok, output = format_response(resp)
        if ok:
            collections = output if isinstance(output, list) else []
            return safe_jsonify({'collections': collections})
        else:
            return jsonify({'error': output}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/collections/<name>')
def describe_collection(name):
    """获取集合详细信息"""
    client, err = require_client()
    if err:
        return err

    try:
        resp = client.describe(name)
        ok, output = format_response(resp)
        if ok:
            # output 为 protobuf CollectionInfo 时转为 dict，保证前端可用
            return safe_jsonify({'info': to_jsonable(output)})
        else:
            return jsonify({'error': output}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/collections', methods=['POST'])
def create_collection():
    """创建新集合"""
    client, err = require_client()
    if err:
        return err

    data = request.get_json(force=True)
    name = (data.get('name') or '').strip()
    dimension = data.get('dimension')
    metric = data.get('metric', 'cosine')

    if not name or not dimension:
        return jsonify({'error': '集合名称和维度不能为空'}), 400

    try:
        kwargs = {
            'name': name,
            'dimension': int(dimension),
            'metric': metric
        }
        # 可选参数: dtype 字符串转 Python 类型
        if data.get('dtype'):
            dtype_map = {'Float': float, 'Integer': int, 'Float32': float}
            kwargs['dtype'] = dtype_map.get(data['dtype'], float)

        resp = client.create(**kwargs)
        ok, output = format_response(resp)
        if ok:
            return jsonify({'message': f'集合 {name} 创建成功'})
        else:
            return jsonify({'error': output}), 400
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/collections/<name>', methods=['DELETE'])
def delete_collection(name):
    """删除集合"""
    client, err = require_client()
    if err:
        return err

    try:
        resp = client.delete(name)
        ok, output = format_response(resp)
        if ok:
            return jsonify({'message': f'集合 {name} 已删除'})
        else:
            return jsonify({'error': output}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/collections/<name>/stats')
def collection_stats(name):
    """获取集合统计信息"""
    client, err = require_client()
    if err:
        return err

    try:
        collection = client.get(name)
        resp = collection.stats()
        ok, output = format_response(resp)
        if ok:
            # output 可能是 protobuf 对象，统一转 dict
            return safe_jsonify({'stats': to_jsonable(output)})
        else:
            return jsonify({'error': output}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ============================================================
#  路由 — 文档管理
# ============================================================

@app.route('/api/collections/<name>/docs')
def fetch_docs(name):
    """
    浏览文档 — 使用随机向量查询获取文档列表
    DashVector 无直接 "列出全部文档" API，
    此处用随机向量 + topk 模拟分页浏览
    """
    client, err = require_client()
    if err:
        return err

    topk = request.args.get('topk', 100, type=int)

    try:
        # 先获取集合维度信息
        info_resp = client.describe(name)
        ok, info = format_response(info_resp)
        if not ok:
            return jsonify({'error': info}), 400

        # 从集合详情提取真实维度（支持 protobuf/dict）
        dimension = extract_dimension(info)

        # 用随机向量查询获取文档
        collection = client.get(name)
        random_vector = [random.random() for _ in range(dimension)]
        resp = collection.query(vector=random_vector, topk=topk, include_vector=True)
        ok, results = format_response(resp)

        if ok:
            docs = results if isinstance(results, list) else []
            return safe_jsonify({
                'docs': docs,
                'dimension': dimension,
                'count': len(docs)
            })
        else:
            return jsonify({'error': results}), 400
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/collections/<name>/docs', methods=['POST'])
def insert_docs(name):
    """插入文档"""
    client, err = require_client()
    if err:
        return err

    data = request.get_json(force=True)
    docs_data = data.get('docs', [])

    if not docs_data:
        return jsonify({'error': '文档列表不能为空'}), 400

    try:
        collection = client.get(name)
        docs = []
        for doc_data in docs_data:
            doc_kwargs = {}
            if doc_data.get('id'):
                doc_kwargs['id'] = doc_data['id']
            if doc_data.get('vector'):
                vec = doc_data['vector']
                # 字符串向量解析为列表
                if isinstance(vec, str):
                    vec = json.loads(vec)
                doc_kwargs['vector'] = vec
            if doc_data.get('fields'):
                doc_kwargs['fields'] = doc_data['fields']
            docs.append(Doc(**doc_kwargs))

        resp = collection.insert(docs)
        ok, output = format_response(resp)
        if ok:
            return jsonify({'message': f'成功插入 {len(docs)} 个文档', 'output': str(output)})
        else:
            return jsonify({'error': output}), 400
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/collections/<name>/docs', methods=['DELETE'])
def delete_docs(name):
    """删除文档"""
    client, err = require_client()
    if err:
        return err

    data = request.get_json(force=True)
    ids = data.get('ids', [])

    if not ids:
        return jsonify({'error': 'ID 列表不能为空'}), 400

    try:
        collection = client.get(name)
        resp = collection.delete(ids)
        ok, output = format_response(resp)
        if ok:
            return jsonify({'message': f'成功删除 {len(ids)} 个文档'})
        else:
            return jsonify({'error': output}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ============================================================
#  路由 — 向量搜索
# ============================================================

@app.route('/api/collections/<name>/query', methods=['POST'])
def query_collection(name):
    """向量搜索 — 按 vector 或 id 检索"""
    client, err = require_client()
    if err:
        return err

    data = request.get_json(force=True)
    vector = data.get('vector')
    doc_id = data.get('id')
    topk = data.get('topk', 10)
    filter_cond = data.get('filter')
    include_vector = data.get('include_vector', True)

    if not vector and not doc_id:
        return jsonify({'error': '请提供 vector 或 id 参数'}), 400

    try:
        collection = client.get(name)

        kwargs = {'topk': int(topk), 'include_vector': include_vector}
        if filter_cond:
            kwargs['filter'] = filter_cond

        if doc_id:
            resp = collection.query(id=doc_id, **kwargs)
        else:
            # 向量参数：字符串时先尝试 JSON 解析
            if isinstance(vector, str):
                try:
                    vector = json.loads(vector)
                except json.JSONDecodeError:
                    pass  # 作为文本查询交给 SDK 处理
            resp = collection.query(vector=vector, **kwargs)

        ok, results = format_response(resp)
        if ok:
            result_list = results if isinstance(results, list) else []
            return safe_jsonify({'results': result_list})
        else:
            return jsonify({'error': results}), 400
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


# ============================================================
#  路由 — 向量可视化（PCA 降维）
# ============================================================

@app.route('/api/collections/<name>/visualize')
def visualize_vectors(name):
    """获取向量 2D PCA 投影用于可视化"""
    if not NUMPY_AVAILABLE:
        return jsonify({'error': 'numpy 未安装，无法进行 PCA 降维'}), 500

    client, err = require_client()
    if err:
        return err

    topk = request.args.get('topk', 200, type=int)

    try:
        # 获取集合维度
        info_resp = client.describe(name)
        ok, info = format_response(info_resp)
        if not ok:
            return jsonify({'error': info}), 400

        # 从集合详情提取真实维度（支持 protobuf/dict）
        dimension = extract_dimension(info)

        # 查询文档（含向量）
        collection = client.get(name)
        random_vector = [random.random() for _ in range(dimension)]
        resp = collection.query(vector=random_vector, topk=topk, include_vector=True)
        ok, results = format_response(resp)
        if not ok:
            return jsonify({'error': results}), 400

        docs = results if isinstance(results, list) else []

        # 提取向量
        vectors, labels, fields_list = [], [], []
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            vec = doc.get('vector')
            if vec and len(vec) == dimension:
                vectors.append(vec)
                labels.append(doc.get('id', ''))
                fields_list.append(doc.get('fields', {}))

        if len(vectors) < 2:
            return jsonify({'error': f'向量数量不足（{len(vectors)}），至少需要 2 个'}), 400

        # PCA 降维至 2D
        arr = np.array(vectors, dtype=float)
        mean = np.mean(arr, axis=0)
        centered = arr - mean

        n_features = centered.shape[1]
        if n_features > 1:
            cov = np.cov(centered.T)
            eigenvalues, eigenvectors = np.linalg.eigh(cov)
            # 按特征值降序排列
            idx = np.argsort(eigenvalues)[::-1]
            top_2 = eigenvectors[:, idx[:2]]
            projected = centered @ top_2

            pos_var = eigenvalues[eigenvalues > 0]
            total_var = float(np.sum(pos_var)) if len(pos_var) > 0 else 1.0
            explained_var = [
                float(eigenvalues[idx[0]] / total_var * 100) if total_var > 0 else 0.0,
                float(eigenvalues[idx[1]] / total_var * 100) if total_var > 0 else 0.0
            ]
        else:
            projected = np.column_stack([centered[:, 0], np.zeros(len(centered))])
            explained_var = [100.0, 0.0]

        points = []
        for i in range(len(labels)):
            points.append({
                'x': float(projected[i, 0]),
                'y': float(projected[i, 1]),
                'id': labels[i],
                'fields': fields_list[i]
            })

        return safe_jsonify({
            'points': points,
            'explained_variance': explained_var,
            'total_docs': len(vectors),
            'dimension': dimension
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


# ============================================================
#  路由 — 工具
# ============================================================

@app.route('/api/generate_vector/<int:dimension>')
def generate_random_vector(dimension):
    """生成随机向量（用于测试插入和搜索）"""
    return jsonify({'vector': [round(random.random(), 6) for _ in range(dimension)]})


# ============================================================
# 启动 - pywebview 原生窗口
# ============================================================

def start_flask():
    """在后台线程启动 Flask 服务"""
    # 打包/桌面模式下必须关闭 debug 与 reloader，
    # reloader 会拉起子进程导致 PyInstaller 打包后闪退
    app.run(host='127.0.0.1', port=8899, debug=False)


def wait_for_server(url, timeout=15):
    """轮询等待 Flask 服务就绪，避免窗口先于服务打开导致白屏"""
    import time
    import urllib.request
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(url, timeout=1)
            return True
        except Exception:
            time.sleep(0.2)
    return False


if __name__ == '__main__':
    import threading
    import webview

    threading.Thread(target=start_flask, daemon=True).start()

    print()
    print('=' * 60)
    print('  DashVector 可视化工具（原生窗口模式）')
    print('=' * 60)
    print()

    if wait_for_server('http://127.0.0.1:8899/api/health'):
        # 关闭窗口即退出（Flask 线程为 daemon 线程，随主进程结束）
        webview.create_window(
            'DashVector-Manager',
            'http://127.0.0.1:8899',
            width=1280,
            height=820,
            min_size=(960, 640)
        )
        webview.start()
    else:
        print('Flask 服务启动失败，请检查端口 8899 是否被占用')
