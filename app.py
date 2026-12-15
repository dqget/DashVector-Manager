#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
DashVector 可视化工具 — Flask 后端
提供阿里云 DashVector 向量数据库的可视化管理 API
"""

import json
import logging
import math
import os
import platform
import random
import re
import shutil
import sys
import threading
import traceback
import urllib.error
import urllib.parse
import urllib.request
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
#  CORS 支持 - 仅放行本地来源（127.0.0.1 / localhost / ::1）
# ============================================================

# 本机回环主机名：只有这些来源才允许跨域调用本服务。
# pywebview 窗口与浏览器直连 8899 均属同源请求，不受影响；
# 静态预览代理（本机其它端口）也在此白名单内。
LOCAL_ORIGIN_HOSTS = {'127.0.0.1', 'localhost', '::1'}


def is_local_origin(origin):
    """判断 Origin 是否为本机来源（localhost / 127.0.0.1 / ::1 的 http(s) 地址）"""
    if not origin:
        return False
    try:
        parsed = urllib.parse.urlsplit(origin)
    except ValueError:
        return False
    if parsed.scheme not in ('http', 'https'):
        return False
    return (parsed.hostname or '').lower() in LOCAL_ORIGIN_HOSTS


@app.after_request
def add_cors_headers(resp):
    """仅对本地来源回显跨域头，拒绝其它站点跨域调用本服务 API"""
    origin = request.headers.get('Origin')
    if not is_local_origin(origin):
        return resp
    # 回显具体来源而非 *，同时声明按 Origin 变化，避免缓存串味
    resp.headers['Access-Control-Allow-Origin'] = origin
    resp.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS'
    resp.headers['Access-Control-Allow-Headers'] = 'Content-Type'
    resp.headers.add('Vary', 'Origin')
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
#  配置文件路径解析（connections.json / embeddings.json）
#  所有路径都从这里出，不要在别处拼路径
# ============================================================

APP_DIR_NAME = 'DashVector-Manager'          # Windows / macOS 的目录名
LINUX_APP_DIR_NAME = 'dashvector-manager'    # Linux 按 XDG 惯例用小写
PORTABLE_FLAG_NAME = 'portable.flag'
CONFIG_DIR_ENV = 'DVM_CONFIG_DIR'
CONFIG_FILE_NAMES = ('connections.json', 'embeddings.json')

logger = logging.getLogger('dashvector.config')

# 可注入的配置根目录：显式赋值（或测试 monkeypatch）后优先于环境变量与平台默认值
CONFIG_DIR_OVERRIDE = None


def get_base_dir():
    """应用根目录：PyInstaller 打包后取 exe 所在目录（便携模式与历史版本的存放位置）"""
    if getattr(sys, 'frozen', False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def is_portable_mode(base_dir=None):
    """应用根目录下存在 portable.flag 时视为便携模式"""
    base = get_base_dir() if base_dir is None else base_dir
    return os.path.isfile(os.path.join(base, PORTABLE_FLAG_NAME))


def get_platform_config_dir(system=None, env=None):
    """
    按操作系统给出标准配置目录（不含便携模式与环境变量覆盖）：
      Windows: %APPDATA%\\DashVector-Manager
      macOS:   ~/Library/Application Support/DashVector-Manager
      Linux:   $XDG_CONFIG_HOME/dashvector-manager（默认 ~/.config/dashvector-manager）
    """
    env = os.environ if env is None else env
    system = platform.system() if system is None else system

    if system == 'Windows':
        base = env.get('APPDATA') or os.path.join(os.path.expanduser('~'), 'AppData', 'Roaming')
        return os.path.join(base, APP_DIR_NAME)
    if system == 'Darwin':
        home = os.path.expanduser('~')
        return os.path.join(home, 'Library', 'Application Support', APP_DIR_NAME)
    base = env.get('XDG_CONFIG_HOME') or os.path.join(os.path.expanduser('~'), '.config')
    return os.path.join(base, LINUX_APP_DIR_NAME)


def get_config_dir(root=None):
    """
    解析配置文件所在目录，优先级从高到低：
      1. 显式注入的 root（测试 / 调用方指定）
      2. 环境变量 DVM_CONFIG_DIR 指定的目录（便携部署到 U 盘等场景）
      3. 应用根目录存在 portable.flag（沿用旧的 exe/项目目录逻辑）
      4. 系统标准配置目录
    """
    if root is None:
        root = CONFIG_DIR_OVERRIDE
    if root:
        return os.path.abspath(os.path.expanduser(str(root)))

    env_dir = (os.environ.get(CONFIG_DIR_ENV) or '').strip()
    if env_dir:
        return os.path.abspath(os.path.expanduser(os.path.expandvars(env_dir)))

    if is_portable_mode():
        return get_base_dir()

    return os.path.abspath(get_platform_config_dir())


def get_config_file(name, root=None):
    """配置文件名 → 绝对路径"""
    return os.path.join(get_config_dir(root), name)


def get_connections_file():
    return get_config_file('connections.json')


def get_embeddings_file():
    return get_config_file('embeddings.json')


def restrict_file_permissions(path):
    """POSIX 下把配置文件权限收紧到 0600（内含明文 API Key）；Windows 依赖用户目录隔离"""
    if os.name == 'nt':
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def write_json_config(path, data):
    """写入 JSON 配置文件：自动建目录，新建文件在 POSIX 下设 0600"""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    existed = os.path.exists(path)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    if not existed:
        restrict_file_permissions(path)


def _backup_path(path):
    """旧配置文件的备份名：优先 *.bak，已存在则追加序号避免覆盖历史备份"""
    candidate = path + '.bak'
    index = 1
    while os.path.exists(candidate):
        candidate = f'{path}.bak.{index}'
        index += 1
    return candidate


def migrate_legacy_config(target_dir=None, legacy_dir=None):
    """
    首次启动迁移：把旧目录（exe/项目目录）里的配置文件搬到当前配置目录。
      - 新位置没有、旧位置有：复制到新位置，旧文件改名为 *.bak
      - 两边都有：以新位置为准，旧文件改名为 *.bak（不静默覆盖新文件）
      - 两边都没有：什么都不做
    便携模式下新旧位置相同，直接跳过。返回 [(文件名, 处理方式)]，整体记一条日志。
    """
    target = get_config_dir(target_dir)
    legacy = os.path.abspath(get_base_dir() if legacy_dir is None else legacy_dir)
    if os.path.normcase(target) == os.path.normcase(legacy):
        return []

    migrated = []
    for name in CONFIG_FILE_NAMES:
        src = os.path.join(legacy, name)
        dst = os.path.join(target, name)
        if not os.path.isfile(src):
            continue

        if os.path.exists(dst):
            action = '保留新文件'
        else:
            try:
                os.makedirs(target, exist_ok=True)
                shutil.copy2(src, dst)
            except OSError as exc:
                logger.warning('配置迁移：复制 %s 到 %s 失败：%s', src, dst, exc)
                continue
            restrict_file_permissions(dst)
            action = '已复制'

        backup = _backup_path(src)
        try:
            os.replace(src, backup)
        except OSError as exc:
            logger.warning('配置迁移：备份 %s 失败：%s', src, exc)
            continue
        migrated.append((name, action))

    if migrated:
        detail = '；'.join(f'{name}（{action}，旧文件已备份）' for name, action in migrated)
        logger.info('配置迁移 %s → %s：%s', legacy, target, detail)
    return migrated


class ConnectionStore:
    """管理本地保存的 DashVector 连接配置（name / api_key / endpoint）"""
    _lock = threading.Lock()

    @staticmethod
    def path():
        """连接配置文件路径（每次按当前配置目录解析，便于便携模式与测试注入）"""
        return get_connections_file()

    @staticmethod
    def load():
        """读取全部连接配置，文件不存在或损坏时返回空列表"""
        try:
            with open(ConnectionStore.path(), 'r', encoding='utf-8') as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    @staticmethod
    def save(connections):
        write_json_config(ConnectionStore.path(), connections)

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
    def path():
        """Embedding 配置文件路径（每次按当前配置目录解析）"""
        return get_embeddings_file()

    @staticmethod
    def load():
        """读取全部 Embedding 模型配置，文件不存在或损坏时返回空列表"""
        try:
            with open(EmbeddingStore.path(), 'r', encoding='utf-8') as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    @staticmethod
    def save(embeddings):
        write_json_config(EmbeddingStore.path(), embeddings)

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


def normalize_dimension(value):
    """
    把维度值安全转换为正整数，非法时返回 None。
    容忍 '512'、512.0、'512.0' 等写法；0、负数、布尔值、
    非数字字符串、None 一律视为无效。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        dim = int(value)
    except (TypeError, ValueError, OverflowError):
        # 字符串/浮点写法（如 '512.0'）再试一次浮点解析
        try:
            dim = int(float(value))
        except (TypeError, ValueError, OverflowError):
            return None
    return dim if dim > 0 else None


