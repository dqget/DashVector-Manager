#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
DashVector 可视化工具 — Flask 后端
提供阿里云 DashVector 向量数据库的可视化管理 API
"""

import hashlib
import html as html_lib
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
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
#  应用版本与更新检查
# ============================================================

# 当前版本号：CI 打包时由 git tag 生成 _version.py（见 build.yml），
# 源码运行时无该文件则使用下方默认值（发版时记得同步）
try:
    from _version import APP_VERSION
except ImportError:
    APP_VERSION = '1.0.0'

# 更新源仓库（GitHub Releases），可用环境变量 DVM_GITHUB_REPO 覆盖
GITHUB_REPO = os.environ.get('DVM_GITHUB_REPO', 'dqget/DashVector-Manager')


def parse_version(version_str):
    """
    解析版本号为可比较的元组，如 'v1.2.3' -> (1, 2, 3)。
    忽略预发布等非数字后缀（'-beta.1'），位数不足补 0。
    """
    s = (version_str or '').strip().lstrip('vV')
    parts = []
    for seg in s.split('.')[:3]:
        num = ''
        for ch in seg:
            if ch.isdigit():
                num += ch
            else:
                break
        parts.append(int(num) if num else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


# ---- 自动更新（仅 Windows 打包模式：下载新 exe -> 重命名交换 -> 重启）----

WINDOWS_ASSET_NAME = 'DashVector-Manager.exe'   # 与 build.yml 的 PyInstaller 产物名一致


def _is_frozen_windows():
    """是否为 Windows 打包（exe）运行模式"""
    return sys.platform == 'win32' and getattr(sys, 'frozen', False)


def can_auto_update():
    """自动替换安装包需满足：Windows 打包模式 + exe 所在目录可写"""
    if not _is_frozen_windows():
        return False
    try:
        probe = os.path.join(get_base_dir(), '.update_write_test')
        with open(probe, 'w'):
            pass
        os.remove(probe)
        return True
    except OSError:
        return False


class UpdateDownload:
    """更新包下载状态（全局单例，后台线程写、API 读）"""
    status = 'idle'        # idle / downloading / downloaded / error
    progress = 0           # 百分比 0-100；-1 表示未知总大小
    error = None


# 最新 Release 信息进程内缓存（避免检查+下载重复请求触发 GitHub 限流）
_release_cache = {'time': 0, 'data': None}


def fetch_latest_release():
    """
    拉取最新 Release 信息（带 60 秒进程内缓存，检查与下载共用一份）。
    优先走 GitHub API；匿名限流（403）时回退到 releases.atom 订阅源
    （借鉴 AnotherRedisDesktopManager 的做法，atom 不受 API 限流约束）。
    注意：atom 会包含预发布版本，且回退结果不含资产 sha256，下载时跳过校验。
    """
    now = time.time()
    if _release_cache['data'] is not None and now - _release_cache['time'] < 60:
        return _release_cache['data']

    req = urllib.request.Request(
        f'https://api.github.com/repos/{GITHUB_REPO}/releases/latest',
        headers={
            'User-Agent': 'DashVector-Manager',
            'Accept': 'application/vnd.github+json',
        })
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        if e.code != 403:
            raise
        # API 匿名限流，回退 atom 订阅源（首条 entry 即最新 Release）
        data = _fetch_latest_release_from_atom()

    _release_cache['time'] = now
    _release_cache['data'] = data
    return data


def _fetch_latest_release_from_atom():
    """解析 releases.atom 订阅源，返回与 API 结构兼容的最小 Release 字典"""
    feed_req = urllib.request.Request(
        f'https://github.com/{GITHUB_REPO}/releases.atom',
        headers={'User-Agent': 'DashVector-Manager'})
    with urllib.request.urlopen(feed_req, timeout=8) as resp:
        root = ET.fromstring(resp.read().decode('utf-8'))
    ns = {'a': 'http://www.w3.org/2005/Atom'}
    entry = root.find('a:entry', ns)
    if entry is None:
        raise RuntimeError('更新源信息异常（atom 无条目）')

    tag = (entry.findtext('a:title', '', ns) or '').strip()
    if not tag:
        raise RuntimeError('更新源信息异常（无法解析版本号）')
    link = entry.find('a:link', ns)
    # atom 的发布说明是 HTML，去标签转纯文本
    notes_html = entry.findtext('a:content', '', ns) or ''
    notes = html_lib.unescape(re.sub(r'<[^>]+>', '', notes_html)).strip()
    return {
        'tag_name': tag,
        'html_url': link.get('href') if link is not None else f'https://github.com/{GITHUB_REPO}/releases',
        'body': notes,
        'assets': [],     # atom 不提供资产列表与 sha256
    }


def _download_update_worker():
    """后台下载最新版 Windows 安装包到 exe 同目录（.new 结尾）"""
    try:
        release = fetch_latest_release()
        asset = next((a for a in release.get('assets', [])
                      if a.get('name') == WINDOWS_ASSET_NAME), None)

        dest = os.path.join(get_base_dir(), WINDOWS_ASSET_NAME + '.new')
        if asset is not None:
            download_url = asset['browser_download_url']
            digest = asset.get('digest') or ''
            expect_sha256 = digest[7:] if digest.startswith('sha256:') else None
        else:
            # atom 回退结果无资产信息：按固定命名规则拼下载地址，跳过 sha256 校验
            tag = (release.get('tag_name') or '').strip()
            download_url = f'https://github.com/{GITHUB_REPO}/releases/download/{tag}/{WINDOWS_ASSET_NAME}'
            expect_sha256 = None

        # GitHub 资产下载地址会 302 到对象存储，urllib 自动跟随
        req = urllib.request.Request(download_url,
                                     headers={'User-Agent': 'DashVector-Manager'})
        sha = hashlib.sha256()
        with urllib.request.urlopen(req, timeout=120) as resp, \
                open(dest + '.part', 'wb') as f:
            total = int(resp.headers.get('Content-Length') or 0)
            done = 0
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                sha.update(chunk)
                done += len(chunk)
                UpdateDownload.progress = round(done * 100 / total, 1) if total else -1

        if expect_sha256 and sha.hexdigest() != expect_sha256:
            os.remove(dest + '.part')
            raise RuntimeError('安装包校验失败（sha256 不匹配），已放弃本次更新')

        os.replace(dest + '.part', dest)
        UpdateDownload.status = 'downloaded'
        UpdateDownload.progress = 100
    except Exception as e:
        UpdateDownload.status = 'error'
        UpdateDownload.error = str(e)


def cleanup_update_files():
    """启动时清理上次自动更新残留（旧 exe 备份与未完成下载）"""
    if not _is_frozen_windows():
        return
    for suffix in ('.old', '.new.part', '.new'):
        path = os.path.join(get_base_dir(), WINDOWS_ASSET_NAME + suffix)
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass    # 旧进程可能尚未完全退出，留待下次启动清理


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
#  本地 Embedding 模型配置存储（embeddings.json）
# ============================================================

EMBEDDINGS_FILE = os.path.join(get_base_dir(), 'embeddings.json')

# DashScope 的 OpenAI 兼容模式 embeddings 端点
DASHSCOPE_COMPATIBLE_EMBEDDINGS_URL = 'https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings'

# 常见 Embedding 模型支持的向量维度（用于自动适配目标集合维度时校验）
# 列表: 支持的离散维度，单元素表示固定维度不可调；('range', 上限): 支持 1~上限任意维度
EMBEDDING_MODEL_DIMENSIONS = {
    # DashScope
    'text-embedding-v1': [1536],
    'text-embedding-v2': [1536],
    'text-embedding-v3': [1024, 768, 512, 256, 128, 64],
    'text-embedding-v4': [2048, 1536, 1024, 768, 512, 256, 128, 64],
    'qwen3.7-text-embedding': [2560, 2048, 1536, 1024, 768, 512, 256],
    # OpenAI
    'text-embedding-3-small': ('range', 1536),
    'text-embedding-3-large': ('range', 3072),
    'text-embedding-ada-002': [1536],
}


class EmbeddingStore:
    """管理本地保存的 Embedding 模型配置（name / provider / api_key / model / dimension / base_url）"""
    _lock = threading.Lock()

    @staticmethod
    def load():
        """读取全部 Embedding 模型配置，文件不存在或损坏时返回空列表"""
        try:
            with open(EMBEDDINGS_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    @staticmethod
    def save(embeddings):
        with open(EMBEDDINGS_FILE, 'w', encoding='utf-8') as f:
            json.dump(embeddings, f, ensure_ascii=False, indent=2)

    @staticmethod
    def get(name):
        """按名称查找模型配置"""
        for emb in EmbeddingStore.load():
            if emb.get('name') == name:
                return emb
        return None

    @staticmethod
    def upsert(entry):
        """添加模型（同名覆盖）"""
        with EmbeddingStore._lock:
            embeddings = [e for e in EmbeddingStore.load() if e.get('name') != entry['name']]
            embeddings.append(entry)
            EmbeddingStore.save(embeddings)

    @staticmethod
    def delete(name):
        """删除指定模型配置，返回剩余数量"""
        with EmbeddingStore._lock:
            embeddings = [e for e in EmbeddingStore.load() if e.get('name') != name]
            EmbeddingStore.save(embeddings)
        return len(embeddings)


def describe_supported_dimensions(spec):
    """把维度支持描述转为可读文本，用于错误提示"""
    if isinstance(spec, tuple) and spec[0] == 'range':
        return f'1~{spec[1]} 任意维度'
    if len(spec) == 1:
        return f'固定 {spec[0]} 维'
    return '、'.join(str(v) for v in spec) + ' 维'


def validate_model_dimension(model, dimension):
    """
    校验模型是否支持目标向量维度。
    返回 None 表示支持（或模型未知，交给 API 校验）；否则返回错误提示信息。
    """
    spec = EMBEDDING_MODEL_DIMENSIONS.get(model)
    if spec is None:
        return None   # 未知模型：无法本地预校验，透传给 API 处理

    if isinstance(spec, tuple) and spec[0] == 'range':
        if not (1 <= dimension <= spec[1]):
            return (f'模型 {model} 支持的向量维度范围为 1~{spec[1]} 维，'
                    f'目标集合要求的 {dimension} 维超出范围')
        return None

    if dimension not in spec:
        if len(spec) == 1:
            return (f'模型 {model} 的向量维度固定为 {spec[0]} 维，不支持调整输出维度，'
                    f'与目标集合要求的 {dimension} 维不匹配')
        return (f'模型 {model} 支持的向量维度为 {describe_supported_dimensions(spec)}，'
                f'不包含目标集合要求的 {dimension} 维')
    return None


def call_embedding_api(entry, texts, dimension=None):
    """
    调用 OpenAI 兼容的 embeddings API，将文本转为向量。
    entry: {provider, api_key, model, base_url}
    texts: 文本列表
    dimension: 目标向量维度（如目标集合的维度）。指定时通过 dimensions 参数下发给 API，
               使输出维度与目标匹配；已知模型会先做支持性校验，不支持时抛出
               包含支持维度范围的 ValueError。
    返回向量列表（与 texts 等长）；失败时抛出 ValueError。
    """
    provider = entry.get('provider')
    if provider == 'dashscope':
        url = DASHSCOPE_COMPATIBLE_EMBEDDINGS_URL
    elif provider == 'openai':
        base_url = (entry.get('base_url') or '').strip().rstrip('/')
        if not base_url:
            raise ValueError('OpenAI 兼容提供商需要填写 Base URL')
        url = base_url + '/embeddings'
    else:
        raise ValueError(f'不支持的提供商: {provider}')

    model = entry.get('model')
    payload = {'model': model, 'input': texts}

    if dimension:
        try:
            dimension = int(dimension)
        except (TypeError, ValueError):
            raise ValueError(f'目标向量维度无效: {dimension}')

        # 已知模型先校验维度支持性，给出明确的错误提示
        err = validate_model_dimension(model, dimension)
        if err:
            raise ValueError(err + '；请更换 Embedding 模型，或调整集合的向量维度')

        # 仅在需要调整输出维度时下发 dimensions 参数：
        # 固定维度模型不支持该参数（校验已保证维度等于固定值，无需调整）；
        # 未知模型在目标维度与配置记录的默认维度一致时也无需调整，
        # 避免不支持该参数的服务端报错
        spec = EMBEDDING_MODEL_DIMENSIONS.get(model)
        if spec is None:
            if dimension != entry.get('dimension'):
                payload['dimensions'] = dimension
        elif not (isinstance(spec, list) and len(spec) == 1):
            payload['dimensions'] = dimension

    req = urllib.request.Request(url, data=json.dumps(payload).encode('utf-8'), method='POST', headers={
        'Content-Type': 'application/json',
        'Authorization': f"Bearer {entry.get('api_key', '')}"
    })

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode('utf-8', errors='replace')[:500]
        except Exception:
            body = ''
        raise ValueError(f'Embedding API 返回 {e.code}: {body}')
    except urllib.error.URLError as e:
        raise ValueError(f'无法访问 Embedding API ({url}): {e.reason}')
    except json.JSONDecodeError:
        raise ValueError('Embedding API 返回了非 JSON 响应')

    vectors = [item.get('embedding') for item in data.get('data', [])]
    if not vectors or not vectors[0]:
        raise ValueError('Embedding API 响应中没有向量数据')
    return vectors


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
    return render_template('index.html', app_version=APP_VERSION)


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
#  路由 - Embedding 模型管理
# ============================================================

@app.route('/api/embeddings', methods=['GET'])
def list_saved_embeddings():
    """列出本地保存的 Embedding 模型（API Key 脱敏，不返回明文）"""
    embeddings = [{
        'name': e.get('name', ''),
        'provider': e.get('provider', ''),
        'model': e.get('model', ''),
        'dimension': e.get('dimension'),
        'base_url': e.get('base_url', ''),
        'api_key_masked': mask_api_key(e.get('api_key', ''))
    } for e in EmbeddingStore.load()]
    return jsonify({'embeddings': embeddings})


@app.route('/api/embeddings', methods=['POST'])
def add_saved_embedding():
    """添加/编辑 Embedding 模型（编辑时携带 original_name）"""
    data = request.get_json(force=True)
    name = (data.get('name') or '').strip()
    provider = (data.get('provider') or '').strip()
    api_key = (data.get('api_key') or '').strip()
    model = (data.get('model') or '').strip()
    base_url = (data.get('base_url') or '').strip()
    original_name = (data.get('original_name') or '').strip()

    try:
        dimension = int(data.get('dimension') or 0)
    except (TypeError, ValueError):
        dimension = 0

    if not name or not model:
        return jsonify({'error': '模型名称和模型 ID 不能为空'}), 400
    if provider not in ('dashscope', 'openai'):
        return jsonify({'error': '提供商必须是 dashscope 或 openai'}), 400
    if dimension <= 0:
        return jsonify({'error': '向量维度必须是正整数'}), 400
    if provider == 'openai' and not base_url:
        return jsonify({'error': 'OpenAI 兼容提供商需要填写 Base URL'}), 400

    # 编辑模式下 API Key 可留空，沿用原模型已保存的 Key
    if not api_key and original_name:
        old = EmbeddingStore.get(original_name)
        if old:
            api_key = old.get('api_key', '')

    if not api_key:
        return jsonify({'error': 'API Key 不能为空'}), 400

    # 重名检查：新增时同名已存在报错；编辑改名时新名称与其他模型重名报错
    existing = EmbeddingStore.get(name)
    if existing and name != original_name:
        return jsonify({'error': f'模型名称 {name} 已存在，请换一个名称'}), 400

    entry = {
        'name': name,
        'provider': provider,
        'api_key': api_key,
        'model': model,
        'dimension': dimension
    }
    if provider == 'openai':
        entry['base_url'] = base_url

    EmbeddingStore.upsert(entry)

    # 编辑时重命名：删除旧配置
    if original_name and original_name != name:
        EmbeddingStore.delete(original_name)

    return jsonify({'message': f'Embedding 模型 {name} 已保存'})


@app.route('/api/embeddings/<name>', methods=['DELETE'])
def delete_saved_embedding(name):
    """删除已保存的 Embedding 模型"""
    if EmbeddingStore.get(name) is None:
        return jsonify({'error': f'Embedding 模型 {name} 不存在'}), 404

    EmbeddingStore.delete(name)
    return jsonify({'message': f'Embedding 模型 {name} 已删除'})


@app.route('/api/embeddings/test', methods=['POST'])
def test_saved_embedding():
    """测试 Embedding 模型配置是否可用（不影响已保存的模型）"""
    data = request.get_json(force=True)

    provider = (data.get('provider') or '').strip()
    api_key = (data.get('api_key') or '').strip()
    model = (data.get('model') or '').strip()
    base_url = (data.get('base_url') or '').strip()
    original_name = (data.get('original_name') or '').strip()

    # 编辑模式下 Key 可留空，回退到已保存的配置
    if not api_key and original_name:
        old = EmbeddingStore.get(original_name)
        if old:
            api_key = old.get('api_key', '')
            provider = provider or old.get('provider', '')
            base_url = base_url or old.get('base_url', '')

    if not api_key or not model:
        return jsonify({'error': 'API Key 和模型 ID 不能为空'}), 400

    try:
        vectors = call_embedding_api(
            {'provider': provider, 'api_key': api_key, 'model': model, 'base_url': base_url},
            ['测试']
        )
        return jsonify({'success': True, 'message': f'调用成功，返回维度 {len(vectors[0])}', 'dimension': len(vectors[0])})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/embeddings/<name>/embed', methods=['POST'])
def embed_text(name):
    """用指定 Embedding 模型将文本转为向量（用于文本搜索）。
    传入 collection 时自动检测目标集合的向量维度，并动态调整模型输出维度使其匹配；
    也可通过 dimension 显式指定目标维度。
    """
    entry = EmbeddingStore.get(name)
    if entry is None:
        return jsonify({'error': f'Embedding 模型 {name} 不存在'}), 404

    data = request.get_json(force=True)
    text = (data.get('text') or '').strip()
    if not text:
        return jsonify({'error': 'text 不能为空'}), 400

    collection_name = (data.get('collection') or '').strip()
    target_dim = data.get('dimension')

    # 自动检测目标集合的向量维度（显式传入 dimension 时跳过）
    if not target_dim and collection_name:
        client, err = require_client()
        if err:
            return jsonify({'error': '自动检测集合维度需要先连接 DashVector'}), 401
        try:
            info_resp = client.describe(collection_name)
            ok, info = format_response(info_resp)
            if not ok:
                return jsonify({'error': f'获取集合 {collection_name} 维度失败: {info}'}), 400
            target_dim = extract_dimension(info)
        except Exception as e:
            traceback.print_exc()
            return jsonify({'error': f'获取集合 {collection_name} 维度失败: {str(e)}'}), 500

    try:
        vectors = call_embedding_api(entry, [text], dimension=target_dim)
        return jsonify({'vector': vectors[0], 'dimension': len(vectors[0])})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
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
#  路由 - 版本与更新检查
# ============================================================

@app.route('/api/version')
def get_version():
    """返回当前应用版本号"""
    return jsonify({'version': APP_VERSION})


@app.route('/api/check_update')
def check_update():
    """
    检查 GitHub Releases 上的最新正式版。
    拉取最新 Release 的 tag 与发布说明，与本地 APP_VERSION 比较，
    由前端决定如何提示（发现新版本弹窗 / 已是最新 toast）。
    can_auto_update 标识当前环境是否支持自动替换安装包（Windows 打包模式）。
    """
    if not GITHUB_REPO or '/' not in GITHUB_REPO:
        return jsonify({'error': '未配置更新源仓库（GITHUB_REPO）'}), 500

    try:
        data = fetch_latest_release()
    except Exception as e:
        return jsonify({'error': f'检查更新失败，无法访问 GitHub：{e}'}), 502

    latest_version = (data.get('tag_name') or '').strip().lstrip('vV')
    if not latest_version:
        return jsonify({'error': '检查更新失败：Release 信息异常'}), 502

    return jsonify({
        'current_version': APP_VERSION,
        'latest_version': latest_version,
        'has_update': parse_version(latest_version) > parse_version(APP_VERSION),
        'release_url': data.get('html_url'),
        'release_notes': data.get('body') or '',
        'published_at': data.get('published_at'),
        'can_auto_update': can_auto_update(),
    })


@app.route('/api/download_update', methods=['POST'])
def download_update():
    """后台线程下载最新版安装包（仅 Windows 打包模式），进度经 /api/download_progress 查询"""
    if not can_auto_update():
        return jsonify({'error': '当前环境不支持自动更新（需 Windows 打包模式且目录可写）'}), 400
    if UpdateDownload.status == 'downloading':
        return jsonify({'ok': True})     # 已在下载中，直接返回
    UpdateDownload.status = 'downloading'
    UpdateDownload.progress = 0
    UpdateDownload.error = None
    threading.Thread(target=_download_update_worker, daemon=True).start()
    return jsonify({'ok': True})


@app.route('/api/download_progress')
def download_progress():
    """查询更新包下载进度"""
    return jsonify({
        'status': UpdateDownload.status,
        'progress': UpdateDownload.progress,
        'error': UpdateDownload.error,
    })


@app.route('/api/apply_update', methods=['POST'])
def apply_update():
    """
    用已下载的新版本替换当前 exe 并重启。
    Windows 允许重命名运行中的 exe（不允许覆盖），因此走三步交换：
    当前 exe -> .old；.new -> 当前 exe；拉起新进程后退出旧进程。
    """
    if not _is_frozen_windows():
        return jsonify({'error': '当前环境不支持自动更新'}), 400

    exe = os.path.abspath(sys.executable)
    new_exe = exe + '.new'
    if not os.path.exists(new_exe):
        return jsonify({'error': '新版本尚未下载完成'}), 400

    try:
        old_exe = exe + '.old'
        if os.path.exists(old_exe):
            os.remove(old_exe)
        os.rename(exe, old_exe)      # 运行中的 exe 可重命名
        os.rename(new_exe, exe)
    except OSError as e:
        return jsonify({'error': f'替换安装包失败（目录可能不可写或文件被占用）：{e}'}), 500

    def _restart():
        time.sleep(1.0)              # 先让本接口的响应送达前端
        subprocess.Popen([exe, '--update-restart'])
        os._exit(0)                  # 立即退出旧进程（释放 8899 端口）

    threading.Thread(target=_restart, daemon=True).start()
    return jsonify({'ok': True, 'version': APP_VERSION})


@app.route('/api/open_url', methods=['POST'])
def open_url():
    """用系统默认浏览器打开外部链接（pywebview 窗口内 JS 无法可靠跳转）"""
    data = request.get_json(force=True)
    url = (data.get('url') or '').strip()
    # 仅放行 http(s) 链接
    if not url.startswith(('http://', 'https://')):
        return jsonify({'error': '非法链接'}), 400
    webbrowser.open(url)
    return jsonify({'ok': True})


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

    # 自动更新重启场景：稍等旧进程退出、释放 8899 端口后再启动
    if '--update-restart' in sys.argv:
        time.sleep(2)

    # 清理上次自动更新残留的 .old / .new 文件
    cleanup_update_files()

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