def extract_dimension(info, default=128):
    """
    从集合详情（dict 或 protobuf CollectionInfo）提取向量维度。
    protobuf 对象直接访问 .dimension；dict 走多字段兼容。
    维度值缺失或非数字时返回 default，不抛异常。
    """
    if info is None:
        return default
    # protobuf CollectionInfo: 有 dimension 属性
    if hasattr(info, 'dimension'):
        dim = normalize_dimension(getattr(info, 'dimension', None))
        if dim:
            return dim
    # dict: 兼容多种字段名
    if isinstance(info, dict):
        for key in ('dimension', 'dims', 'dim'):
            dim = normalize_dimension(info.get(key))
            if dim:
                return dim
        # MessageToDict 转出的 camelCase 键名兜底
        for key in info:
            if 'dimension' in key.lower():
                dim = normalize_dimension(info[key])
                if dim:
                    return dim
    return default


# ============================================================
#  过滤表达式构造（DashVector filter 语法）
# ============================================================

# DashVector filter 表达式：<field> <operator> <value>，
# 多条条件用 and / or 组合，支持括号。字符串值用引号包裹，
# 列表值用 (v1, v2) 形式。参考官方条件过滤检索文档。

# 字段名规则：字母或下划线开头，仅含字母、数字、下划线
FILTER_FIELD_PATTERN = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
FILTER_FIELD_MAX_LENGTH = 128
FILTER_MAX_CONDITIONS = 20
FILTER_MAX_STRING_LENGTH = 1024
FILTER_MAX_EXPRESSION_LENGTH = 4096

FILTER_LOGICS = ('and', 'or')
FILTER_OPERATORS = ('=', '!=', '>', '>=', '<', '<=', 'in', 'not in', 'like')
FILTER_LIST_OPERATORS = ('in', 'not in')
FILTER_VALUE_TYPES = ('string', 'number', 'boolean', 'string_list', 'number_list')
FILTER_LIST_VALUE_TYPES = ('string_list', 'number_list')
# 与逻辑运算符/字面量同名的字段无法安全出现在表达式中
FILTER_RESERVED_FIELDS = frozenset({
    'and', 'or', 'not', 'in', 'like', 'true', 'false', 'null'
})


class FilterExpressionError(ValueError):
    """结构化过滤条件无法转换为合法的 DashVector 表达式。"""


def validate_filter_field(field):
    """
    校验过滤字段名（基本校验，不做 Schema 存在性检查）。
    合法时返回 None，否则返回错误提示。
    """
    if not isinstance(field, str) or not field.strip():
        return '字段名不能为空'
    name = field.strip()
    if len(name) > FILTER_FIELD_MAX_LENGTH:
        return f'字段名长度不能超过 {FILTER_FIELD_MAX_LENGTH} 个字符'
    if not FILTER_FIELD_PATTERN.match(name):
        return f'字段名 "{name}" 不合法：需以字母或下划线开头，且只能包含字母、数字、下划线'
    if name.lower() in FILTER_RESERVED_FIELDS:
        return f'字段名 "{name}" 是保留字，不能作为过滤字段'
    return None


def _escape_filter_string(value):
    """把值转为带双引号的 DashVector 字符串字面量。"""
    if isinstance(value, bool) or value is None:
        raise FilterExpressionError('字符串值无效')
    text = str(value)
    if len(text) > FILTER_MAX_STRING_LENGTH:
        raise FilterExpressionError(f'字符串值长度不能超过 {FILTER_MAX_STRING_LENGTH} 个字符')
    if any(ch in text for ch in ('\n', '\r', '\x00')):
        raise FilterExpressionError('字符串值不能包含换行符或空字符')
    escaped = text.replace('\\', '\\\\').replace('"', '\\"')
    return f'"{escaped}"'


def _format_filter_number(value):
    """把值转为 DashVector 数值字面量（int / float）。"""
    if isinstance(value, bool) or value is None:
        raise FilterExpressionError('数值无效')

    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise FilterExpressionError('数值不能为空')
        try:
            number = float(text)
        except ValueError:
            raise FilterExpressionError(f'数值 "{value}" 不合法')
    elif isinstance(value, (int, float)):
        number = value
    else:
        raise FilterExpressionError(f'数值 "{value}" 不合法')

    if isinstance(number, float) and not math.isfinite(number):
        raise FilterExpressionError('数值必须是有限数字')
    if isinstance(number, int):
        return str(number)
    if number.is_integer():
        return str(int(number))
    return repr(number)


def _format_filter_boolean(value):
    """把值转为 true / false 字面量。"""
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ('true', 'false'):
            return text
    raise FilterExpressionError(f'布尔值 "{value}" 不合法，只能是 true 或 false')


def _split_filter_list(value):
    """把列表值统一拆成元素列表，支持数组或英文逗号分隔字符串。"""
    if isinstance(value, str):
        items = [item.strip() for item in value.split(',')]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise FilterExpressionError('列表值必须是数组或英文逗号分隔的字符串')

    if not items or any(isinstance(item, str) and not item.strip() for item in items):
        raise FilterExpressionError('列表值不能为空，多个值请用英文逗号分隔')
    if len(items) > 100:
        raise FilterExpressionError('列表值最多支持 100 个元素')
    return items


def format_filter_value(value, value_type='string'):
    """按值类型格式化过滤值字面量。"""
    if not isinstance(value_type, str) or value_type.strip().lower() not in FILTER_VALUE_TYPES:
        raise FilterExpressionError(f'不支持的值类型: {value_type}')
    value_type = value_type.strip().lower()

    if value_type == 'string':
        return _escape_filter_string(value)
    if value_type == 'number':
        return _format_filter_number(value)
    if value_type == 'boolean':
        return _format_filter_boolean(value)
    if value_type == 'string_list':
        items = _split_filter_list(value)
        return '(' + ', '.join(_escape_filter_string(item) for item in items) + ')'
    # number_list
    items = _split_filter_list(value)
    return '(' + ', '.join(_format_filter_number(item) for item in items) + ')'


def build_filter_condition(field, operator, value, value_type='string'):
    """
    构造单条过滤条件，返回形如 ``age > 18`` 的表达式。
    参数不合法时抛出 FilterExpressionError。
    """
    err = validate_filter_field(field)
    if err:
        raise FilterExpressionError(err)

    if not isinstance(operator, str) or not operator.strip():
        raise FilterExpressionError('运算符不能为空')
    op = operator.strip().lower()
    if op not in FILTER_OPERATORS:
        raise FilterExpressionError(
            f'不支持的运算符 "{operator}"，可选: {", ".join(FILTER_OPERATORS)}'
        )

    if not isinstance(value_type, str) or value_type.strip().lower() not in FILTER_VALUE_TYPES:
        raise FilterExpressionError(f'不支持的值类型: {value_type}')
    vtype = value_type.strip().lower()

    if op == 'like' and vtype != 'string':
        raise FilterExpressionError('like 运算符只支持字符串值')
    if op in FILTER_LIST_OPERATORS and vtype not in FILTER_LIST_VALUE_TYPES:
        raise FilterExpressionError(
            f'{op} 运算符需要列表值类型（string_list 或 number_list）'
        )
    if op not in FILTER_LIST_OPERATORS and vtype in FILTER_LIST_VALUE_TYPES:
        raise FilterExpressionError(
            f'{op} 运算符不支持列表值类型，请改用 in 或 not in'
        )
    if vtype == 'boolean' and op not in ('=', '!='):
        raise FilterExpressionError('布尔值只支持 = 或 != 运算符')

    return f'{field.strip()} {op} {format_filter_value(value, vtype)}'


def build_filter_expression(conditions, logic='and'):
    """
    把结构化条件转换为一整条 DashVector 过滤表达式。

    conditions: [{field, operator, value, value_type}, ...]
    logic:      'and' / 'or'，多条条件时的组合方式
    返回表达式字符串；无有效条件时返回空串（表示不过滤）。
    """
    if conditions is None:
        conditions = []
    if not isinstance(conditions, (list, tuple)):
        raise FilterExpressionError('conditions 必须是条件数组')
    if len(conditions) > FILTER_MAX_CONDITIONS:
        raise FilterExpressionError(f'最多支持 {FILTER_MAX_CONDITIONS} 条条件')

    if not isinstance(logic, str) or logic.strip().lower() not in FILTER_LOGICS:
        raise FilterExpressionError('条件组合方式必须是 and 或 or')
    joiner = ' ' + logic.strip().lower() + ' '

    parts = []
    for index, condition in enumerate(conditions, 1):
        if not isinstance(condition, dict):
            raise FilterExpressionError(f'第 {index} 条条件格式不正确')
        operator = condition.get('operator')
        op_norm = operator.strip().lower() if isinstance(operator, str) else ''
        value_type = condition.get('value_type')
        if not value_type:
            value_type = 'string_list' if op_norm in FILTER_LIST_OPERATORS else 'string'
        try:
            parts.append(build_filter_condition(
                condition.get('field'),
                operator,
                condition.get('value'),
                value_type
            ))
        except FilterExpressionError as e:
            raise FilterExpressionError(f'第 {index} 条条件: {e}')

    if not parts:
        return ''
    if len(parts) == 1:
        return parts[0]

    expression = '(' + joiner.join(parts) + ')'
    if len(expression) > FILTER_MAX_EXPRESSION_LENGTH:
        raise FilterExpressionError('过滤表达式过长，请减少条件数量或缩短值')
    return expression


def validate_filter_expression(expression):
    """
    对最终过滤表达式做基础语法校验：长度、括号/引号配对、是否含比较运算符。
    不做完整语法解析，最终仍以 DashVector 服务端校验为准。
    空表达式表示不过滤，返回 None；否则返回错误提示。
    """
    if expression is None:
        return None
    if not isinstance(expression, str):
        return '过滤表达式必须是字符串'

    expr = expression.strip()
    if not expr:
        return None
    if len(expr) > FILTER_MAX_EXPRESSION_LENGTH:
        return '过滤表达式过长'

    depth = 0
    quote = None
    escaped = False
    for ch in expr:
        if quote:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
            if depth < 0:
                return '过滤表达式括号不匹配'
    if quote:
        return '过滤表达式引号未闭合'
    if depth:
        return '过滤表达式括号不匹配'

    if re.match(r'^\s*(?:and|or)\b', expr, re.IGNORECASE):
        return '过滤表达式不完整，缺少左侧条件'
    if re.search(
        r'(?:!=|>=|<=|=|>|<|\bin\b|\bnot\s+in\b|\blike\b|\band\b|\bor\b)\s*$',
        expr, re.IGNORECASE
    ):
        return '过滤表达式不完整，运算符缺少操作数'

    if not re.search(r'!=|>=|<=|=|>|<|\bin\b|\bnot\s+in\b|\blike\b', expr, re.IGNORECASE):
        return '过滤表达式缺少比较运算符'
    return None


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


# ============================================================
#  路由 — 过滤表达式构造
# ============================================================

@app.route('/api/filter/build', methods=['POST'])
def build_filter():
    """
    把前端「字段 / 操作符 / 值」结构化条件转换为 DashVector filter 表达式。
    纯计算、不依赖 DashVector 连接，便于前端实时预览。
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}
    try:
        expression = build_filter_expression(
            data.get('conditions') or [],
            data.get('logic') or 'and'
        )
    except FilterExpressionError as e:
        return jsonify({'valid': False, 'error': str(e)}), 400
    return jsonify({'valid': True, 'expression': expression})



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
    此处用随机向量 + topk 模拟分页浏览。

    注意：返回的是"随机中心点的 TopK 近邻"采样结果，
    既不是全量列表，也不可复现（每次随机中心不同）。
    响应中通过 sampled / sample_method / sample_note 明确标识，
    避免调用方（前端）把它当成全量数据。
    """
    client, err = require_client()
    if err:
        return err

    topk = request.args.get('topk', 100, type=int)
    filter_cond = (request.args.get('filter') or '').strip()
    if filter_cond:
        filter_err = validate_filter_expression(filter_cond)
        if filter_err:
            return jsonify({'error': filter_err}), 400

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
        query_kwargs = {'topk': topk, 'include_vector': True}
        if filter_cond:
            query_kwargs['filter'] = filter_cond
        resp = collection.query(vector=random_vector, **query_kwargs)
        ok, results = format_response(resp)

        if ok:
            docs = results if isinstance(results, list) else []
            return safe_jsonify({
                'docs': docs,
                'dimension': dimension,
                'count': len(docs),
                'topk': topk,
                'sampled': True,
                'sample_method': 'random_vector_topk',
                'sample_note': ('随机采样（以随机向量取 TopK 近邻）：仅覆盖集合中的部分文档，'
                                '每次刷新结果可能不同，不代表全量数据')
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
    if isinstance(filter_cond, str):
        filter_cond = filter_cond.strip()
    include_vector = data.get('include_vector', True)

    if not vector and not doc_id:
        return jsonify({'error': '请提供 vector 或 id 参数'}), 400

    if filter_cond:
        filter_err = validate_filter_expression(filter_cond)
        if filter_err:
            return jsonify({'error': filter_err}), 400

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

# 单次可视化最多拉取的向量数：同时约束查询开销与响应体大小
MAX_VISUALIZE_TOPK = 500


@app.route('/api/collections/<name>/visualize')
def visualize_vectors(name):
    """获取向量 2D PCA 投影用于可视化"""
    if not NUMPY_AVAILABLE:
        return jsonify({'error': 'numpy 未安装，无法进行 PCA 降维'}), 500

    client, err = require_client()
    if err:
        return err

    topk = request.args.get('topk', 200, type=int)
    topk = max(2, min(topk, MAX_VISUALIZE_TOPK))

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

        # PCA 降维至 2D：对 n×d 样本矩阵直接做 SVD，
        # 避免 d×d 协方差矩阵与 O(d^3) 特征分解（d 可达 1536/3072）
        arr = np.array(vectors, dtype=float)
        mean = np.mean(arr, axis=0)
        centered = arr - mean

        n_features = centered.shape[1]
        if n_features > 1:
            # centered = U · diag(S) · Vt，主成分得分 = U[:, :2] * S[:2]
            u, s, _ = np.linalg.svd(centered, full_matrices=False)
            projected = u[:, :2] * s[:2]

            # 方差贡献 = S²；比例与协方差特征值一致
            variances = s ** 2
            total_var = float(np.sum(variances))
            explained_var = [
                float(variances[0] / total_var * 100) if total_var > 0 else 0.0,
                float(variances[1] / total_var * 100) if total_var > 0 else 0.0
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
    """初始化配置存储后在后台线程启动 Flask 服务"""
    init_config_storage()
    # 打包/桌面模式下必须关闭 debug 与 reloader，
    # reloader 会拉起子进程导致 PyInstaller 打包后闪退
    app.run(host='127.0.0.1', port=8899, debug=False)


def init_config_storage():
    """启动时初始化配置目录：首次启动把旧位置（exe/项目目录）的配置迁移过来"""
    logging.basicConfig(
        level=logging.INFO,
        format='[%(asctime)s] %(levelname)s %(name)s: %(message)s',
    )
    os.makedirs(get_config_dir(), exist_ok=True)
    migrate_legacy_config()
    logger.info('配置文件目录：%s', get_config_dir())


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
