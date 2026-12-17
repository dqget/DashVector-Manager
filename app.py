#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
DashVector 可视化工具 — Flask 后端
提供阿里云 DashVector 向量数据库的可视化管理 API
"""

import csv
import functools
import hashlib
import html as html_lib
import io
import json
import logging
import math
import os
import platform
import random
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime
from flask import Flask, request, jsonify, render_template, send_file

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
    resp.headers['Access-Control-Allow-Headers'] = 'Content-Type, X-DVM-Client'
    resp.headers.add('Vary', 'Origin')
    return resp


# ============================================================
#  应用版本与更新检查
# ============================================================

# 当前版本号：CI 打包时由 git tag 生成 _version.py（见 build.yml）优先使用；
# 日常构建与源码运行回退到仓库内提交的 version.py（发版时同步更新）
try:
    from _version import APP_VERSION
except ImportError:
    from version import APP_VERSION


def _read_sdk_version(default='1.0.23'):
    """从 requirements.txt 读取固定的 DashVector SDK 版本，供代码片段展示。"""
    try:
        req_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'requirements.txt')
        with open(req_path, 'r', encoding='utf-8') as fh:
            for line in fh:
                match = re.match(r'\s*dashvector\s*==\s*([0-9A-Za-z._-]+)', line)
                if match:
                    return match.group(1)
    except OSError:
        pass
    return default


DASHVECTOR_SDK_VERSION = _read_sdk_version()

# 更新源仓库（GitHub Releases），可用环境变量 DVM_GITHUB_REPO 覆盖
GITHUB_REPO = os.environ.get('DVM_GITHUB_REPO', 'dqget/DashVector-Manager')

# 自动更新只处理 Windows 打包产物；资产名需与 build.yml 的 PyInstaller --name 一致
UPDATE_ASSET_NAME = 'DashVector-Manager.exe'
UPDATE_CHECKSUMS_NAME = 'SHA256SUMS'
UPDATE_MAX_BYTES = 200 * 1024 * 1024        # 安装包大小上限
UPDATE_CHECKSUMS_MAX_BYTES = 64 * 1024      # 校验清单大小上限
UPDATE_TAG_PATTERN = re.compile(r'^[A-Za-z0-9._-]+$')
UPDATE_CLIENT_HEADER = 'X-DVM-Client'       # 自定义头：触发预检，挡掉跨站提交

# 网络超时（秒）：连接超时与读取超时分开设置。
# 国内直连 GitHub 时建连与首包延迟波动很大，元数据请求需要明显宽于旧版单值超时；
# 安装包体积大、链路长，读取超时再放宽。集中在此便于按网络状况调整。
UPDATE_CONNECT_TIMEOUT = 10
UPDATE_METADATA_TIMEOUT = (UPDATE_CONNECT_TIMEOUT, 30)    # (连接, 读取)：版本检查 / SHA256SUMS
UPDATE_DOWNLOAD_TIMEOUT = (UPDATE_CONNECT_TIMEOUT, 180)   # (连接, 读取)：安装包下载

# 瞬时错误重试：仅超时 / 连接失败 / HTTP 5xx 重试；4xx 与校验失败一律不重试。
# 最多重试 3 次（首次请求之外），退避 1s/2s/4s，避免无休止重试放大限流。
UPDATE_RETRY_ATTEMPTS = 3
UPDATE_RETRY_BACKOFF = (1.0, 2.0, 4.0)

# 更新错误码（/api/check_update 与诊断信息共用）：前端优先按 error_code 分类，
# 不再从错误文案里用正则猜类型。
UPDATE_ERROR_RETRYABLE = {
    'network_error': True,
    'rate_limited': True,
    'not_found': False,
    'upstream_error': True,
    'invalid_response': True,
    'invalid_source': False,
    'readonly_dir': False,
    'checksum': False,
    'unknown': False,
}


def update_source_label():
    """诊断与检查结果里展示的更新源（不含协议与凭据）"""
    return f'github.com/{GITHUB_REPO}'


# 进程内最近一次检查结果，供 /api/diagnostics 读取；重启后为 None
_last_update_check = None

# 下载地址只允许 HTTPS + 固定主机；重定向逐跳复用同一校验
# release-assets.githubusercontent.com：GitHub 已把 Release 资产 302 到该主机
# （SHA256SUMS 与 exe 都先 302 到这里再返回内容），缺少它会让更新在取清单时即被拒绝
ALLOWED_UPDATE_HOSTS = {
    'github.com',
    'api.github.com',
    'objects.githubusercontent.com',        # 旧版资产重定向域名，保留兼容
    'release-assets.githubusercontent.com',  # 当前 Release 资产重定向域名
}

update_logger = logging.getLogger('dashvector.update')

_update_lock = threading.RLock()


class UpdateError(RuntimeError):
    """更新流程中的可预期错误（校验失败、来源不可信等）"""


class UpdateRequestError(UpdateError):
    """网络请求最终失败：保留地址与原始异常，供上层区分超时 / 限流等文案"""

    def __init__(self, url, cause):
        self.url = url
        self.cause = cause
        super().__init__(f'请求 {url} 失败：{cause}')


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


def _normalize_tag(tag):
    """校验 Release tag 只包含安全字符，避免拼出非法/越权 URL"""
    value = (tag or '').strip()
    if not value or not UPDATE_TAG_PATTERN.fullmatch(value):
        raise UpdateError(f'更新源版本号异常：{value!r}')
    return value


# ---- 自动更新（仅 Windows 打包模式：下载新 exe -> 校验 -> 替换 -> 重启）----

def _is_frozen_windows():
    """是否为 Windows 打包（exe）运行模式"""
    return sys.platform == 'win32' and getattr(sys, 'frozen', False)


def _current_exe_path():
    """当前运行的可执行文件绝对路径（测试中可替换）"""
    return os.path.abspath(sys.executable)


def auto_update_block_reason():
    """
    自动替换安装包不可用的原因；可用时返回 None。
    供前端区分"macOS 只能手动下载""源码运行""目录只读"等不同引导文案。
    """
    if sys.platform == 'darwin':
        return 'macos_manual'
    if sys.platform != 'win32':
        return 'unsupported_platform'
    if not getattr(sys, 'frozen', False):
        return 'source_run'
    try:
        # 用临时文件探测目录可写性，避免在安装目录留下探针文件
        fd, probe = tempfile.mkstemp(prefix='.dvm-write-', dir=get_base_dir())
        os.close(fd)
        os.remove(probe)
        return None
    except OSError:
        return 'readonly_dir'


def can_auto_update():
    """自动替换安装包需满足：Windows 打包模式 + exe 所在目录可写"""
    return auto_update_block_reason() is None


class UpdateState:
    """更新状态（后台线程写、接口读，读写都经 _update_lock）"""
    status = 'idle'        # idle / downloading / downloaded / applying / error
    progress = 0           # 百分比 0-100；-1 表示未知总大小
    downloaded_bytes = 0   # 已下载字节数（progress=-1 时前端仍可展示体积）
    total_bytes = 0        # 总字节数；0 表示服务端未给出 Content-Length
    error = None
    error_code = None       # 可选：network_error / rate_limited / checksum / readonly_dir ...
    retryable = None        # 可选：该错误是否建议重试
    version = None         # 已下载版本号
    sha256 = None          # 已下载安装包的 sha256
    size = 0               # 已下载安装包字节数


def _set_update_state(**fields):
    with _update_lock:
        for key, value in fields.items():
            setattr(UpdateState, key, value)


def _set_download_progress(done, total):
    """写入下载进度：总大小未知时 progress 为 -1，但字节数仍要给出"""
    _set_update_state(
        progress=round(done * 100 / total, 1) if total else -1,
        downloaded_bytes=done,
        total_bytes=total or 0,
    )


# 最新 Release 信息进程内缓存（避免检查+下载重复请求触发 GitHub 限流）
_release_cache = {'time': 0, 'data': None}


def _validate_update_url(url):
    """只放行 HTTPS + 白名单主机，防止明文降级与任意主机下载"""
    parsed = urllib.parse.urlsplit(url or '')
    host = (parsed.hostname or '').lower()
    if parsed.scheme != 'https':
        raise UpdateError(
            f'更新地址不是 HTTPS（实际 scheme={parsed.scheme or "空"}，要求 https）：{url}')
    if host not in ALLOWED_UPDATE_HOSTS:
        raise UpdateError(
            f'更新地址主机未列入白名单（实际 {host or "空"}，允许 '
            f'{"/".join(sorted(ALLOWED_UPDATE_HOSTS))}）：{url}')
    return url


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """GitHub 资产会 302 到对象存储：每一跳都重新校验 scheme 与主机"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        prev_host = urllib.parse.urlsplit(req.full_url).hostname or '空'
        next_host = urllib.parse.urlsplit(newurl).hostname or '空'
        try:
            _validate_update_url(newurl)
        except UpdateError as exc:
            update_logger.error('更新下载重定向被拒绝（HTTP %s：%s -> %s）：%s',
                                code, prev_host, next_host, exc)
            raise UpdateError(
                f'重定向被拒绝（HTTP {code}：{prev_host} -> {next_host}）：{exc}') from exc
        update_logger.info('更新下载重定向（HTTP %s：%s -> %s）', code, prev_host, next_host)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_UPDATE_OPENER = urllib.request.build_opener(_SafeRedirectHandler())


def _split_update_timeout(timeout):
    """
    把 (连接超时, 读取超时) 拆成两个数值。
    urllib.request 只接受单个数值超时；把元组直接传进去会被 socket 拒绝
    （TypeError: 'tuple' object cannot be interpreted as an integer）。
    """
    if isinstance(timeout, (tuple, list)):
        if not timeout:
            return None, None
        connect_timeout = timeout[0]
        read_timeout = timeout[1] if len(timeout) > 1 else None
        return connect_timeout, read_timeout
    return timeout, None


def _apply_response_read_timeout(response, read_timeout):
    """连接建立后把响应底层 socket 的读超时设为读取超时；结构不支持时忽略。"""
    if read_timeout is None:
        return
    try:
        response.fp.raw._sock.settimeout(read_timeout)
    except (AttributeError, OSError):
        # 测试替身或非 socket 响应没有底层 socket：连接超时仍然生效
        pass


def _open_update_url(url, timeout, headers=None):
    """带 URL 校验的下载请求入口（测试可 monkeypatch）。

    timeout 支持 ``(连接超时, 读取超时)`` 元组：连接阶段使用第一个数值传给
    urllib，连接建立后再把响应 socket 的读超时设为第二个数值。
    """
    _validate_update_url(url)
    req = urllib.request.Request(
        url, headers=headers or {'User-Agent': 'DashVector-Manager'})
    connect_timeout, read_timeout = _split_update_timeout(timeout)
    response = _UPDATE_OPENER.open(req, timeout=connect_timeout)
    _apply_response_read_timeout(response, read_timeout)
    return response


def _is_transient_update_error(exc):
    """仅把这些错误视为可重试的瞬时故障；4xx、校验失败等一律不重试。"""
    if isinstance(exc, urllib.error.HTTPError):
        return 500 <= exc.code < 600
    if isinstance(exc, (socket.timeout, TimeoutError, ConnectionError)):
        return True
    if isinstance(exc, urllib.error.URLError):
        return True
    return False


def _retry_delay(attempt):
    """第 attempt 次失败后的退避秒数（1s/2s/4s...，用尽后保持最后一档）"""
    backoff = UPDATE_RETRY_BACKOFF
    if not backoff:
        return 0
    return backoff[min(attempt - 1, len(backoff) - 1)]


def _call_with_retry(operation, description, on_retry=None):
    """
    执行一次网络操作，对瞬时错误按指数退避有限重试。
    operation 无参、返回结果或抛异常；on_retry 在每次重试前调用（如清理半截文件）。
    UpdateError（含 URL / 重定向被拒）与 4xx 不计入重试，直接上抛。
    """
    retries = max(0, int(UPDATE_RETRY_ATTEMPTS))
    total = retries + 1
    for attempt in range(1, total + 1):
        try:
            return operation()
        except UpdateError:
            raise
        except Exception as exc:
            if attempt >= total or not _is_transient_update_error(exc):
                raise
            delay = _retry_delay(attempt)
            update_logger.warning(
                '%s失败（第 %d/%d 次，%s），%.1f 秒后重试',
                description, attempt, total, exc, delay)
            if on_retry is not None:
                on_retry()
            time.sleep(delay)


def _update_manual_download_url(release=None):
    """手动下载入口：优先 Release 页面，取不到则退回仓库 Releases 列表"""
    if release:
        url = release.get('html_url')
        if url:
            return url
    return f'https://github.com/{GITHUB_REPO}/releases'


def _release_asset_size(release):
    """Release 中安装包的字节数（缺失 / atom 回退 / 非法值时返回 0）"""
    for asset in (release or {}).get('assets') or []:
        if asset.get('name') != UPDATE_ASSET_NAME:
            continue
        try:
            return int(asset.get('size') or 0)
        except (TypeError, ValueError):
            return 0
    return 0


def _describe_update_failure(step, exc, manual_url):
    """把异常翻译成用户可区分的文案；重试细节只写日志，不进入用户文案。"""
    cause = exc.cause if isinstance(exc, UpdateRequestError) else exc
    network_hint = f'请检查网络或代理后重试，也可手动下载：{manual_url}'
    if isinstance(cause, urllib.error.HTTPError):
        if cause.code == 403:
            return (f'{step}失败：GitHub 返回 403（请求过于频繁，已触发限流），'
                    f'请稍后重试；也可手动下载：{manual_url}')
        if cause.code == 404:
            return f'{step}失败：下载地址不存在（HTTP 404）：{cause.url}'
        if 500 <= cause.code < 600:
            return (f'{step}失败：GitHub 服务暂时不可用（HTTP {cause.code}），'
                    f'{network_hint}')
        return f'{step}失败：请求被拒绝（HTTP {cause.code}）：{cause.url}'
    if _is_transient_update_error(cause):
        return f'{step}失败：网络连接异常或超时（{cause}），{network_hint}'
    return f'{step}失败：{exc}'


def _classify_update_error(exc, step='检查更新'):
    """
    把更新异常收敛成稳定错误码，供前端/诊断使用。
    仅返回白名单中的 code，未知异常一律 unknown，避免把内部细节暴露成协议。
    """
    cause = exc.cause if isinstance(exc, UpdateRequestError) else exc
    if isinstance(cause, urllib.error.HTTPError):
        if cause.code == 403:
            return 'rate_limited'
        if cause.code == 404:
            return 'not_found'
        if 500 <= cause.code < 600:
            return 'upstream_error'
        return 'unknown'
    if isinstance(cause, (socket.timeout, TimeoutError, ConnectionError)):
        return 'network_error'
    if isinstance(cause, urllib.error.URLError):
        return 'network_error'
    if isinstance(cause, (json.JSONDecodeError, ET.ParseError)):
        return 'invalid_response'
    if isinstance(cause, UpdateError):
        text = str(cause)
        if any(token in text for token in ('白名单', '不是 HTTPS', '重定向被拒绝')):
            return 'invalid_source'
        if any(token in text for token in ('目录不可写', '磁盘已满', '无法写入')):
            return 'readonly_dir'
        if any(token in text for token in ('校验不通过', '校验清单', 'sha256', 'MZ')):
            return 'checksum'
        return 'invalid_response'
    if isinstance(cause, OSError):
        return 'readonly_dir'
    return 'unknown'


def _update_error_message(code, manual_url, exc=None):
    """错误码 -> 用户可见文案；所有网络类文案都保留手动下载入口"""
    suffix = f'手动下载地址：{manual_url}'
    if code == 'network_error':
        return f'检查更新失败：网络连接异常或超时。请检查网络或代理后重试，也可手动下载。{suffix}'
    if code == 'rate_limited':
        return f'检查更新失败：GitHub 请求过于频繁（403 限流）。请稍后重试，也可手动下载。{suffix}'
    if code == 'not_found':
        return f'检查更新失败：更新地址不存在（HTTP 404）。请手动下载最新版。{suffix}'
    if code == 'upstream_error':
        cause = exc.cause if isinstance(exc, UpdateRequestError) else exc
        status = getattr(cause, 'code', '5xx')
        return f'检查更新失败：GitHub 服务暂时不可用（HTTP {status}）。请稍后重试，也可手动下载。{suffix}'
    if code == 'invalid_source':
        return f'检查更新失败：更新源配置异常。请检查配置或手动下载。{suffix}'
    if code == 'invalid_response':
        return f'检查更新失败：更新源返回内容无法解析。请稍后重试，也可手动下载。{suffix}'
    detail = str(exc) if exc is not None else '未知错误'
    return f'检查更新失败：{detail}。请稍后重试，也可手动下载。{suffix}'


def _update_http_status(exc):
    """诊断信息里的 HTTP 状态：仅 HTTPError 有值"""
    cause = exc.cause if isinstance(exc, UpdateRequestError) else exc
    return getattr(cause, 'code', None) if isinstance(cause, urllib.error.HTTPError) else None


def _record_update_check(ok, error_code=None, message=None, http_status=None):
    """记录进程内最近一次检查结果（读写都经 _update_lock）"""
    global _last_update_check
    with _update_lock:
        _last_update_check = {
            'at': _now_iso(),
            'ok': bool(ok),
            'error_code': error_code,
            'message': message,
            'http_status': http_status,
        }


def get_last_update_check():
    with _update_lock:
        return dict(_last_update_check) if _last_update_check else None


def fetch_latest_release():
    """
    拉取最新 Release 信息（带 60 秒进程内缓存，检查与下载共用一份）。
    优先走 GitHub API；匿名限流（403）时回退到 releases.atom 订阅源。
    注意：atom 回退结果不含资产列表，下载时按固定命名规则拼地址。
    """
    now = time.time()
    if _release_cache['data'] is not None and now - _release_cache['time'] < 60:
        return _release_cache['data']

    headers = {
        'User-Agent': 'DashVector-Manager',
        'Accept': 'application/vnd.github+json',
    }

    def _fetch_from_api():
        with _open_update_url(
                f'https://api.github.com/repos/{GITHUB_REPO}/releases/latest',
                timeout=UPDATE_METADATA_TIMEOUT, headers=headers) as resp:
            return json.loads(resp.read().decode('utf-8'))

    try:
        data = _call_with_retry(_fetch_from_api, '获取最新版本信息')
    except urllib.error.HTTPError as e:
        if e.code != 403:
            raise
        data = _fetch_latest_release_from_atom()

    _release_cache['time'] = now
    _release_cache['data'] = data
    return data


def _fetch_latest_release_from_atom():
    """解析 releases.atom 订阅源，返回与 API 结构兼容的最小 Release 字典"""

    def _fetch_atom():
        with _open_update_url(
                f'https://github.com/{GITHUB_REPO}/releases.atom',
                timeout=UPDATE_METADATA_TIMEOUT) as resp:
            return ET.fromstring(resp.read().decode('utf-8'))

    root = _call_with_retry(_fetch_atom, '获取版本订阅源')
    ns = {'a': 'http://www.w3.org/2005/Atom'}
    entry = root.find('a:entry', ns)
    if entry is None:
        raise UpdateError('更新源信息异常（atom 无条目）')

    # 注意：atom 的 <title> 是 Release 标题（可能被自定义为 "Release v1.1.1"），
    # 必须从 tag 链接或 entry id 取 tag，不能用 title 当版本号。
    link = entry.find('a:link', ns)
    href = link.get('href') if link is not None else ''
    tag = ''
    match = re.search(r'/releases/tag/([^/?#]+)', href or '')
    if match:
        tag = urllib.parse.unquote(match.group(1))
    else:
        entry_id = entry.findtext('a:id', '', ns) or ''
        tag = urllib.parse.unquote(entry_id.rsplit('/', 1)[-1])
    tag = _normalize_tag(tag)

    # atom 的发布说明是 HTML，去标签转纯文本
    notes_html = entry.findtext('a:content', '', ns) or ''
    notes = html_lib.unescape(re.sub(r'<[^>]+>', '', notes_html)).strip()
    return {
        'tag_name': tag,
        'html_url': href or f'https://github.com/{GITHUB_REPO}/releases',
        'body': notes,
        'assets': [],     # atom 不提供资产列表
    }


def _parse_sha256sums(text):
    """解析 `sha256sum` 格式清单，返回 {文件名: sha256}"""
    sums = {}
    for line in (text or '').splitlines():
        parts = line.strip().split()
        if len(parts) < 2:
            continue
        digest = parts[0].lower()
        name = os.path.basename(parts[-1].lstrip('*'))
        if re.fullmatch(r'[0-9a-f]{64}', digest):
            sums[name] = digest
    return sums


def _read_checksums(release, tag):
    """下载并解析 Release 附带的 SHA256SUMS（API 与 atom 路径共用）"""
    assets = release.get('assets') or []
    asset = next((a for a in assets if a.get('name') == UPDATE_CHECKSUMS_NAME), None)
    if asset is not None:
        url = asset.get('browser_download_url') or ''
    elif assets:
        # 资产列表存在却没有精确同名的清单：直接报出实际资产名，避免退化成 404 的模糊报错
        names = ', '.join(sorted(str(a.get('name')) for a in assets))
        raise UpdateError(
            f'Release {tag} 中没有名为 {UPDATE_CHECKSUMS_NAME} 的资产（实际资产：{names}）')
    else:
        # atom 回退不含资产信息：按固定命名规则拼地址，哈希仍从 SHA256SUMS 取
        url = f'https://github.com/{GITHUB_REPO}/releases/download/{tag}/{UPDATE_CHECKSUMS_NAME}'
    def _fetch_checksums():
        with _open_update_url(url, timeout=UPDATE_METADATA_TIMEOUT) as resp:
            raw = resp.read(UPDATE_CHECKSUMS_MAX_BYTES + 1)
        if len(raw) > UPDATE_CHECKSUMS_MAX_BYTES:
            raise UpdateError('校验清单异常（超出大小上限）')
        return raw

    try:
        raw = _call_with_retry(_fetch_checksums, f'获取 {UPDATE_CHECKSUMS_NAME} 校验清单')
    except UpdateError:
        raise           # URL / 重定向被拒 / 清单异常：原始报文已带主机与白名单信息
    except Exception as exc:
        raise UpdateRequestError(url, exc) from exc
    return _parse_sha256sums(raw.decode('utf-8', 'replace'))


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _remove_file(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _download_update_worker():
    """后台下载最新版 Windows 安装包到 exe 同目录（.new 结尾），校验通过才落盘"""
    dest = os.path.join(get_base_dir(), UPDATE_ASSET_NAME + '.new')
    part = dest + '.part'
    step = '获取最新 Release 信息'
    download_url = ''
    release = None
    try:
        release = fetch_latest_release()
        tag = _normalize_tag(release.get('tag_name') or '')
        version = tag.lstrip('vV')

        asset = next((a for a in release.get('assets', [])
                      if a.get('name') == UPDATE_ASSET_NAME), None)
        if asset is not None:
            download_url = asset.get('browser_download_url') or ''
            asset_size = int(asset.get('size') or 0)
            digest = (asset.get('digest') or '').lower()
            asset_digest = digest[len('sha256:'):] if digest.startswith('sha256:') else None
        else:
            # atom 回退不含资产信息：按固定命名规则拼地址，哈希仍从 SHA256SUMS 取
            download_url = (f'https://github.com/{GITHUB_REPO}/releases/download/'
                            f'{tag}/{UPDATE_ASSET_NAME}')
            asset_size = 0
            asset_digest = None

        if asset_size > UPDATE_MAX_BYTES:
            raise UpdateError(f'安装包 {asset_size} 字节，超出上限 {UPDATE_MAX_BYTES} 字节')

        step = '获取 SHA256SUMS 校验清单'
        update_logger.info('开始更新 v%s -> v%s，安装包 %s', APP_VERSION, version, download_url)
        expect_sha256 = _read_checksums(release, tag).get(UPDATE_ASSET_NAME)
        if not expect_sha256:
            # 没有校验清单就不自动安装，避免运行未经完整性校验的二进制
            raise UpdateError(f'校验清单中没有 {UPDATE_ASSET_NAME} 的哈希记录')
        if asset_digest and asset_digest != expect_sha256:
            raise UpdateError(
                f'安装包 digest 与校验清单不一致（API digest={asset_digest}，'
                f'SHA256SUMS={expect_sha256}）')

        # 清理上一轮可能残留的包，避免把旧文件当成新下载
        _remove_file(part)
        _remove_file(dest)

        step = '下载安装包'

        def _download_once():
            # 每次尝试（含首次）前都清掉半截文件，避免重试时把残留字节拼成坏包
            _remove_file(part)
            sha = hashlib.sha256()
            done = 0
            with _open_update_url(download_url, timeout=UPDATE_DOWNLOAD_TIMEOUT) as resp:
                raw_length = resp.headers.get('Content-Length')
                total = int(raw_length) if str(raw_length or '').isdigit() else 0
                if total > UPDATE_MAX_BYTES:
                    raise UpdateError(
                        f'安装包 Content-Length={total} 字节，超出上限 {UPDATE_MAX_BYTES} 字节')
                try:
                    out_file = open(part, 'wb')
                except OSError as exc:
                    raise UpdateError(
                        f'无法写入 {part}（目录不可写或磁盘已满）：{exc}') from exc
                with out_file as f:
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        done += len(chunk)
                        if done > UPDATE_MAX_BYTES:
                            raise UpdateError(
                                f'已下载 {done} 字节，超出上限 {UPDATE_MAX_BYTES} 字节')
                        f.write(chunk)
                        sha.update(chunk)
                        _set_download_progress(done, total)
            if not total:
                # 服务端未给 Content-Length：收尾时补 100%，让前端能进入"校验中"
                _set_download_progress(done, done)
            return sha.hexdigest(), done

        actual_sha256, done = _call_with_retry(
            _download_once, '下载安装包',
            on_retry=lambda: _set_update_state(
                progress=0, downloaded_bytes=0, total_bytes=0))

        step = '校验安装包'
        if asset_size and done != asset_size:
            raise UpdateError(
                f'文件校验不通过：大小不符（期望 {asset_size} 字节，实际 {done} 字节）')
        if actual_sha256 != expect_sha256:
            raise UpdateError(
                f'文件校验不通过：sha256 不符（期望 {expect_sha256}，实际 {actual_sha256}）')
        with open(part, 'rb') as f:
            if f.read(2) != b'MZ':
                raise UpdateError(
                    '文件校验不通过：文件不以 PE 头 MZ 开头，不是有效的 Windows 可执行文件')

        os.replace(part, dest)
        update_logger.info('更新包已就绪：v%s sha256=%s size=%s', version, expect_sha256, done)
        _set_update_state(
            status='downloaded', progress=100, error=None,
            downloaded_bytes=done, total_bytes=done,
            version=version, sha256=expect_sha256, size=done)
    except Exception as exc:
        _remove_file(part)
        _remove_file(dest)
        message = _describe_update_failure(
            step, exc, _update_manual_download_url(release))
        code = _classify_update_error(exc, step)
        update_logger.error('自动更新中止 - %s（安装包地址：%s）', message, download_url or '无')
        _set_update_state(
            status='error', error=message,
            error_code=code,
            retryable=UPDATE_ERROR_RETRYABLE.get(code),
        )


def _verify_update_file(path, expect_sha256, expect_size):
    """apply 前复验：大小、sha256、PE 头（防止下载后文件被替换）"""
    if not os.path.isfile(path):
        raise UpdateError('新版本安装包不存在，请重新下载')
    if not expect_sha256:
        raise UpdateError('缺少更新包校验信息，请重新下载')
    if expect_size:
        actual_size = os.path.getsize(path)
        if actual_size != expect_size:
            raise UpdateError(f'文件校验不通过：安装包大小不符（期望 {expect_size} 字节，实际 {actual_size} 字节），请重新下载')
    actual_sha256 = _sha256_file(path)
    if actual_sha256 != expect_sha256:
        raise UpdateError(
            f'文件校验不通过：安装包 sha256 不符（期望 {expect_sha256}，实际 {actual_sha256}），请重新下载')
    with open(path, 'rb') as f:
        if f.read(2) != b'MZ':
            raise UpdateError('文件校验不通过：安装包格式异常（首字节不是 PE 头 MZ，不是有效的 Windows 可执行文件），请重新下载')


def _schedule_restart(exe):
    """拉起新进程后退出当前进程（延迟 1 秒让接口响应先送达前端）"""
    def _restart():
        time.sleep(1.0)
        try:
            subprocess.Popen([exe, '--update-restart'])
        except OSError as exc:
            # 启动失败时保留旧进程，避免用户既没有窗口也没有进程
            _set_update_state(status='error', error=f'启动新版本失败：{exc}')
            return
        os._exit(0)                  # 立即退出旧进程（释放 8899 端口）

    threading.Thread(target=_restart, daemon=True).start()


def cleanup_update_files(final=False):
    """
    清理自动更新残留。
      - 启动阶段（final=False）：只删未完成的 .part 与未校验的 .new，
        保留 .old 备份，供新版本启动失败时人工回退。
      - 健康启动后（final=True）：确认当前 exe 存在且非空，才删除 .old。
    """
    if not _is_frozen_windows():
        return
    base = get_base_dir()
    stale = [UPDATE_ASSET_NAME + '.new.part']
    if not final:
        stale.append(UPDATE_ASSET_NAME + '.new')
    for name in stale:
        _remove_file(os.path.join(base, name))

    if not final:
        return
    exe = _current_exe_path()
    if os.path.isfile(exe) and os.path.getsize(exe) > 0:
        _remove_file(exe + '.old')


# ============================================================
#  本地请求校验（挡掉跨站触发更新/打开链接）
# ============================================================

def is_local_request():
    """
    状态变更接口的来源校验：
      - 带 Origin / Referer 时，必须是本机回环地址；
      - 必须带自定义头 X-DVM-Client（浏览器跨站请求需要预检，CORS 只放行本地来源）。
    """
    origin = request.headers.get('Origin')
    if origin and not is_local_origin(origin):
        return False
    referer = request.headers.get('Referer')
    if referer and not is_local_origin(referer):
        return False
    return request.headers.get(UPDATE_CLIENT_HEADER) == '1'


def require_local_request(view):
    """装饰器：非本地来源直接 403"""
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        if not is_local_request():
            return jsonify({'error': '拒绝非本地来源的请求'}), 403
        return view(*args, **kwargs)
    return wrapper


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


CONFIG_SOURCE_LABELS = {
    'override': '显式指定（嵌入/测试）',
    'env': '环境变量 DVM_CONFIG_DIR',
    'portable': '便携模式（应用目录）',
    'platform': '系统默认目录',
}


def describe_config_dir(root=None):
    """
    解析配置目录并同时给出来源，优先级与 get_config_dir() 完全一致：
      1. 显式注入的 root（测试 / 调用方指定）→ override
      2. 环境变量 DVM_CONFIG_DIR              → env
      3. 应用根目录存在 portable.flag         → portable
      4. 系统标准配置目录                      → platform

    返回 (directory, source)。所有路径与来源判断只在这里做一次，
    get_config_dir() 直接复用，避免两处逻辑漂移。
    """
    if root is None:
        root = CONFIG_DIR_OVERRIDE
    if root:
        return os.path.abspath(os.path.expanduser(str(root))), 'override'

    env_dir = (os.environ.get(CONFIG_DIR_ENV) or '').strip()
    if env_dir:
        directory = os.path.abspath(os.path.expanduser(os.path.expandvars(env_dir)))
        return directory, 'env'

    if is_portable_mode():
        return get_base_dir(), 'portable'

    return os.path.abspath(get_platform_config_dir()), 'platform'


def get_config_dir(root=None):
    """配置文件所在目录（路径与优先级见 describe_config_dir）"""
    return describe_config_dir(root)[0]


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


# 本次进程的迁移检查结果：只在 init_config_storage() 里采集一次。
# checked=False 表示进程不是经 app.py 启动流程初始化（如嵌入/测试），
# 此时设置页必须显示"未执行迁移检查"，不能伪造成"没有迁移"。
MIGRATION_STATE = {
    'checked': False,
    'at': None,
    'legacy_dir': None,
    'target_dir': None,
    'portable_skipped': False,
    'items': [],
    'error': None,
}


def record_migration_state(target_dir=None, legacy_dir=None):
    """
    执行一次迁移检查并把结果写入进程级 MIGRATION_STATE。
    返回 migrate_legacy_config() 的原始结果（中文处理方式不变）。
    """
    target = get_config_dir(target_dir)
    legacy = os.path.abspath(get_base_dir() if legacy_dir is None else legacy_dir)
    portable_skipped = os.path.normcase(target) == os.path.normcase(legacy)
    MIGRATION_STATE.update({
        'checked': True,
        'at': _now_iso(),
        'legacy_dir': legacy,
        'target_dir': target,
        'portable_skipped': portable_skipped,
        'items': [],
        'error': None,
    })
    try:
        migrated = migrate_legacy_config(target, legacy)
    except Exception as exc:  # noqa: BLE001 - 迁移失败必须如实展示给用户
        MIGRATION_STATE['error'] = str(exc)
        return []
    MIGRATION_STATE['items'] = [
        {
            'file': name,
            'action': 'copied' if action == '已复制' else 'kept_new',
        }
        for name, action in migrated
    ]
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
            # （NaN/±Inf 不在这里处理：画像等逻辑需要原始非有限值做统计，
            #   统一在响应出口 safe_jsonify 净化）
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
    通用可序列化转换（递归）：
    - None/bool/int/str 原样返回
    - float（含 numpy 浮点标量）-> 有限值原样，NaN/±Inf 转 None（JSON null）
    - dict/list/tuple/set -> 递归净化每一项
    - protobuf Message -> dict（json_format.MessageToDict）
    - DashVector 包装对象（CollectionMeta/CollectionStats）-> dict（其 __dict__() 返回可序列化 dict）
    - numpy 数组/标量 -> list/float
    - 其他 -> str

    非有限浮点必须在进入 JSON 编码器前转成 null：json.dumps 默认会输出裸
    NaN/Infinity 字面量，浏览器 JSON.parse 会直接报错。
    """
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    # 覆盖 Python float 与 numpy 浮点标量（np.float64 是 float 子类）
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {key: to_jsonable(value) for key, value in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [to_jsonable(item) for item in obj]
    # protobuf 消息对象
    if hasattr(obj, 'DESCRIPTOR'):
        try:
            from google.protobuf.json_format import MessageToDict
            return to_jsonable(MessageToDict(obj, preserving_proto_field_name=True))
        except Exception:
            return str(obj)
    # DashVector 包装对象：describe/stats 返回的 CollectionMeta/CollectionStats
    # 定义了 __dict__() 方法返回可序列化 dict（普通对象的 __dict__ 是 dict 属性，不可调用）
    dict_method = getattr(obj, '__dict__', None)
    if callable(dict_method):
        try:
            return to_jsonable(dict_method())
        except Exception:
            pass
    # 兜底：__str__ 输出 JSON 字符串的包装对象（如 Group/Doc 等）
    try:
        parsed = json.loads(str(obj))
        if isinstance(parsed, (dict, list)):
            return to_jsonable(parsed)
    except (TypeError, ValueError):
        pass
    # numpy 数组和标量
    if NUMPY_AVAILABLE:
        if isinstance(obj, np.ndarray):
            return to_jsonable(obj.tolist())
        if isinstance(obj, (np.integer,)):
            return int(obj)
        if isinstance(obj, (np.floating,)):
            return to_jsonable(float(obj))
    return str(obj)


def safe_jsonify(data):
    """
    安全序列化 JSON 响应：
    - 处理 protobuf/numpy/Doc 等不可序列化对象；
    - 递归把 NaN/±Inf 转成 null，保证所有返回文档/统计的接口输出的都是合法 JSON。
    """
    return jsonify(to_jsonable(data))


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


def extract_collection_metric(info):
    """
    从集合详情（dict 或 protobuf CollectionInfo）提取距离度量。
    缺失或无法识别时返回 None，由 describe_metric_semantics 给出兜底文案。
    """
    if info is None:
        return None
    raw = getattr(info, 'metric', None)
    if raw is None and isinstance(info, dict):
        raw = info.get('metric')
        if raw is None:
            raw = info.get('distance_metric')
    if raw is None:
        return None
    if isinstance(raw, str):
        text = raw.strip().lower()
        return text or None
    name = getattr(raw, 'name', None)
    if isinstance(name, str) and name.strip():
        return name.strip().lower()
    text = str(raw).strip().lower()
    return text or None


# 距离度量 → 前端展示契约：标签、优劣方向、分数是否天然落在 0~1。
# 只在这里定义一次，前端不再按 metric 猜语义。
METRIC_SEMANTICS = {
    'cosine': {
        'label': '相似度',
        'higher_is_better': True,
        'percent_0_1': True,
    },
    'euclidean': {
        'label': '欧氏距离',
        'higher_is_better': False,
        'percent_0_1': False,
    },
    'dotproduct': {
        'label': '内积得分',
        'higher_is_better': True,
        'percent_0_1': False,
    },
}
METRIC_ALIASES = {
    'dot_product': 'dotproduct',
    'dot-product': 'dotproduct',
    'l2': 'euclidean',
}


def describe_metric_semantics(metric):
    """
    返回某个 metric 下分数的展示语义。

    percent_0_1 为 False 时，分数必须按原值展示：
    不能乘 100、不能假设 0~1 上限，也不能反向换算成"相似度"。
    """
    key = metric.strip().lower() if isinstance(metric, str) else ''
    key = METRIC_ALIASES.get(key, key)
    semantics = METRIC_SEMANTICS.get(key)
    if semantics:
        return dict(semantics)
    return {
        'label': key or '未知度量',
        'higher_is_better': None,
        'percent_0_1': False,
    }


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
@require_local_request
def add_saved_connection():
    """添加/编辑连接配置（编辑时携带 original_name）。

    新增时若同名连接已存在，返回 409 + existing:true，调用方确认覆盖后
    需带 allow_overwrite:true 重试；不再静默覆盖。
    """
    data = request.get_json(force=True)
    name = (data.get('name') or '').strip()
    api_key = (data.get('api_key') or '').strip()
    endpoint = (data.get('endpoint') or '').strip()
    original_name = (data.get('original_name') or '').strip()
    allow_overwrite = data.get('allow_overwrite') is True

    if not name or not endpoint:
        return jsonify({'error': '连接名称和 Endpoint 不能为空'}), 400

    # 重名：新增同名、或编辑时改名撞上别的连接，都需要显式确认覆盖
    if (ConnectionStore.get(name) is not None and name != original_name
            and not allow_overwrite):
        return jsonify({
            'error': f'连接 {name} 已存在，确认后可覆盖',
            'existing': True,
            'name': name,
        }), 409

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
@require_local_request
def delete_saved_connection(name):
    """删除已保存的连接；若为当前活跃连接则同时断开"""
    if ConnectionStore.get(name) is None:
        return jsonify({'error': f'连接 {name} 不存在'}), 404

    ConnectionStore.delete(name)
    if ConnectionState.connection_name == name and ConnectionState.client is not None:
        reset_connection()
    return jsonify({'message': f'连接 {name} 已删除'})


@app.route('/api/connections/test', methods=['POST'])
@require_local_request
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
@require_local_request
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
@require_local_request
def delete_saved_embedding(name):
    """删除已保存的 Embedding 模型"""
    if EmbeddingStore.get(name) is None:
        return jsonify({'error': f'Embedding 模型 {name} 不存在'}), 404

    EmbeddingStore.delete(name)
    return jsonify({'message': f'Embedding 模型 {name} 已删除'})


@app.route('/api/embeddings/test', methods=['POST'])
@require_local_request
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
@require_local_request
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
@require_local_request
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
@require_local_request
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
@require_local_request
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


# 创建集合时允许的 dtype：前端选项与这里的键保持一致，
# 键之外的值一律 400，不再静默降级成 float。
COLLECTION_DTYPE_MAP = {'Float': float, 'Integer': int, 'Float32': float}


@app.route('/api/collections', methods=['POST'])
@require_local_request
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

    # dtype 只接受明确支持的值：未知值返回 400，不再静默回落到 float，
    # 避免用户以为建了某种类型、实际却是另一种。
    raw_dtype = data.get('dtype')
    kwargs = {
        'name': name,
        'dimension': int(dimension),
        'metric': metric
    }
    if raw_dtype is not None and raw_dtype != '':
        if not isinstance(raw_dtype, str) or raw_dtype not in COLLECTION_DTYPE_MAP:
            supported = ', '.join(COLLECTION_DTYPE_MAP)
            return jsonify({
                'error': f'不支持的 dtype: {raw_dtype}；支持的值：{supported}'
            }), 400
        kwargs['dtype'] = COLLECTION_DTYPE_MAP[raw_dtype]

    try:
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
@require_local_request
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

# 单次随机采样的 TopK 上限：文档列表与可视化共用同一规则，
# 避免前端可选值超过服务端实际能力。
SAMPLE_TOPK_LIMIT = 500
# 兼容既有命名（可视化历史上使用该常量）
MAX_VISUALIZE_TOPK = SAMPLE_TOPK_LIMIT


def clamp_sample_topk(raw_topk, default=100, minimum=1):
    """把请求的 TopK 收敛到服务端允许范围，非法值回落默认值。"""
    try:
        value = int(raw_topk)
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(value, SAMPLE_TOPK_LIMIT))


# numpy.random.RandomState 接受的 seed 范围（uint32）
SEED_MIN = 0
SEED_MAX = 2 ** 32 - 1
# 导出包单次最多容纳的文档数，避免把超大视图打进内存
EXPORT_MAX_DOCS = 10000


def generate_sample_seed():
    """服务端补一个 seed，保证任何采样响应都带可重放的值。"""
    return random.SystemRandom().randint(SEED_MIN, SEED_MAX)


def parse_sample_seed(raw):
    """
    解析请求里的 seed。

    缺省（None / 空字符串）时生成新 seed；
    非整数、布尔值或超出 [0, 2^32-1] 的取值一律返回错误，由路由转成 400，
    不做静默收敛 —— 调用方显式传错值时，悄悄换一个 seed 会破坏"可复现"的预期。
    返回 (seed, error_message)，两者必有其一为 None。
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return generate_sample_seed(), None

    message = f'seed 必须是 {SEED_MIN} 到 {SEED_MAX} 之间的整数'
    if isinstance(raw, bool):
        return None, message
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float):
        if not raw.is_integer():
            return None, message
        value = int(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not re.fullmatch(r'[+-]?\d+', text):
            return None, message
        value = int(text)
    else:
        return None, message

    if value < SEED_MIN or value > SEED_MAX:
        return None, message
    return value, None


def build_sample_vector(dimension, seed):
    """
    按 (dimension, seed) 生成确定的随机中心向量。

    优先用 numpy.random.RandomState(seed)，同一 seed/维度逐位一致；
    numpy 不可用时退回 stdlib random.Random(seed)（同进程内同样确定）。
    """
    if NUMPY_AVAILABLE:
        rng = np.random.RandomState(int(seed))
        return [float(v) for v in rng.random_sample(dimension)]
    rng = random.Random(int(seed))
    return [rng.random() for _ in range(dimension)]


def normalize_doc_ids(raw_ids, limit=200, action='取回'):
    """
    校验按 ID 取回的入参：允许单个字符串或字符串/整数列表，
    去重并保持请求顺序。返回 (ids, error_message)。
    """
    if isinstance(raw_ids, (str, int)) and not isinstance(raw_ids, bool):
        raw_ids = [raw_ids]
    if not isinstance(raw_ids, list) or not raw_ids:
        return None, 'ids 不能为空'

    ids, seen = [], set()
    for raw in raw_ids:
        if isinstance(raw, bool) or not isinstance(raw, (str, int)):
            return None, 'ids 只能是字符串'
        doc_id = str(raw).strip()
        if not doc_id:
            return None, 'ids 不能包含空 ID'
        if len(doc_id) > 512:
            return None, '单个 ID 长度不能超过 512'
        if doc_id in seen:
            continue
        seen.add(doc_id)
        ids.append(doc_id)

    if len(ids) > limit:
        return None, f'单次最多{action} {limit} 条文档'
    return ids, None


def fetch_docs_by_ids(collection, ids, include_vector=True):
    """
    按 ID 精确取回文档。

    SDK 1.0.21/1.0.23 的 Collection 提供批量 fetch(ids)，直接使用；
    若运行环境没有 fetch，则退回 query(id, topk=1)，并校验返回 id 是否
    等于请求 id（query 返回的是近邻，不能默认首条就是目标文档）。

    返回 (found, not_found)：found 按请求顺序排列；未命中的 ID 单独列出，
    由路由透传为 not_found 列表，避免与"命中但 fields 为空"混淆。
    """
    docs_by_id = {}
    fetch = getattr(collection, 'fetch', None)
    if callable(fetch):
        ok, output = format_response(fetch(ids))
        if not ok:
            raise RuntimeError(str(output))
        items = output if isinstance(output, list) else ([output] if output else [])
        for item in items:
            item = doc_to_dict(item)
            if isinstance(item, dict) and item.get('id') is not None:
                docs_by_id[str(item['id'])] = item
    else:
        for doc_id in ids:
            ok, output = format_response(
                collection.query(id=doc_id, topk=1, include_vector=include_vector)
            )
            if not ok or not isinstance(output, list) or not output:
                continue
            item = doc_to_dict(output[0])
            if isinstance(item, dict) and str(item.get('id')) == doc_id:
                docs_by_id[doc_id] = item

    found, not_found = [], []
    for doc_id in ids:
        item = docs_by_id.get(doc_id)
        if item is None:
            not_found.append(doc_id)
            continue
        if not include_vector:
            item.pop('vector', None)
        found.append(item)
    return found, not_found


def normalize_export_doc(doc, include_vector=False):
    """把一条视图数据收敛成导出用的最小结构，向量按开关决定是否保留。"""
    if not isinstance(doc, dict):
        return None
    row = {
        'id': doc.get('id'),
        'fields': doc.get('fields') if isinstance(doc.get('fields'), dict) else {},
    }
    if doc.get('score') is not None:
        row['score'] = doc.get('score')
    if include_vector:
        row['vector'] = doc.get('vector')
    return row


EXPORT_QUERY_REPORT_VERSION = 1
EXPORT_SNIPPET_MAX_BYTES = 32 * 1024
EXPORT_QUERY_FILTER_MAX = 4096
EXPORT_QUERY_CONDITIONS_MAX = 20
EXPORT_QUERY_VECTOR_MAX = 4096


def _normalize_export_query(query):
    """
    校验并收敛导出请求里的 query 上下文。
    失败抛 ValueError（带字段名），由路由转成 400；成功返回可直接写入 query.json 的字典。
    """
    if not isinstance(query, dict):
        raise ValueError('query 必须是对象')
    mode = query.get('mode')
    if mode not in ('vector', 'id', 'text'):
        raise ValueError('query.mode 必须是 vector / id / text')
    raw_input = query.get('input')
    if not isinstance(raw_input, dict):
        raise ValueError('query.input 必须是对象')

    vector = raw_input.get('vector')
    doc_id = raw_input.get('doc_id')
    text = raw_input.get('text')
    present = []
    if vector not in (None, '') and not (isinstance(vector, list) and not vector):
        present.append('vector')
    if doc_id not in (None, ''):
        present.append('doc_id')
    if text not in (None, ''):
        present.append('text')
    if len(present) != 1:
        raise ValueError('query.input 必须且只能包含 vector / doc_id / text 之一')
    expected = {'vector': 'vector', 'id': 'doc_id', 'text': 'text'}[mode]
    if present[0] != expected:
        raise ValueError(f'query.input 与 mode={mode} 不匹配，期望 {expected}')

    normalized_vector = None
    if present[0] == 'vector':
        if not isinstance(vector, list) or not vector:
            raise ValueError('query.input.vector 必须是非空数组')
        if len(vector) > EXPORT_QUERY_VECTOR_MAX:
            raise ValueError(f'query.input.vector 超过 {EXPORT_QUERY_VECTOR_MAX} 维')
        normalized_vector = []
        for index, value in enumerate(vector):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f'query.input.vector[{index}] 必须是数字')
            if not math.isfinite(float(value)):
                raise ValueError(f'query.input.vector[{index}] 必须是有限数值')
            normalized_vector.append(value)

    topk = query.get('topk')
    try:
        topk = int(topk)
    except (TypeError, ValueError):
        raise ValueError('query.topk 必须是 1–1000 的整数')
    if topk < 1 or topk > 1000:
        raise ValueError('query.topk 必须是 1–1000 的整数')

    filter_value = query.get('filter')
    if filter_value is not None and not isinstance(filter_value, str):
        raise ValueError('query.filter 必须是字符串')
    if isinstance(filter_value, str) and len(filter_value) > EXPORT_QUERY_FILTER_MAX:
        raise ValueError(f'query.filter 超过 {EXPORT_QUERY_FILTER_MAX} 字符')

    conditions = query.get('filter_conditions')
    if conditions is None:
        conditions = []
    if not isinstance(conditions, list):
        raise ValueError('query.filter_conditions 必须是数组')
    if len(conditions) > EXPORT_QUERY_CONDITIONS_MAX:
        raise ValueError(f'query.filter_conditions 最多 {EXPORT_QUERY_CONDITIONS_MAX} 条')
    normalized_conditions = []
    for index, condition in enumerate(conditions):
        if not isinstance(condition, dict):
            raise ValueError(f'query.filter_conditions[{index}] 必须是对象')
        normalized_conditions.append(condition)

    embedding = query.get('embedding')
    if embedding is None:
        embedding = {}
    if not isinstance(embedding, dict):
        raise ValueError('query.embedding 必须是对象')

    metric = query.get('metric')
    if metric is not None and not isinstance(metric, str):
        raise ValueError('query.metric 必须是字符串')
    metric = (metric or 'unknown').strip() or 'unknown'
    semantics = query.get('score_semantics')
    if not isinstance(semantics, dict):
        semantics = describe_metric_semantics(metric)

    dimension = raw_input.get('vector_dimension')
    try:
        dimension = int(dimension) if dimension is not None else None
    except (TypeError, ValueError):
        dimension = None
    if dimension is None and normalized_vector is not None:
        dimension = len(normalized_vector)
    if dimension is None:
        dimension = embedding.get('dimension')
        try:
            dimension = int(dimension) if dimension is not None else None
        except (TypeError, ValueError):
            dimension = None

    include_vector = bool(query.get('include_vector', False))
    normalized = {
        'mode': mode,
        'input': {
            'text': text if present[0] == 'text' else None,
            'doc_id': doc_id if present[0] == 'doc_id' else None,
            'vector': normalized_vector,
            'vector_dimension': dimension,
        },
        'filter': filter_value or None,
        'filter_conditions': normalized_conditions,
        'filter_logic': (query.get('filter_logic') or 'and'),
        'topk': topk,
        'include_vector': include_vector,
        'embedding': {
            'name': embedding.get('name'),
            'provider': embedding.get('provider'),
            'model': embedding.get('model'),
            'dimension': dimension,
        },
        'metric': metric,
        'score_semantics': semantics,
        'method': 'exact_query',
        'sampled': False,
        'seed': None,
    }
    return normalized


def _validate_export_snippet(snippet):
    """片段只校验类型与大小：超限丢弃并记录 warning，不影响报告生成"""
    warnings = []
    clean = {}
    if snippet is None:
        return clean, warnings
    if not isinstance(snippet, dict):
        return clean, ['snippet 不是对象，已忽略']
    for key, filename in (('python', 'snippet.py'), ('curl', 'snippet.sh')):
        value = snippet.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            warnings.append(f'{filename} 内容不是字符串，已丢弃')
            continue
        if len(value.encode('utf-8')) > EXPORT_SNIPPET_MAX_BYTES:
            warnings.append(f'{filename} 超过 32KB，已丢弃')
            continue
        clean[key] = value
    return clean, warnings


def _build_export_readme(collection_name, query, result_count, files, app_version):
    """生成人类可读的查询报告说明（不含凭据/路径）"""
    mode_labels = {'vector': '向量', 'id': '文档 ID', 'text': '文本'}
    input_info = query['input']
    if query['mode'] == 'text':
        input_summary = f"文本「{input_info.get('text') or ''}」"
    elif query['mode'] == 'id':
        input_summary = f"文档 ID `{input_info.get('doc_id') or ''}`"
    else:
        input_summary = f"查询向量（{input_info.get('vector_dimension') or '未知'} 维）"
    semantics = query.get('score_semantics') or {}
    higher = semantics.get('higher_is_better')
    higher_text = '越高越好' if higher is True else ('越低越好' if higher is False else '未定义')
    percent_text = '0~1' if semantics.get('percent_0_1') else '原始数值'
    filter_text = query.get('filter') or '无'
    lines = [
        f'# 查询报告 · {collection_name}',
        '',
        f'- 生成时间：{datetime.now().astimezone().isoformat(timespec="seconds")}',
        f'- 应用版本：DashVector-Manager v{app_version}',
        '',
        '## 集合与查询',
        '',
        f'- 集合：`{collection_name}`',
        f'- 查询模式：{mode_labels.get(query["mode"], query["mode"])}',
        f'- 输入摘要：{input_summary}',
        f'- Filter：`{filter_text}`',
        f'- TopK：{query.get("topk")}',
        f'- include_vector：{str(bool(query.get("include_vector"))).lower()}',
    ]
    embedding = query.get('embedding') or {}
    if embedding.get('model'):
        provider = f' · {embedding.get("provider")}' if embedding.get('provider') else ''
        lines.append(
            f'- Embedding：{embedding.get("name") or embedding.get("model")}'
            f'（{embedding.get("model")}{provider}，{embedding.get("dimension") or "未知"} 维）')
    lines.extend([
        '',
        '## 分数语义',
        '',
        f'- metric：`{query.get("metric")}`',
        f'- 语义：{semantics.get("label") or "未知度量"} · {higher_text} · {percent_text}',
        '',
        '## 结果',
        '',
        f'- 共 {result_count} 条结果。',
        '- `docs.jsonl` 保存字段与可选向量；`query.json` 保存完整查询上下文与结果 ID / 分数。',
        '',
        '## 如何复现',
        '',
        '- 安装 `dashvector==%s`（文本模式还需 `openai`）。' % DASHVECTOR_SDK_VERSION,
        '- 在本地填入 API Key / Endpoint 后运行 `snippet.py` 或 `snippet.sh`。',
        '- 片段中的占位符均为大写，不含真实凭据。',
        '',
        '## 文件',
        '',
    ])
    lines.extend(f'- `{name}`' for name in files)
    lines.extend([
        '',
        '> 安全提示：报告包含查询文本与过滤条件，请勿公开分享。',
    ])
    return '\n'.join(lines) + '\n'


def build_export_bundle(docs, meta, include_vector=False, fmt='jsonl',
                        collection_name=None, exported_at=None,
                        query=None, snippet=None):
    """
    把当前视图的数据打包成 zip 字节流。

    目录结构（扁平）：
        export.zip
        ├── docs.jsonl   # 每行一个文档（id / fields / score / 可选 vector）
        └── meta.json    # 采样与导出元信息，不混入数据文件

    数据完全来自调用方传入的 docs（即用户当前看到的同一批数据），
    服务端不会重新采样，保证"导出内容 == 当前视图"。
    """
    if fmt != 'jsonl':
        raise ValueError(f'不支持的导出格式: {fmt}')
    if not isinstance(docs, list):
        raise ValueError('docs 必须是数组')
    if len(docs) > EXPORT_MAX_DOCS:
        raise ValueError(f'单次最多导出 {EXPORT_MAX_DOCS} 条文档')

    rows = [row for row in (
        normalize_export_doc(doc, include_vector=include_vector) for doc in docs
    ) if row is not None]
    if len(rows) != len(docs):
        raise ValueError('docs 中存在无法序列化的条目')

    meta = meta if isinstance(meta, dict) else {}
    source = meta.get('source')
    if source not in ('documents', 'search'):
        source = None
    requested = meta.get('requested')
    requested_count = len(requested) if isinstance(requested, list) else 0
    not_found_raw = meta.get('not_found')
    not_found = [
        item for item in not_found_raw
        if isinstance(item, str)
    ] if isinstance(not_found_raw, list) else []
    manifest = {
        'collection': collection_name or meta.get('collection'),
        'topk': meta.get('topk'),
        'seed': meta.get('seed'),
        'filter': meta.get('filter') or None,
        'sampled': meta.get('sampled'),
        'method': meta.get('method'),
        'row_count': len(rows),
        'exported_at': exported_at or datetime.now().astimezone().isoformat(timespec='seconds'),
        'include_vector': bool(include_vector),
        'format': fmt,
        'source': source,
        'requested_count': requested_count,
        'not_found_count': len(not_found),
        'not_found': not_found,
    }

    payload = ''.join(
        json.dumps(row, ensure_ascii=False) + '\n' for row in rows
    ).encode('utf-8')

    query_report = None
    readme_text = None
    clean_snippet = {}
    report_files = []
    if query is not None:
        normalized_query = _normalize_export_query(query)
        clean_snippet, snippet_warnings = _validate_export_snippet(snippet)
        report_files = ['docs.jsonl', 'meta.json', 'query.json', 'README.md']
        if 'python' in clean_snippet:
            report_files.append('snippet.py')
        if 'curl' in clean_snippet:
            report_files.append('snippet.sh')
        query_report = {
            'report_version': EXPORT_QUERY_REPORT_VERSION,
            'generated_at': manifest['exported_at'],
            'app_version': APP_VERSION,
            'collection': collection_name or meta.get('collection'),
            'query': normalized_query,
            'result': {
                'count': len(rows),
                'items': [
                    {'id': row.get('id'), 'score': row.get('score')}
                    for row in rows[:1000]
                ],
                'include_vector': bool(include_vector),
            },
            'files': report_files,
            'warnings': snippet_warnings,
        }
        readme_text = _build_export_readme(
            collection_name or meta.get('collection') or '',
            normalized_query,
            len(rows),
            report_files,
            APP_VERSION,
        )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('docs.jsonl', payload)
        archive.writestr('meta.json', json.dumps(manifest, ensure_ascii=False, indent=2))
        if query_report is not None:
            archive.writestr('query.json', json.dumps(
                query_report, ensure_ascii=False, indent=2))
            archive.writestr('README.md', readme_text)
            if 'python' in clean_snippet:
                archive.writestr('snippet.py', clean_snippet['python'])
            if 'curl' in clean_snippet:
                archive.writestr('snippet.sh', clean_snippet['curl'])
    buffer.seek(0)

    safe_name = re.sub(r'[^A-Za-z0-9._-]', '_', str(manifest['collection'] or 'collection'))
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    filename = f'dashvector-export-{safe_name}-{stamp}.zip'
    return buffer, filename, manifest


def build_sample_context(collection, topk, filter_cond=None, seed=None, method=None):
    """
    统一采样上下文：collection + topk + filter + seed 的稳定摘要。

    context_key 只用于展示与判断"画像和文档视图是否同一批数据"，
    不落盘、不缓存。method 只是说明取数方式，不参与摘要计算，
    因此同一批采样无论从 /docs 还是 /profile 拿，key 都一致。
    """
    collection_name = None if collection is None else str(collection)
    try:
        topk_value = int(topk)
    except (TypeError, ValueError):
        topk_value = topk
    filter_value = None
    if isinstance(filter_cond, str):
        filter_value = filter_cond.strip() or None
    elif filter_cond:
        filter_value = filter_cond
    seed_value = None
    if seed is not None and not isinstance(seed, bool):
        try:
            seed_value = int(seed)
        except (TypeError, ValueError):
            seed_value = None

    material = json.dumps(
        [collection_name, topk_value, filter_value, seed_value],
        ensure_ascii=False,
        separators=(',', ':'),
    )
    context_key = hashlib.sha256(material.encode('utf-8')).hexdigest()[:16]
    return {
        'collection': collection_name,
        'topk': topk_value,
        'filter': filter_value,
        'seed': seed_value,
        'method': method,
        'context_key': context_key,
    }


def build_sample_meta(collection_name, topk, filter_cond=None,
                      sampled=True, method='random_vector_topk', seed=None):
    """三条取数路径共用的采样元信息，字段固定，前端只解析这一套。"""
    payload = build_sample_context(
        collection_name, topk, filter_cond, seed, method=method
    )
    payload['sampled'] = sampled
    return payload


def get_collection_total_docs(collection):
    """
    尽力读取集合文档总数，仅用于区分“集合确实为空”与“采样未命中”。
    读取失败返回 None，不影响主流程。
    """
    try:
        ok, output = format_response(collection.stats())
    except Exception:
        return None
    if not ok:
        return None
    if not isinstance(output, dict):
        try:
            output = to_jsonable(output)
        except Exception:
            return None
    if not isinstance(output, dict):
        return None
    for key in ('total_doc_count', 'total_docs', 'total', 'count', 'doc_count'):
        value = output.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            total = int(value)
        except (TypeError, ValueError):
            continue
        if total >= 0:
            return total
    return None


def classify_docs_empty_reason(collection, filter_cond, doc_count):
    """
    区分文档页的空结果：
    - filter_no_match：有过滤条件但无匹配
    - collection_empty：无过滤且集合内没有任何文档
    - sample_no_hit：无过滤、集合非空，但本次随机采样未命中
    - unknown：无过滤、本次采样为空，且读不到集合总数（不知道集合是否为空）

    有过滤条件时优先归因为过滤无匹配；读不到总数时不再兜底成
    “集合为空”，因为那会把“不知道”说成“空集合”。
    """
    if doc_count > 0:
        return None
    if filter_cond:
        return 'filter_no_match'
    total = get_collection_total_docs(collection)
    if total == 0:
        return 'collection_empty'
    if total and total > 0:
        return 'sample_no_hit'
    return 'unknown'


# ============================================================
#  采样画像与集合健康（基于当前采样，不重新采样）
# ============================================================
# 阈值与上限集中在这里：路由、纯函数与前端展示共用同一套常量，
# 避免"某个字段空值率 20% 算超、另一处 30% 算超"这类散落判断。
PROFILE_TOP_VALUES = 5                 # 每个字段展示的 Top N 取值
PROFILE_MIN_SAMPLE = 2                 # 少于该样本量不给统计结论（前端显示"不可用"）
PROFILE_NULL_RATE_THRESHOLD = 0.30     # 关键字段空值率告警阈值（严格大于才命中）
PROFILE_CRITICAL_FIELDS = ('id', 'name', 'title', 'content', 'text', 'url')
PROFILE_CRITICAL_FIELDS_LIMIT = 20     # 请求覆盖关键字段时的数量上限
PROFILE_RULE_SAMPLE_IDS = 5            # 每条健康规则回传的样例 ID 上限
PROFILE_NORM_BINS = 10                 # 范数直方图分桶数
PROFILE_NORM_OUTLIER_FACTOR = 10.0     # 范数 > 中位数×该值 或 < 中位数÷该值 记为异常
NEAR_DUP_COSINE_THRESHOLD = 0.99       # 归一化后余弦 ≥ 该值视为近重复
NEAR_DUP_FULL_LIMIT = 500              # 两两比较的样本上限，超出降级为等距抽样比对
NEAR_DUP_MAX_PAIRS = 20                # 返回的最近对数量上限


def _finite_float(value):
    """把值收敛成有限 float；非数值 / NaN / Inf 返回 None。"""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _round_float(value, digits=6):
    return round(float(value), digits) if value is not None else None


def _profile_value_type(value):
    """字段取值的画像类型（bool 必须先于 number 判断）。"""
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'boolean'
    if isinstance(value, (int, float)):
        return 'number'
    if isinstance(value, str):
        return 'string'
    if isinstance(value, (list, tuple)):
        return 'list'
    if isinstance(value, dict):
        return 'object'
    return 'other'


def _canonical_value_key(value):
    """同值不同写法（1 / 1.0 / True）不合并，保证 Top 取值可复现。"""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return repr(value)


def _json_safe_value(value):
    """把字段取值转成可 JSON 序列化的展示值（NaN/Inf 统一为 null）。"""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False, default=str)
    except (TypeError, ValueError):
        return str(value)
    return value


class _ProfileContext:
    """
    一次画像请求内的中间结果缓存。

    字段桶、向量长度与范数都只在这里遍历一遍：字段统计、范数分布、
    近重复与健康规则都复用同一份结果，避免"每个字段/每条规则重新扫一遍 docs"。
    """

    def __init__(self, docs, declared_dimension, critical_fields=None):
        self.docs = docs if isinstance(docs, list) else []
        self.declared_dimension = declared_dimension
        self.sample_size = len(self.docs)
        self.critical_fields = tuple(critical_fields or PROFILE_CRITICAL_FIELDS)
        self.ids = []
        self.dimension_counts = {}     # 向量长度 -> 文档数
        self.missing_vector_count = 0
        self.vector_rows = []          # {'id','values','length','norm','finite'}
        self.field_buckets = {}        # 字段名 -> 计数桶
        self._field_seen = set()
        self._collect()

    def _collect(self):
        for index, doc in enumerate(self.docs):
            doc = doc if isinstance(doc, dict) else {}
            doc_id = doc.get('id')
            doc_id = str(doc_id) if doc_id is not None else f'#{index}'
            self.ids.append(doc_id)
            self._collect_fields(index, doc.get('fields'))
            self._collect_vector(doc_id, doc.get('vector'))

    def _collect_fields(self, index, fields):
        fields = fields if isinstance(fields, dict) else {}
        present = set()
        for name, value in fields.items():
            key = str(name)
            present.add(key)
            bucket = self.field_buckets.get(key)
            if bucket is None:
                # 首次出现在第 index 条：之前的文档都缺这个字段，先记为空值
                bucket = {
                    'nulls': index, 'non_null': 0, 'types': {},
                    'values': {}, 'numbers': [], 'non_finite': 0,
                }
                self.field_buckets[key] = bucket
            if value is None:
                bucket['nulls'] += 1
                continue
            bucket['non_null'] += 1
            value_type = _profile_value_type(value)
            bucket['types'][value_type] = bucket['types'].get(value_type, 0) + 1
            value_key = _canonical_value_key(value)
            entry = bucket['values'].get(value_key)
            if entry is None:
                bucket['values'][value_key] = {
                    'value': _json_safe_value(value), 'count': 1,
                }
            else:
                entry['count'] += 1
            if value_type == 'number':
                number = _finite_float(value)
                if number is None:
                    bucket['non_finite'] += 1
                else:
                    bucket['numbers'].append(number)
        # 之前见过、本条缺失的字段：空值计数 +1
        for key in self._field_seen - present:
            self.field_buckets[key]['nulls'] += 1
        self._field_seen |= present

    def _collect_vector(self, doc_id, vector):
        if not isinstance(vector, (list, tuple)) or not vector:
            self.missing_vector_count += 1
            return
        length = len(vector)
        self.dimension_counts[length] = self.dimension_counts.get(length, 0) + 1

        finite = True
        values = []
        for entry in vector:
            number = _finite_float(entry)
            if number is None:
                finite = False
                break
            values.append(number)
        row = {'id': doc_id, 'values': None, 'length': length, 'norm': None, 'finite': finite}
        if finite:
            norm = math.sqrt(math.fsum(value * value for value in values))
            row['values'] = values
            row['norm'] = norm
        self.vector_rows.append(row)


def _profile_dimension(context):
    observed = sorted(context.dimension_counts)
    declared = context.declared_dimension
    consistent = None
    if declared is not None and observed:
        consistent = observed == [declared]
    return {
        'declared': declared,
        'observed': observed,
        'consistent': consistent,
        'sample_size': context.sample_size,
        'vector_count': sum(context.dimension_counts.values()),
        'missing_vector_count': context.missing_vector_count,
    }


def _profile_fields(context):
    """把字段桶收敛成前端可直接渲染的列表（按字段名排序）。"""
    profile = []
    for name in sorted(context.field_buckets):
        bucket = context.field_buckets[name]
        non_null = bucket['non_null']
        top_values = []
        for _, entry in sorted(
            bucket['values'].items(), key=lambda item: (-item[1]['count'], item[0])
        )[:PROFILE_TOP_VALUES]:
            top_values.append({
                'value': entry['value'],
                'count': entry['count'],
                'ratio': _round_float(entry['count'] / non_null) if non_null else None,
            })

        type_distribution = [
            {
                'type': value_type,
                'count': count,
                'ratio': _round_float(count / non_null) if non_null else None,
            }
            for value_type, count in sorted(
                bucket['types'].items(), key=lambda item: (-item[1], item[0])
            )
        ]

        numeric = None
        if bucket['numbers']:
            values = np.asarray(bucket['numbers'], dtype=float)
            p25, p50, p75, p90 = (float(v) for v in np.percentile(values, [25, 50, 75, 90]))
            numeric = {
                'sample_size': int(values.size),
                'min': float(values.min()),
                'max': float(values.max()),
                'median': p50,
                'p25': p25,
                'p75': p75,
                'p90': p90,
                'non_finite_count': bucket['non_finite'],
            }

        profile.append({
            'field': name,
            'sample_size': context.sample_size,
            'non_null_count': non_null,
            'null_count': bucket['nulls'],
            'null_rate': _round_float(bucket['nulls'] / context.sample_size)
            if context.sample_size else None,
            'distinct_count': len(bucket['values']),
            'type_distribution': type_distribution,
            'top_values': top_values,
            'numeric': numeric,
        })
    return profile


def _norm_histogram(norms):
    """等宽分桶；全部相同范数时退化为单桶。"""
    minimum = float(norms.min())
    maximum = float(norms.max())
    if maximum <= minimum:
        return [{'lower': minimum, 'upper': maximum, 'count': int(norms.size)}]
    edges = np.linspace(minimum, maximum, PROFILE_NORM_BINS + 1)
    counts, _ = np.histogram(norms, bins=edges)
    return [
        {'lower': float(edges[i]), 'upper': float(edges[i + 1]), 'count': int(counts[i])}
        for i in range(PROFILE_NORM_BINS)
    ]


def _profile_norms(context):
    norms = [row['norm'] for row in context.vector_rows if row['norm'] is not None]
    summary = {
        'available': bool(norms),
        'sample_size': context.sample_size,
        'count': len(norms),
        'min': None,
        'median': None,
        'max': None,
        'bins': [],
        'zero_count': sum(1 for row in context.vector_rows if row['finite'] and row['norm'] == 0),
        'non_finite_count': sum(1 for row in context.vector_rows if not row['finite']),
        'outlier_high_count': 0,
        'outlier_low_count': 0,
        'threshold_high': None,
        'threshold_low': None,
        'outlier_factor': PROFILE_NORM_OUTLIER_FACTOR,
    }
    if not norms:
        return summary
    values = np.asarray(norms, dtype=float)
    median = float(np.median(values))
    high = median * PROFILE_NORM_OUTLIER_FACTOR
    low = median / PROFILE_NORM_OUTLIER_FACTOR if median else 0.0
    summary.update({
        'min': float(values.min()),
        'median': median,
        'max': float(values.max()),
        'threshold_high': high,
        'threshold_low': low,
        'outlier_high_count': int(np.sum(values > high)),
        'outlier_low_count': int(np.sum((values < low) & (values > 0))),
        'bins': _norm_histogram(values),
    })
    return summary


def _profile_near_duplicates(context):
    """归一化后的余弦近似；超过上限时等距抽样降级，并在返回里说明。"""
    result = {
        'available': False,
        'sample_size': context.sample_size,
        'compared_count': 0,
        'threshold': NEAR_DUP_COSINE_THRESHOLD,
        'limit': NEAR_DUP_FULL_LIMIT,
        'degraded': False,
        'degraded_reason': None,
        'pairs': [],
        'hit_count': 0,
        'sample_ids': [],
        'note': '',
    }
    declared = context.declared_dimension
    candidates = [
        row for row in context.vector_rows
        if row['finite'] and row['norm'] and row['norm'] > 0
        and (declared is None or row['length'] == declared)
    ]
    if len(candidates) < 2:
        result['note'] = '可用于余弦比对的向量不足 2 条'
        return result

    if len(candidates) > NEAR_DUP_FULL_LIMIT:
        step = len(candidates) / NEAR_DUP_FULL_LIMIT
        candidates = [candidates[int(i * step)] for i in range(NEAR_DUP_FULL_LIMIT)]
        result['degraded'] = True
        result['degraded_reason'] = (
            f'可比对向量超过 {NEAR_DUP_FULL_LIMIT} 条，已降级为等距抽样比对'
            f'（每 {step:.2f} 条取 1 条）'
        )
    result['note'] = result['degraded_reason'] or '对全部可比对向量做两两余弦比较'

    matrix = np.asarray([row['values'] for row in candidates], dtype=float)
    norms = np.asarray([row['norm'] for row in candidates], dtype=float)
    normalized = matrix / norms[:, None]
    similarities = normalized @ normalized.T
    np.fill_diagonal(similarities, -1.0)
    upper = np.triu(similarities, k=1)
    rows, cols = np.where(upper >= NEAR_DUP_COSINE_THRESHOLD)

    scored = sorted(
        ((float(upper[i, j]), int(i), int(j)) for i, j in zip(rows, cols)),
        key=lambda item: (-item[0], item[1], item[2]),
    )
    hit_ids, hit_seen, pairs = [], set(), []
    for similarity, i, j in scored:
        for index in (i, j):
            doc_id = candidates[index]['id']
            if doc_id not in hit_seen:
                hit_seen.add(doc_id)
                hit_ids.append(doc_id)
        if len(pairs) < NEAR_DUP_MAX_PAIRS:
            pairs.append({
                'a': candidates[i]['id'],
                'b': candidates[j]['id'],
                'similarity': _round_float(similarity),
            })

    result.update({
        'available': True,
        'compared_count': len(candidates),
        'pairs': pairs,
        'hit_count': len(hit_ids),
        'sample_ids': hit_ids[:PROFILE_RULE_SAMPLE_IDS],
    })
    return result


def _profile_rule(rule_id, title, severity, threshold, sample_size,
                  available=True, hit_count=None, sample_ids=None,
                  details=None, note=''):
    return {
        'id': rule_id,
        'title': title,
        'severity': severity,
        'threshold': threshold,
        'sample_size': sample_size,
        'available': bool(available),
        'hit_count': hit_count,
        'sample_ids': (sample_ids or [])[:PROFILE_RULE_SAMPLE_IDS],
        'details': details or {},
        'note': note,
    }


def _profile_health(context, fields, norms, near_duplicates):
    rules = []
    declared = context.declared_dimension
    dimension = _profile_dimension(context)

    # 规则 1：向量维度与集合声明不符
    if declared is None:
        rules.append(_profile_rule(
            'dimension_mismatch', '向量维度与集合声明不符', 'error',
            None, context.sample_size, available=False,
            note='集合未声明维度，无法比对',
        ))
    else:
        mismatched = [
            row['id'] for row in context.vector_rows if row['length'] != declared
        ]
        rules.append(_profile_rule(
            'dimension_mismatch', '向量维度与集合声明不符', 'error',
            declared, context.sample_size, available=True,
            hit_count=len(mismatched), sample_ids=mismatched,
            details={
                'declared': declared,
                'observed': dimension['observed'],
                'missing_vector_count': context.missing_vector_count,
            },
        ))

    # 规则 2：关键字段空值率超阈值
    critical = [item for item in fields if item['field'] in context.critical_fields]
    fallback = not critical
    candidates = fields if fallback else critical
    violating = [
        item for item in candidates
        if (item['null_rate'] or 0) > PROFILE_NULL_RATE_THRESHOLD
    ]
    if not candidates:
        rules.append(_profile_rule(
            'critical_null_rate', '关键字段空值率超阈值', 'warning',
            PROFILE_NULL_RATE_THRESHOLD, context.sample_size, available=False,
            note='样本中没有可评估的字段',
        ))
    else:
        violating_names = {item['field'] for item in violating}
        hit_ids = []
        for doc, doc_id in zip(context.docs, context.ids):
            doc_fields = doc.get('fields') if isinstance(doc, dict) else None
            doc_fields = doc_fields if isinstance(doc_fields, dict) else {}
            if any(doc_fields.get(name) is None for name in violating_names):
                hit_ids.append(doc_id)
        rules.append(_profile_rule(
            'critical_null_rate', '关键字段空值率超阈值', 'warning',
            PROFILE_NULL_RATE_THRESHOLD, context.sample_size, available=True,
            hit_count=len(hit_ids), sample_ids=hit_ids,
            details={
                'critical_fields': list(context.critical_fields),
                'evaluated_fields': [item['field'] for item in candidates],
                'fallback_all_fields': fallback,
                'violating_fields': [
                    {
                        'field': item['field'],
                        'null_count': item['null_count'],
                        'null_rate': item['null_rate'],
                    }
                    for item in sorted(violating, key=lambda item: -item['null_rate'])
                ],
            },
            note=('未发现内置关键字段，按全部字段评估' if fallback else ''),
        ))

    # 规则 3：近重复向量
    rules.append(_profile_rule(
        'near_duplicate_vectors', '近重复向量', 'warning',
        NEAR_DUP_COSINE_THRESHOLD, context.sample_size,
        available=near_duplicates['available'],
        hit_count=near_duplicates['hit_count'] if near_duplicates['available'] else None,
        sample_ids=near_duplicates['sample_ids'],
        details={
            'pairs': near_duplicates['pairs'],
            'compared_count': near_duplicates['compared_count'],
            'degraded': near_duplicates['degraded'],
            'degraded_reason': near_duplicates['degraded_reason'],
        },
        note=near_duplicates['note'],
    ))

    # 规则 4：零向量 / 非有限值
    invalid_ids = [
        row['id'] for row in context.vector_rows
        if not row['finite'] or row['norm'] == 0
    ]
    rules.append(_profile_rule(
        'invalid_vectors', '零向量或非有限值（NaN/Inf）', 'error',
        None, context.sample_size, available=True,
        hit_count=len(invalid_ids), sample_ids=invalid_ids,
        details={
            'zero_count': norms['zero_count'],
            'non_finite_count': norms['non_finite_count'],
            'missing_vector_count': context.missing_vector_count,
        },
    ))

    available_rules = [rule for rule in rules if rule['available']]
    ok = None
    if available_rules:
        ok = all((rule['hit_count'] or 0) == 0 for rule in available_rules)
    return {
        'available': bool(available_rules),
        'ok': ok,
        'partial': any(not rule['available'] for rule in rules),
        'rules': rules,
    }


def build_collection_profile(docs, declared_dimension, critical_fields=None):
    """
    纯函数：基于传入的同一批采样文档构建画像，不做任何重新采样。

    返回结构（sample_size / estimated 贯穿各段，便于前端统一标注"估计值"）：
        available / unavailable_reason / sample_size / estimated
        dimension_check / fields / vector{norm, near_duplicate} / health
    """
    context = _ProfileContext(docs, declared_dimension, critical_fields)
    profile = {
        'available': context.sample_size >= PROFILE_MIN_SAMPLE,
        'unavailable_reason': None,
        'sample_size': context.sample_size,
        'estimated': True,
        'min_sample_size': PROFILE_MIN_SAMPLE,
        'dimension_check': _profile_dimension(context),
        'fields': [],
        'vector': {
            'norm': _profile_norms(context),
            'near_duplicate': _profile_near_duplicates(context),
        },
        'health': None,
    }

    if not profile['available']:
        profile['unavailable_reason'] = (
            'no_sample' if context.sample_size == 0 else 'insufficient_sample'
        )
        # 样本不足时不给统计结论：数值一律留空并标记不可用，避免前端把 0 当成"健康"
        profile['vector'] = {
            'norm': {
                'available': False,
                'sample_size': context.sample_size,
                'count': None,
                'min': None,
                'median': None,
                'max': None,
                'bins': [],
                'zero_count': None,
                'non_finite_count': None,
                'outlier_high_count': None,
                'outlier_low_count': None,
                'threshold_high': None,
                'threshold_low': None,
                'outlier_factor': PROFILE_NORM_OUTLIER_FACTOR,
            },
            'near_duplicate': {
                'available': False,
                'sample_size': context.sample_size,
                'compared_count': None,
                'threshold': NEAR_DUP_COSINE_THRESHOLD,
                'limit': NEAR_DUP_FULL_LIMIT,
                'degraded': False,
                'degraded_reason': None,
                'pairs': [],
                'hit_count': None,
                'sample_ids': [],
                'note': '样本不足，无法比对',
            },
        }
        profile['health'] = {
            'available': False,
            'ok': None,
            'partial': True,
            'rules': [
                _profile_rule(rule_id, title, severity, threshold, context.sample_size,
                              available=False, note='样本不足，无法评估')
                for rule_id, title, severity, threshold in (
                    ('dimension_mismatch', '向量维度与集合声明不符', 'error',
                     context.declared_dimension),
                    ('critical_null_rate', '关键字段空值率超阈值', 'warning',
                     PROFILE_NULL_RATE_THRESHOLD),
                    ('near_duplicate_vectors', '近重复向量', 'warning',
                     NEAR_DUP_COSINE_THRESHOLD),
                    ('invalid_vectors', '零向量或非有限值（NaN/Inf）', 'error', None),
                )
            ],
        }
        return profile

    fields = _profile_fields(context)
    norms = profile['vector']['norm']
    near_duplicates = profile['vector']['near_duplicate']
    profile['fields'] = fields
    profile['health'] = _profile_health(context, fields, norms, near_duplicates)
    return profile


@app.route('/api/collections/<name>/profile')
def collection_profile(name):
    """
    字段画像 + 向量维度/范数 + 健康检查，全部基于当前采样。

    采样上下文与 /docs 完全一致（同一个 collection + topk + filter + seed →
    同一批文档），因此画像与文档页看到的是同一批数据，而不是新开一次随机采样。
    """
    if not NUMPY_AVAILABLE:
        return jsonify({'error': 'numpy 未安装，无法计算画像'}), 500

    client, err = require_client()
    if err:
        return err

    topk = clamp_sample_topk(request.args.get('topk', 100, type=int), default=100, minimum=1)
    filter_cond = (request.args.get('filter') or '').strip()
    if filter_cond:
        filter_err = validate_filter_expression(filter_cond)
        if filter_err:
            return jsonify({'error': filter_err}), 400

    seed, seed_err = parse_sample_seed(request.args.get('seed'))
    if seed_err:
        return jsonify({'error': seed_err}), 400

    critical_fields = None
    raw_critical = request.args.get('critical_fields')
    if raw_critical is not None:
        critical_fields = [
            item.strip() for item in raw_critical.split(',') if item.strip()
        ][:PROFILE_CRITICAL_FIELDS_LIMIT]
        if not critical_fields:
            return jsonify({'error': 'critical_fields 不能为空'}), 400

    try:
        info_resp = client.describe(name)
        ok, info = format_response(info_resp)
        if not ok:
            return jsonify({'error': info}), 400

        dimension = extract_dimension(info)
        collection = client.get(name)
        random_vector = build_sample_vector(dimension, seed)
        query_kwargs = {'topk': topk, 'include_vector': True}
        if filter_cond:
            query_kwargs['filter'] = filter_cond
        resp = collection.query(vector=random_vector, **query_kwargs)
        ok, results = format_response(resp)
        if not ok:
            return jsonify({'error': results}), 400

        docs = results if isinstance(results, list) else []
        profile = build_collection_profile(
            docs, dimension, critical_fields=critical_fields
        )

        payload = build_sample_meta(
            name, topk, filter_cond,
            sampled=True, method='random_vector_topk', seed=seed
        )
        payload.update(profile)
        payload.update({
            'collection': name,
            'dimension': dimension,
            'count': len(docs),
            'empty_reason': classify_docs_empty_reason(collection, filter_cond, len(docs)),
        })
        return safe_jsonify(payload)
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/collections/<name>/docs')
def fetch_docs(name):
    """
    浏览文档 — 使用随机向量查询获取文档列表
    DashVector 无直接 "列出全部文档" API，
    此处用随机向量 + topk 获取采样结果。

    注意：返回的是"随机中心点的 TopK 近邻"采样结果，
    既不是全量列表，也不是全量数据。中心向量由 seed 确定生成：
    同一 collection + topk + filter + seed 会得到同一批 ID；
    不传 seed 时服务端补一个并在响应中回显，供"重放本次采样"使用。
    响应中通过统一的采样元信息（sampled / method / seed / filter 等）
    与 empty_reason 明确标识，避免调用方（前端）误判。
    """
    client, err = require_client()
    if err:
        return err

    topk = clamp_sample_topk(request.args.get('topk', 100, type=int), default=100, minimum=1)
    filter_cond = (request.args.get('filter') or '').strip()
    if filter_cond:
        filter_err = validate_filter_expression(filter_cond)
        if filter_err:
            return jsonify({'error': filter_err}), 400

    seed, seed_err = parse_sample_seed(request.args.get('seed'))
    if seed_err:
        return jsonify({'error': seed_err}), 400

    try:
        # 先获取集合维度信息
        info_resp = client.describe(name)
        ok, info = format_response(info_resp)
        if not ok:
            return jsonify({'error': info}), 400

        # 从集合详情提取真实维度（支持 protobuf/dict）
        dimension = extract_dimension(info)

        # 用 seed 确定性地生成随机中心向量，再取 TopK 近邻
        collection = client.get(name)
        random_vector = build_sample_vector(dimension, seed)
        query_kwargs = {'topk': topk, 'include_vector': True}
        if filter_cond:
            query_kwargs['filter'] = filter_cond
        resp = collection.query(vector=random_vector, **query_kwargs)
        ok, results = format_response(resp)

        if ok:
            docs = results if isinstance(results, list) else []
            payload = build_sample_meta(
                name, topk, filter_cond,
                sampled=True, method='random_vector_topk', seed=seed
            )
            payload.update({
                'docs': docs,
                'dimension': dimension,
                'count': len(docs),
                # 兼容既有字段
                'sample_method': 'random_vector_topk',
                'sample_note': ('随机采样（以随机向量取 TopK 近邻）：仅覆盖集合中的部分文档，'
                                '不代表全量数据；固定 seed 可重放同一批数据，未传 seed 时服务端会补一个'),
                # 空结果归因：filter_no_match / collection_empty / sample_no_hit
                'empty_reason': classify_docs_empty_reason(collection, filter_cond, len(docs)),
            })
            return safe_jsonify(payload)
        else:
            return jsonify({'error': results}), 400
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/collections/<name>/docs', methods=['POST'])
@require_local_request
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
@require_local_request
def delete_docs(name):
    """
    删除文档（先备份再删除）。

    批量删除只处理本次传入的 ID：先按 ID 精确取回完整文档（id + vector + fields）
    落到配置目录 backups/ 下，备份成功后才调用 SDK 删除。取回不完整的文档不会
    被删除，避免出现"删了但没备份"的空档。
    """
    client, err = require_client()
    if err:
        return err

    data = request.get_json(force=True, silent=True) or {}
    ids, ids_err = normalize_doc_ids(data.get('ids'), limit=DELETE_MAX_IDS, action='删除')
    if ids_err:
        return jsonify({'error': ids_err}), 400

    try:
        collection = client.get(name)

        found, not_found = [], []
        for chunk in _chunked(ids, IMPORT_BATCH_SIZE):
            chunk_found, chunk_missing = fetch_docs_by_ids(collection, chunk, include_vector=True)
            found.extend(chunk_found)
            not_found.extend(chunk_missing)

        if not found:
            return jsonify({
                'error': '未取回任何文档，已取消删除（没有可备份的内容）',
                'not_found': not_found,
            }), 400

        incomplete = [
            str(doc.get('id')) for doc in found
            if not isinstance(doc.get('vector'), list) or not doc.get('vector')
        ]
        if incomplete:
            return jsonify({
                'error': '部分文档未取回向量，已取消删除以避免备份不完整',
                'incomplete_ids': incomplete,
            }), 400

        backup_docs = [_canonical_backup_doc(doc) for doc in found]
        backup = write_delete_backup(name, backup_docs)

        resp = collection.delete([doc['id'] for doc in backup_docs])
        ok, output = format_response(resp)
        if ok:
            payload = {
                'message': f'已备份并删除 {len(backup_docs)} 个文档',
                'deleted': [doc['id'] for doc in backup_docs],
                'not_found': not_found,
                'backup': backup,
            }
            if not_found:
                payload['message'] += f'（{len(not_found)} 个 ID 未找到）'
            return jsonify(payload)
        return jsonify({
            'error': str(output),
            'backup': backup,
            'not_found': not_found,
        }), 400
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


# ============================================================
#  小批量导入（JSONL / CSV）与删除备份
# ============================================================

# 导入相关常量集中在这里，前端通过响应读取 batch_size，不各自写死
IMPORT_MAX_BYTES = 20 * 1024 * 1024       # 单个上传文件上限
IMPORT_PREVIEW_ROWS = 50                 # preview 返回的前 N 行
IMPORT_BATCH_SIZE = 100                  # 写侧唯一分批大小（导入 / 恢复共用）
IMPORT_VERIFY_SAMPLE = 10                # 导入完成后按 ID 回读确认的条数
IMPORT_SESSION_TTL = 1800                # 解析结果在内存中的保留时间（秒）
IMPORT_MAX_SESSIONS = 8                  # 同时缓存的导入会话上限
IMPORT_ERROR_LIMIT = 500                 # 单次响应最多返回的错误条目
DELETE_MAX_IDS = 500                     # 单次删除 / 备份的 ID 上限
IMPORT_SUPPORTED_FORMATS = ('jsonl', 'csv')
IMPORT_MODES = ('insert', 'upsert')
IMPORT_RESERVED_KEYS = frozenset({'id', 'vector', 'fields', 'score'})

# 删除备份：配置目录下的 backups/，文件名带集合名与时间戳
BACKUP_DIR_NAME = 'backups'
BACKUP_PREFIX = 'dv-backup-'
BACKUP_SUFFIX = '.jsonl'

# 导入会话：token -> 解析结果 / 进度 / 失败行。只在内存中，不落盘。
_import_sessions = {}
_import_lock = threading.RLock()

# DashVector FieldType 枚举值（protobuf / dict 两种来源）到类型名的映射
_FIELD_TYPE_BY_CODE = {0: 'BOOL', 1: 'STRING', 2: 'INT', 3: 'FLOAT', 4: 'LONG'}


def _chunked(items, size):
    """按固定大小切分列表（导入 / 删除共用同一分批常量）。"""
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _now_iso():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _cleanup_import_sessions(now=None):
    """清理过期会话；超过上限时淘汰最旧的、不在运行中的会话。"""
    now = time.time() if now is None else now
    expired = [
        token for token, session in _import_sessions.items()
        if session.get('status') != 'running'
        and now - session.get('created_at', now) > IMPORT_SESSION_TTL
    ]
    for token in expired:
        _import_sessions.pop(token, None)

    if len(_import_sessions) >= IMPORT_MAX_SESSIONS:
        candidates = sorted(
            (session.get('created_at', 0), token)
            for token, session in _import_sessions.items()
            if session.get('status') != 'running'
        )
        while len(_import_sessions) >= IMPORT_MAX_SESSIONS and candidates:
            _, token = candidates.pop(0)
            _import_sessions.pop(token, None)


def get_import_session(token):
    """读取导入会话；不存在 / 已过期返回 None。"""
    if not isinstance(token, str) or not token:
        return None
    with _import_lock:
        _cleanup_import_sessions()
        return _import_sessions.get(token)


def detect_import_format(filename, explicit=None):
    """按显式参数或文件扩展名判断 JSONL / CSV。返回 (format, error)。"""
    value = (explicit or '').strip().lower()
    if value:
        if value not in IMPORT_SUPPORTED_FORMATS:
            return None, f'不支持的格式：{value}（仅支持 JSONL / CSV）'
        return value, None

    name = (filename or '').strip().lower()
    if name.endswith('.csv'):
        return 'csv', None
    if name.endswith('.jsonl') or name.endswith('.ndjson'):
        return 'jsonl', None
    return None, '无法识别文件格式，请使用 .jsonl / .ndjson / .csv 文件'


def _raise_csv_field_limit():
    """放宽 csv 单字段长度限制，避免超长向量列被截断。"""
    limit = sys.maxsize
    while True:
        try:
            csv.field_size_limit(limit)
            return
        except OverflowError:
            limit //= 10


def _parse_vector_value(raw):
    """把 JSONL / CSV 里的向量值统一解析为列表。返回 (vector, error)。"""
    if raw is None:
        return None, '向量缺失'
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None, '向量为空'
        try:
            raw = json.loads(text)
        except ValueError:
            return None, '向量不是合法 JSON 数组'
    if not isinstance(raw, list):
        return None, '向量必须是数组'
    if not raw:
        return None, '向量为空'
    return raw, None


def _extract_import_fields(obj):
    """从一行 JSON 对象提取 fields：优先 fields 字段，否则收集非保留键。"""
    if 'fields' in obj:
        fields = obj.get('fields')
        if fields is None:
            fields = {}
        if not isinstance(fields, dict):
            return None, 'fields 必须是对象'
        merged = dict(fields)
        # fields 之外的非保留键也并入，避免静默丢字段
        for key, value in obj.items():
            if key not in IMPORT_RESERVED_KEYS and key not in merged:
                merged[key] = value
        return merged, None
    return {k: v for k, v in obj.items() if k not in IMPORT_RESERVED_KEYS}, None


def parse_import_jsonl(text):
    """解析 JSONL：每行一个对象，支持 id/vector/fields 或扁平字段两种写法。"""
    rows, field_names = [], []
    for line_no, raw in enumerate(text.split('\n'), start=1):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except ValueError as exc:
            rows.append({
                'row': line_no, 'id': None, 'vector': None, 'fields': {},
                'error': f'JSON 解析失败：{exc}',
            })
            continue
        if not isinstance(obj, dict):
            rows.append({
                'row': line_no, 'id': None, 'vector': None, 'fields': {},
                'error': '每行必须是 JSON 对象',
            })
            continue

        fields, fields_err = _extract_import_fields(obj)
        vector, vector_err = _parse_vector_value(obj.get('vector'))
        if fields:
            for name in fields:
                if name not in field_names:
                    field_names.append(name)
        rows.append({
            'row': line_no,
            'id': obj.get('id'),
            'vector': vector,
            'fields': fields or {},
            'error': None,
            'fields_error': fields_err,
            'vector_error': vector_err,
        })
    return rows, ['id', 'vector'] + field_names


def parse_import_csv(text):
    """解析 CSV：表头必须包含 id / vector，其余列按字段处理。"""
    _raise_csv_field_limit()
    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError('CSV 文件为空')

    header = [(name or '').strip() for name in header]
    if not any(header):
        raise ValueError('CSV 表头为空')
    if len(set(header)) != len(header):
        raise ValueError('CSV 表头存在重复列名')
    if 'id' not in header:
        raise ValueError('CSV 表头缺少 id 列')
    if 'vector' not in header:
        raise ValueError('CSV 表头缺少 vector 列')

    field_names = [name for name in header if name not in ('id', 'vector', 'score')]
    rows = []
    for row_no, values in enumerate(reader, start=1):
        if not any(str(value).strip() for value in values):
            continue
        if len(values) != len(header):
            rows.append({
                'row': row_no, 'id': None, 'vector': None, 'fields': {},
                'error': f'列数 {len(values)} 与表头 {len(header)} 不一致',
            })
            continue

        obj = dict(zip(header, values))
        vector, vector_err = _parse_vector_value(obj.get('vector'))
        rows.append({
            'row': row_no,
            'id': obj.get('id'),
            'vector': vector,
            'fields': {name: obj.get(name, '') for name in field_names},
            'error': None,
            'fields_error': None,
            'vector_error': vector_err,
        })
    return rows, ['id', 'vector'] + field_names


def parse_import_text(text, fmt):
    """按格式解析文本，返回 (rows, columns)；整体性错误抛 ValueError。"""
    try:
        if fmt == 'jsonl':
            return parse_import_jsonl(text)
        if fmt == 'csv':
            return parse_import_csv(text)
    except csv.Error as exc:
        raise ValueError(f'CSV 解析失败：{exc}')
    raise ValueError(f'不支持的格式：{fmt}')


def _normalize_field_type(raw):
    """把 protobuf / dict / 枚举字符串统一成 BOOL/STRING/INT/FLOAT/LONG。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return _FIELD_TYPE_BY_CODE.get(raw)
    if hasattr(raw, 'name') and isinstance(getattr(raw, 'name'), str):
        raw = raw.name
    if isinstance(raw, str):
        value = raw.strip().upper()
        if value.startswith('FIELD_TYPE_'):
            value = value[len('FIELD_TYPE_'):]
        aliases = {
            'BOOL': 'BOOL', 'BOOLEAN': 'BOOL',
            'STRING': 'STRING', 'STR': 'STRING',
            'INT': 'INT', 'INT32': 'INT', 'INTEGER': 'INT',
            'FLOAT': 'FLOAT', 'DOUBLE': 'FLOAT',
            'LONG': 'LONG', 'INT64': 'LONG',
        }
        return aliases.get(value)
    return None


def extract_fields_schema(info):
    """从集合详情提取字段 Schema（字段名 -> 类型名），读不到时返回空 dict。"""
    schema = getattr(info, 'fields_schema', None)
    if schema is None and isinstance(info, dict):
        schema = info.get('fields_schema') or info.get('fieldsSchema')
    if not isinstance(schema, dict):
        return {}
    result = {}
    for name, raw_type in schema.items():
        field_type = _normalize_field_type(raw_type)
        if field_type:
            result[str(name)] = field_type
    return result


def extract_vector_dtype(info):
    """从集合详情提取向量数据类型（INT / FLOAT），未知返回 None。"""
    try:
        raw = getattr(info, 'dtype', None)
    except Exception:
        raw = None
    if raw is None and isinstance(info, dict):
        raw = info.get('dtype')
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return {0: 'FLOAT', 1: 'INT'}.get(raw)
    if hasattr(raw, 'name') and isinstance(getattr(raw, 'name'), str):
        raw = raw.name
    if isinstance(raw, str):
        value = raw.strip().upper()
        if value.startswith('VECTOR_TYPE_'):
            value = value[len('VECTOR_TYPE_'):]
        if value in ('FLOAT', 'INT'):
            return value
    return None


def _normalize_import_id(raw):
    """ID 统一为去空白后的字符串；空值 / 布尔 / 小数视为非法。"""
    if raw is None:
        return None, 'ID 不能为空'
    if isinstance(raw, bool):
        return None, 'ID 不能是布尔值'
    if isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            return None, 'ID 不能是小数'
        raw = int(raw)
    if isinstance(raw, int):
        raw = str(raw)
    if not isinstance(raw, str):
        return None, 'ID 必须是字符串'
    doc_id = raw.strip()
    if not doc_id:
        return None, 'ID 不能为空'
    if len(doc_id) > 512:
        return None, 'ID 长度不能超过 512'
    return doc_id, None


def _normalize_import_vector(raw, dimension, vector_dtype=None):
    """校验向量：非空、维度一致、元素为有限数值；按集合 dtype 归一。"""
    if raw is None:
        return None, '向量缺失'
    if not isinstance(raw, list):
        return None, '向量必须是数组'
    if not raw:
        return None, '向量为空'
    if dimension and len(raw) != dimension:
        return None, f'向量维度 {len(raw)} 与集合维度 {dimension} 不一致'

    values = []
    for index, value in enumerate(raw):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None, f'向量第 {index + 1} 个元素不是数值'
        if isinstance(value, float) and not math.isfinite(value):
            return None, f'向量第 {index + 1} 个元素不是有限数值'
        if vector_dtype == 'INT':
            if isinstance(value, float) and not value.is_integer():
                return None, f'向量第 {index + 1} 个元素不是整数（集合向量类型为 INT）'
            values.append(int(value))
        else:
            values.append(float(value))
    return values, None


def _coerce_field_value(value, field_type):
    """按集合 Schema 校验并转换字段值。返回 (value, error)。"""
    if value is None:
        return None, '字段值为空'
    if field_type == 'STRING':
        if isinstance(value, str):
            return value, None
        return None, '字段类型应为字符串'
    if field_type == 'BOOL':
        if isinstance(value, bool):
            return value, None
        if isinstance(value, str):
            text = value.strip().lower()
            if text == 'true':
                return True, None
            if text == 'false':
                return False, None
        return None, '字段类型应为布尔值（true / false）'
    if field_type in ('INT', 'LONG'):
        if isinstance(value, bool):
            return None, f'字段类型应为整数（{field_type}）'
        if isinstance(value, int):
            number = value
        elif isinstance(value, float):
            if not math.isfinite(value) or not value.is_integer():
                return None, f'字段类型应为整数（{field_type}）'
            number = int(value)
        elif isinstance(value, str):
            text = value.strip()
            if not re.fullmatch(r'[+-]?\d+', text):
                return None, f'字段类型应为整数（{field_type}）'
            number = int(text)
        else:
            return None, f'字段类型应为整数（{field_type}）'
        if field_type == 'INT' and not (-2 ** 31 <= number <= 2 ** 31 - 1):
            return None, '数值超出 INT 范围'
        if field_type == 'LONG' and not (-2 ** 63 <= number <= 2 ** 63 - 1):
            return None, '数值超出 LONG 范围'
        return number, None
    if field_type == 'FLOAT':
        if isinstance(value, bool):
            return None, '字段类型应为数值（FLOAT）'
        if isinstance(value, (int, float)):
            number = float(value)
        elif isinstance(value, str):
            text = value.strip()
            if not text:
                return None, '字段值为空'
            try:
                number = float(text)
            except ValueError:
                return None, '字段类型应为数值（FLOAT）'
        else:
            return None, '字段类型应为数值（FLOAT）'
        if not math.isfinite(number):
            return None, '字段值必须是有限数值'
        return number, None
    return value, None


def validate_import_rows(session):
    """
    逐行校验导入数据，返回 (valid_rows, errors)。

    valid_rows 为可直接写入的 {row, id, vector, fields}；
    errors 带行号 / 字段 / 错误码，供 dry-run 与失败行下载使用。
    """
    dimension = session.get('dimension')
    vector_dtype = session.get('vector_dtype')
    schema = session.get('schema') or {}

    seen_ids = {}
    valid_rows, errors = [], []
    for row in session['rows']:
        row_errors = []
        if row.get('error'):
            # 结构性错误（JSON 解析失败 / 列数不符）后不再逐字段校验，避免重复报错
            row_errors.append({
                'code': 'parse_error', 'field': None, 'message': row['error'],
                'row': row['row'],
            })
            row['errors'] = row_errors
            row['normalized'] = None
            errors.extend(row_errors)
            continue

        doc_id, id_err = _normalize_import_id(row.get('id'))
        if id_err:
            row_errors.append({'code': 'id_invalid', 'field': 'id', 'message': id_err})

        vector_error = row.get('vector_error')
        if vector_error:
            vector = row.get('vector') if isinstance(row.get('vector'), list) else None
        else:
            vector, vector_error = _normalize_import_vector(
                row.get('vector'), dimension, vector_dtype
            )
        if vector_error:
            row_errors.append({
                'code': 'vector_invalid', 'field': 'vector', 'message': vector_error,
            })

        raw_fields = row.get('fields')
        if row.get('fields_error'):
            row_errors.append({
                'code': 'fields_invalid', 'field': 'fields',
                'message': row['fields_error'],
            })
            raw_fields = {}
        elif not isinstance(raw_fields, dict):
            row_errors.append({
                'code': 'fields_invalid', 'field': 'fields', 'message': 'fields 必须是对象',
            })
            raw_fields = {}

        fields = {}
        for name, value in raw_fields.items():
            field_type = schema.get(name)
            if field_type:
                coerced, field_err = _coerce_field_value(value, field_type)
                if field_err:
                    row_errors.append({
                        'code': 'field_type', 'field': str(name),
                        'message': f'{name}：{field_err}',
                    })
                else:
                    fields[name] = coerced
            elif value is None:
                row_errors.append({
                    'code': 'field_empty', 'field': str(name),
                    'message': f'{name}：字段值为空',
                })
            elif isinstance(value, (str, int, float, bool)):
                fields[name] = value
            else:
                row_errors.append({
                    'code': 'field_type', 'field': str(name),
                    'message': f'{name}：字段值必须是字符串、数字或布尔值',
                })

        if doc_id:
            first_row = seen_ids.get(doc_id)
            if first_row is None:
                seen_ids[doc_id] = row['row']
            else:
                row_errors.append({
                    'code': 'duplicate_id', 'field': 'id',
                    'message': f'ID 与第 {first_row} 行重复',
                })

        for item in row_errors:
            item['row'] = row['row']
        row['errors'] = row_errors
        if row_errors:
            errors.extend(row_errors)
            row['normalized'] = None
        else:
            normalized = {
                'row': row['row'], 'id': doc_id, 'vector': vector, 'fields': fields,
            }
            row['normalized'] = normalized
            valid_rows.append(normalized)

    return valid_rows, errors


def _preview_value(value):
    """预览用值：长字符串截断，复杂对象转 JSON 文本。"""
    if isinstance(value, str):
        return value if len(value) <= 200 else value[:200] + '...'
    if value is None or isinstance(value, (int, float, bool)):
        return value
    try:
        text = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(value)
    return text if len(text) <= 200 else text[:200] + '...'


def build_import_preview(session):
    """构造 preview 响应：字段列、总行数、前 N 行（向量只给摘要）。"""
    rows = []
    for row in session['rows'][:IMPORT_PREVIEW_ROWS]:
        vector = row.get('vector')
        rows.append({
            'row': row['row'],
            'id': None if row.get('id') is None else str(row['id']),
            'vector_length': len(vector) if isinstance(vector, list) else None,
            'vector_preview': vector[:4] if isinstance(vector, list) else [],
            'fields': {
                name: _preview_value(value)
                for name, value in (row.get('fields') or {}).items()
            },
            'error': row.get('error'),
        })
    return rows


def _cap_import_errors(errors):
    """限制响应里的错误条数，完整失败行仍可下载。"""
    capped = [dict(item) for item in errors[:IMPORT_ERROR_LIMIT]]
    return capped, len(errors) > IMPORT_ERROR_LIMIT


def _build_sdk_doc(item):
    """把规范化的导入条目转成 SDK Doc。"""
    return Doc(
        id=item['id'],
        vector=item.get('vector'),
        fields=item.get('fields') or {},
    )


def write_docs_batch(collection, docs, mode='insert'):
    """
    写入一批文档（<= IMPORT_BATCH_SIZE）。

    整批返回失败时逐条重试，用于定位具体失败行 —— SDK 的 insert/upsert
    只返回整批的 code/message，不提供逐条结果。返回:
        {submitted, succeeded, failures, calls}
    """
    if not docs:
        return {'submitted': 0, 'succeeded': [], 'failures': [], 'calls': 0}

    method_name = 'upsert' if mode == 'upsert' else 'insert'
    try:
        sdk_docs = [_build_sdk_doc(item) for item in docs]
        resp = getattr(collection, method_name)(sdk_docs)
        ok, message = format_response(resp)
    except Exception as exc:
        ok, message = False, str(exc)

    if ok:
        return {'submitted': len(docs), 'succeeded': list(docs), 'failures': [], 'calls': 1}

    submitted, succeeded, failures, calls = 0, [], [], 1
    for item in docs:
        try:
            resp = getattr(collection, method_name)([_build_sdk_doc(item)])
            item_ok, item_message = format_response(resp)
        except Exception as exc:
            item_ok, item_message = False, str(exc)
        calls += 1
        if item_ok:
            submitted += 1
            succeeded.append(item)
        else:
            failures.append({
                'row': item.get('row'),
                'id': item.get('id'),
                'stage': 'write',
                'code': 'write_failed',
                'message': str(item_message) or '写入失败',
            })
    return {'submitted': submitted, 'succeeded': succeeded, 'failures': failures, 'calls': calls}


def write_docs_in_batches(collection, docs, mode='insert'):
    """按 IMPORT_BATCH_SIZE 分批写入，任一批失败都不影响后续批次。"""
    submitted, succeeded, failures = 0, [], []
    batches = 0
    for batch in _chunked(docs, IMPORT_BATCH_SIZE):
        batches += 1
        result = write_docs_batch(collection, batch, mode)
        submitted += result['submitted']
        succeeded.extend(result['succeeded'])
        failures.extend(result['failures'])
    return {
        'submitted': submitted,
        'succeeded': succeeded,
        'failures': failures,
        'batches': batches,
    }


def verify_import_docs(collection, docs):
    """
    导入完成后按 ID 抽 10 条回读确认。

    confirmed 为实际读回的条数；回读接口报错时 confirmed=None 并原样返回错误，
    不会把"没读到"包装成成功。
    """
    ids = [item['id'] for item in docs if item.get('id')]
    if not ids:
        return {'requested': [], 'confirmed': 0, 'missing': [], 'error': None}

    sample = random.sample(ids, min(IMPORT_VERIFY_SAMPLE, len(ids)))
    try:
        found, not_found = fetch_docs_by_ids(collection, sample, include_vector=False)
    except Exception as exc:
        return {'requested': sample, 'confirmed': None, 'missing': [], 'error': str(exc)}

    return {
        'requested': sample,
        'confirmed': len(found),
        'missing': not_found,
        'error': None,
    }


def _run_import_commit(session, collection, valid_rows, validation_errors, mode):
    """后台线程：分批写入 -> 汇总失败行 -> 按 ID 回读确认。"""
    failures = [dict(item, stage='validate') for item in validation_errors]
    failed_row_numbers = {item['row'] for item in validation_errors}
    succeeded = []
    submitted = 0
    total = len(session['rows'])

    try:
        batches = list(_chunked(valid_rows, IMPORT_BATCH_SIZE))
        for index, batch in enumerate(batches, start=1):
            result = write_docs_batch(collection, batch, mode)
            submitted += result['submitted']
            succeeded.extend(result['succeeded'])
            failures.extend(result['failures'])
            failed_row_numbers.update(
                item['row'] for item in result['failures'] if item.get('row') is not None
            )
            processed = (
                total if index == len(batches)
                else total - len(valid_rows) + index * IMPORT_BATCH_SIZE
            )
            with _import_lock:
                progress = session.setdefault('progress', {})
                progress.update({
                    'processed': processed,
                    'submitted': submitted,
                    'failed': len(failed_row_numbers),
                    'batches_done': index,
                    'error_count': len(failures),
                })

        verify = verify_import_docs(collection, succeeded)
        capped, truncated = _cap_import_errors(failures)
        with _import_lock:
            session['failed_row_numbers'] = sorted(failed_row_numbers)
            session['status'] = 'done'
            session.setdefault('progress', {}).update({
                'state': 'done',
                'processed': total,
                'total': total,
                'submitted': submitted,
                'failed': len(failed_row_numbers),
                'batches_done': len(batches),
                'error_count': len(failures),
                'errors': capped,
                'truncated': truncated,
                'verify': verify,
                'finished_at': _now_iso(),
            })
    except Exception as exc:
        traceback.print_exc()
        capped, truncated = _cap_import_errors(failures)
        with _import_lock:
            session['failed_row_numbers'] = sorted(failed_row_numbers)
            session['status'] = 'error'
            session.setdefault('progress', {}).update({
                'state': 'error',
                'error': str(exc),
                'submitted': submitted,
                'failed': len(failed_row_numbers),
                'error_count': len(failures),
                'errors': capped,
                'truncated': truncated,
                'finished_at': _now_iso(),
            })


def _build_retry_doc(row):
    """把一条失败行还原成可再次导入的 {id, vector, fields}。"""
    normalized = row.get('normalized')
    if normalized:
        return {
            'id': normalized['id'],
            'vector': normalized['vector'],
            'fields': normalized['fields'],
        }

    raw_id = row.get('id')
    if isinstance(raw_id, bool) or raw_id is None:
        doc_id = ''
    elif isinstance(raw_id, str):
        doc_id = raw_id
    else:
        doc_id = str(raw_id)

    vector = row.get('vector')
    if not isinstance(vector, list):
        vector = []
    fields = row.get('fields')
    if not isinstance(fields, dict):
        fields = {}
    return {'id': doc_id, 'vector': vector, 'fields': fields}


# ------------------------------------------------------------
#  路由 — 小批量导入
# ------------------------------------------------------------

@app.route('/api/collections/<name>/import/upload', methods=['POST'])
@require_local_request
def upload_import_file(name):
    """
    第一步：上传一次文件，服务端解析后缓存在内存，返回 token。

    dry-run / commit 只带 token，不再重复上传文件。单文件上限 20MB。
    """
    client, err = require_client()
    if err:
        return err

    uploaded = request.files.get('file')
    if uploaded is None or not uploaded.filename:
        return jsonify({'error': '请选择要导入的文件'}), 400

    fmt, fmt_err = detect_import_format(uploaded.filename, request.form.get('format'))
    if fmt_err:
        return jsonify({'error': fmt_err}), 400

    raw = uploaded.read(IMPORT_MAX_BYTES + 1)
    if raw is None:
        return jsonify({'error': '读取上传文件失败'}), 400
    if len(raw) > IMPORT_MAX_BYTES:
        return jsonify({
            'error': f'文件超过 {IMPORT_MAX_BYTES // (1024 * 1024)}MB 上限',
        }), 413

    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return jsonify({'error': '文件不是 UTF-8 编码'}), 400

    try:
        rows, columns = parse_import_text(text, fmt)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if not rows:
        return jsonify({'error': '文件中没有可导入的数据行'}), 400

    try:
        info_resp = client.describe(name)
        ok, info = format_response(info_resp)
        if not ok:
            return jsonify({'error': str(info)}), 400
        dimension = extract_dimension(info)
        schema = extract_fields_schema(info)
        vector_dtype = extract_vector_dtype(info)
    except Exception as exc:
        return jsonify({'error': f'读取集合信息失败：{exc}'}), 400

    token = secrets.token_urlsafe(24)
    session = {
        'token': token,
        'collection': name,
        'filename': uploaded.filename,
        'format': fmt,
        'rows': rows,
        'columns': columns,
        'dimension': dimension,
        'schema': schema,
        'vector_dtype': vector_dtype,
        'created_at': time.time(),
        'status': 'uploaded',
        'progress': None,
        'failed_row_numbers': [],
    }
    with _import_lock:
        _cleanup_import_sessions()
        _import_sessions[token] = session

    preview_rows = build_import_preview(session)
    return jsonify({
        'token': token,
        'collection': name,
        'filename': uploaded.filename,
        'format': fmt,
        'total_rows': len(rows),
        'preview_count': len(preview_rows),
        'preview_limit': IMPORT_PREVIEW_ROWS,
        'columns': columns,
        'rows': preview_rows,
        'dimension': dimension,
        'vector_dtype': vector_dtype,
        'field_schema': schema,
        'batch_size': IMPORT_BATCH_SIZE,
        'modes': list(IMPORT_MODES),
        'expires_in': IMPORT_SESSION_TTL,
    })


@app.route('/api/imports/<token>/dry-run', methods=['POST'])
@require_local_request
def dry_run_import(token):
    """第二步：校验整个文件，返回带行号的错误清单（不写入）。"""
    session = get_import_session(token)
    if session is None:
        return jsonify({'error': '导入会话不存在或已过期，请重新上传文件'}), 404
    if session.get('status') == 'running':
        return jsonify({'error': '导入正在进行中，请等待完成后再校验'}), 409

    valid_rows, errors = validate_import_rows(session)
    if session.get('status') != 'done':
        session['status'] = 'validated'
    capped, truncated = _cap_import_errors(errors)

    return jsonify({
        'token': token,
        'total': len(session['rows']),
        'valid': len(valid_rows),
        'invalid': len(session['rows']) - len(valid_rows),
        'error_count': len(errors),
        'errors': capped,
        'truncated': truncated,
        'batch_size': IMPORT_BATCH_SIZE,
        'batches': (len(valid_rows) + IMPORT_BATCH_SIZE - 1) // IMPORT_BATCH_SIZE,
    })


@app.route('/api/imports/<token>/commit', methods=['POST'])
@require_local_request
def commit_import(token):
    """第三步：校验后后台分批写入；通过 /progress 轮询进度。"""
    session = get_import_session(token)
    if session is None:
        return jsonify({'error': '导入会话不存在或已过期，请重新上传文件'}), 404

    client, err = require_client()
    if err:
        return err

    data = request.get_json(force=True, silent=True) or {}
    mode = (data.get('mode') or 'insert').strip().lower()
    if mode not in IMPORT_MODES:
        return jsonify({'error': f'不支持的写入模式：{mode}（insert / upsert）'}), 400

    with _import_lock:
        if session.get('status') == 'running':
            return jsonify({'error': '导入正在进行中，请勿重复提交'}), 409
        if session.get('committed'):
            return jsonify({'error': '该文件已经提交过；如需重试请重新上传失败行文件'}), 409
        session['status'] = 'running'
        session['committed'] = True
        session['mode'] = mode

    try:
        collection = client.get(session['collection'])
    except Exception as exc:
        with _import_lock:
            session['status'] = 'uploaded'
            session['committed'] = False
        return jsonify({'error': f'获取集合失败：{exc}'}), 400

    try:
        valid_rows, errors = validate_import_rows(session)
    except Exception as exc:
        with _import_lock:
            session['status'] = 'uploaded'
            session['committed'] = False
        return jsonify({'error': f'校验导入数据失败：{exc}'}), 500

    batches = (len(valid_rows) + IMPORT_BATCH_SIZE - 1) // IMPORT_BATCH_SIZE
    validation_failures = [dict(item, stage='validate') for item in errors]
    failed_rows = {item['row'] for item in errors}
    capped, truncated = _cap_import_errors(validation_failures)

    session['progress'] = {
        'state': 'running',
        'total': len(session['rows']),
        'processed': len(session['rows']) - len(valid_rows),
        'valid': len(valid_rows),
        'invalid': len(session['rows']) - len(valid_rows),
        'submitted': 0,
        'failed': len(failed_rows),
        'batches_total': batches,
        'batches_done': 0,
        'batch_size': IMPORT_BATCH_SIZE,
        'mode': mode,
        'error_count': len(validation_failures),
        'errors': capped,
        'truncated': truncated,
        'verify': None,
        'started_at': _now_iso(),
    }

    if not valid_rows:
        session['failed_row_numbers'] = sorted(failed_rows)
        session['status'] = 'done'
        session['progress'].update({
            'state': 'done',
            'processed': len(session['rows']),
            'verify': {'requested': [], 'confirmed': 0, 'missing': [], 'error': None},
            'finished_at': _now_iso(),
        })
        return jsonify({
            'token': token,
            'state': 'done',
            'total': len(session['rows']),
            'valid': 0,
            'invalid': len(session['rows']),
            'batch_size': IMPORT_BATCH_SIZE,
            'batches_total': 0,
            'mode': mode,
            'message': '没有通过校验的行，未写入任何文档',
        }), 200

    thread = threading.Thread(
        target=_run_import_commit,
        args=(session, collection, valid_rows, errors, mode),
        daemon=True,
    )
    thread.start()

    return jsonify({
        'token': token,
        'state': 'running',
        'total': len(session['rows']),
        'valid': len(valid_rows),
        'invalid': len(session['rows']) - len(valid_rows),
        'batch_size': IMPORT_BATCH_SIZE,
        'batches_total': batches,
        'mode': mode,
        'message': '已开始分批写入，请轮询进度',
    }), 202


@app.route('/api/imports/<token>/progress')
def import_progress(token):
    """轮询导入进度与结果（含回读确认与失败明细）。"""
    session = get_import_session(token)
    if session is None:
        return jsonify({'error': '导入会话不存在或已过期'}), 404

    progress = session.get('progress') or {}
    payload = dict(progress)
    payload['token'] = token
    payload['state'] = payload.get('state') or session.get('status') or 'uploaded'
    payload['failed_rows_available'] = bool(session.get('failed_row_numbers'))
    return safe_jsonify(payload)


@app.route('/api/imports/<token>/failed')
def download_import_failed(token):
    """失败行下载为 JSONL，可直接再次上传做重试。"""
    session = get_import_session(token)
    if session is None:
        return jsonify({'error': '导入会话不存在或已过期'}), 404
    if session.get('status') == 'running':
        return jsonify({'error': '导入尚未完成，失败行还未确定'}), 409

    row_numbers = session.get('failed_row_numbers') or []
    if not row_numbers:
        return jsonify({'error': '本次导入没有失败行'}), 404

    rows_by_number = {row['row']: row for row in session['rows']}
    lines = []
    for row_no in row_numbers:
        row = rows_by_number.get(row_no)
        if row is None:
            continue
        lines.append(json.dumps(_build_retry_doc(row), ensure_ascii=False))

    payload = ('\n'.join(lines) + ('\n' if lines else '')).encode('utf-8')
    safe_collection = re.sub(r'[^A-Za-z0-9._-]', '_', session['collection'])
    filename = f'{safe_collection}-failed-{token[:8]}.jsonl'
    return send_file(
        io.BytesIO(payload),
        mimetype='application/x-ndjson',
        as_attachment=True,
        download_name=filename,
    )


# ------------------------------------------------------------
#  删除备份：写入 / 列表 / 恢复
# ------------------------------------------------------------

def get_backups_dir():
    """备份目录固定在配置目录下的 backups/。"""
    return os.path.join(get_config_dir(), BACKUP_DIR_NAME)


def _safe_filename_part(value):
    cleaned = re.sub(r'[^A-Za-z0-9._-]', '_', str(value or ''))
    return cleaned[:64] or 'collection'


def _canonical_backup_doc(doc):
    """备份/恢复用的最小完整结构：id + vector + fields。"""
    fields = doc.get('fields')
    return {
        'id': str(doc.get('id')),
        'vector': doc.get('vector'),
        'fields': fields if isinstance(fields, dict) else {},
    }


def _backup_meta_path(path):
    return path[:-len(BACKUP_SUFFIX)] + '.json'


def write_delete_backup(collection_name, docs):
    """把待删除文档写入 backups/，返回备份元信息（文件名/集合/条数/时间）。"""
    directory = get_backups_dir()
    os.makedirs(directory, exist_ok=True)

    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    filename = (
        f'{BACKUP_PREFIX}{_safe_filename_part(collection_name)}-{stamp}-'
        f'{secrets.token_hex(3)}{BACKUP_SUFFIX}'
    )
    path = os.path.join(directory, filename)

    lines = [json.dumps(doc, ensure_ascii=False) for doc in docs]

    fd, tmp_path = tempfile.mkstemp(prefix='.dvm-backup-', suffix='.tmp', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write('\n'.join(lines) + ('\n' if lines else ''))
        restrict_file_permissions(tmp_path)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise

    meta = {
        'filename': filename,
        'collection': collection_name,
        'count': len(docs),
        'created_at': _now_iso(),
    }
    write_json_config(_backup_meta_path(path), meta)
    return meta


def _count_backup_lines(path):
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            return sum(1 for line in handle if line.strip())
    except OSError:
        return None


def _read_backup_meta(path):
    try:
        with open(_backup_meta_path(path), 'r', encoding='utf-8') as handle:
            meta = json.load(handle)
            return meta if isinstance(meta, dict) else {}
    except (OSError, ValueError):
        return {}


def list_delete_backups(collection_name=None):
    """列出本机备份，按文件修改时间倒序。"""
    directory = get_backups_dir()
    if not os.path.isdir(directory):
        return []

    items = []
    for name in os.listdir(directory):
        if not name.startswith(BACKUP_PREFIX) or not name.endswith(BACKUP_SUFFIX):
            continue
        path = os.path.join(directory, name)
        if not os.path.isfile(path):
            continue

        meta = _read_backup_meta(path)
        collection = meta.get('collection')
        if not isinstance(collection, str) or not collection:
            collection = None
        if collection_name and collection != collection_name:
            continue

        count = meta.get('count')
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            count = _count_backup_lines(path)

        created_at = meta.get('created_at')
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = None
        if (not isinstance(created_at, str) or not created_at) and mtime is not None:
            created_at = datetime.fromtimestamp(
                mtime
            ).astimezone().isoformat(timespec='seconds')

        try:
            size = os.path.getsize(path)
        except OSError:
            # 单个文件 stat 失败不能拖垮整个列表/配置页：大小按未知处理
            size = None
        items.append({
            'filename': name,
            'collection': collection,
            'count': count,
            'created_at': created_at if isinstance(created_at, str) and created_at else None,
            'size': size,
            '_mtime': mtime if mtime is not None else 0,
        })

    items.sort(key=lambda item: item['_mtime'], reverse=True)
    for item in items:
        item.pop('_mtime', None)
    return items


def summarize_delete_backups(items):
    """
    备份汇总：只累计已知大小的 .jsonl 本体（list_delete_backups 已排除 .json 元信息），
    大小未知的文件单独计数，不能按 0 或猜测值计入总大小。
    """
    items = items or []
    total_size = 0
    unknown_size_count = 0
    latest_created_at = None
    for item in items:
        size = item.get('size')
        if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
            total_size += size
        else:
            unknown_size_count += 1
        if item.get('created_at') and (
            latest_created_at is None or item.get('created_at') > latest_created_at
        ):
            latest_created_at = item.get('created_at')
    return {
        'count': len(items),
        'total_size': total_size,
        'unknown_size_count': unknown_size_count,
        'latest_created_at': latest_created_at,
    }


# ------------------------------------------------------------
#  配置可见性：只读元信息 / 打开目录
# ------------------------------------------------------------

def _file_metadata(path):
    """读取单个配置文件的只读元信息；不存在或 stat 失败时不读取内容。"""
    exists = os.path.isfile(path)
    readable = bool(exists and os.access(path, os.R_OK))
    size = None
    modified_at = None
    if exists:
        try:
            stat = os.stat(path)
            size = stat.st_size
            modified_at = datetime.fromtimestamp(
                stat.st_mtime
            ).astimezone().isoformat(timespec='seconds')
        except OSError:
            size = None
            modified_at = None
    return {
        'name': os.path.basename(path),
        'path': path,
        'exists': bool(exists),
        'readable': readable,
        'size': size,
        'modified_at': modified_at,
    }


def build_config_info():
    """
    汇总设置页所需的全部只读信息。
    路径来源复用 describe_config_dir()，备份汇总复用 list_delete_backups()，
    不在这里重新拼路径或复制优先级判断，也不读取任何配置文件内容。
    """
    directory, source = describe_config_dir()
    base_dir = get_base_dir()
    env_value = (os.environ.get(CONFIG_DIR_ENV) or '').strip()
    env_set = bool(env_value)
    portable_path = os.path.join(base_dir, PORTABLE_FLAG_NAME)
    portable_exists = os.path.isfile(portable_path)
    portable_effective = source == 'portable'
    shadowed_by = None
    if portable_exists and not portable_effective:
        if source == 'env':
            shadowed_by = 'env'
        elif source == 'override':
            shadowed_by = 'override'

    directory_exists = os.path.isdir(directory)
    writable = bool(directory_exists and os.access(directory, os.W_OK))
    backups_dir = get_backups_dir()
    backups = list_delete_backups()

    migration = {
        'checked': bool(MIGRATION_STATE.get('checked')),
        'at': MIGRATION_STATE.get('at'),
        'legacy_dir': MIGRATION_STATE.get('legacy_dir'),
        'target_dir': MIGRATION_STATE.get('target_dir'),
        'portable_skipped': bool(MIGRATION_STATE.get('portable_skipped')),
        'items': [dict(item) for item in (MIGRATION_STATE.get('items') or [])],
        'error': MIGRATION_STATE.get('error'),
    }

    return {
        'directory': directory,
        'source': source,
        'source_label': CONFIG_SOURCE_LABELS.get(source, '来源未知'),
        'platform': platform.system(),
        'app_root': base_dir,
        'override': bool(CONFIG_DIR_OVERRIDE),
        'env': {
            'name': CONFIG_DIR_ENV,
            'set': env_set,
            'value': env_value or None,
        },
        'portable': {
            'flag_name': PORTABLE_FLAG_NAME,
            'path': portable_path,
            'exists': portable_exists,
            'effective': portable_effective,
            'shadowed_by': shadowed_by,
        },
        'directory_exists': directory_exists,
        'writable': writable,
        'files': [_file_metadata(os.path.join(directory, name)) for name in CONFIG_FILE_NAMES],
        'backups': {
            'directory': backups_dir,
            'exists': os.path.isdir(backups_dir),
            **summarize_delete_backups(backups),
        },
        'migration': migration,
    }


@app.route('/api/config/info')
def config_info_route():
    """设置 → 数据与配置：配置目录、文件元信息、便携模式、迁移结果与备份汇总。"""
    try:
        return safe_jsonify(build_config_info())
    except Exception as exc:  # noqa: BLE001 - 汇总整体失败时返回可读错误
        traceback.print_exc()
        return jsonify({'error': f'读取配置信息失败：{exc}'}), 500


OPEN_DIR_TARGETS = ('config', 'backups', 'app')


def resolve_open_dir_target(target):
    """把枚举目标解析为服务端路径（不接受客户端传入路径）。"""
    if target == 'config':
        return get_config_dir()
    if target == 'backups':
        return get_backups_dir()
    if target == 'app':
        return get_base_dir()
    raise ValueError(target)


def _launch_directory(path):
    """用系统文件管理器打开目录；不用 shell=True，路径完全由服务端解析。"""
    system = platform.system()
    if system == 'Windows':
        os.startfile(path)  # type: ignore[attr-defined]
        return
    command = ['open', path] if system == 'Darwin' else ['xdg-open', path]
    subprocess.run(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=10,
    )


@app.route('/api/config/open_dir', methods=['POST'])
@require_local_request
def open_config_dir_route():
    """在系统文件管理器中打开配置目录 / 备份目录 / 应用目录。"""
    data = request.get_json(silent=True) or {}
    target = data.get('target') or 'config'
    if target not in OPEN_DIR_TARGETS:
        return jsonify({'error': f'不支持的目录类型：{target}'}), 400

    directory = resolve_open_dir_target(target)
    if target in ('config', 'backups') and not os.path.isdir(directory):
        return jsonify({
            'error': f'目录不存在：{directory}，请先完成一次保存或删除操作',
        }), 400

    try:
        _launch_directory(directory)
    except Exception as exc:  # noqa: BLE001 - 启动器缺失/失败都回传真实路径
        return jsonify({
            'error': f'无法打开目录：{exc}；请手动打开 {directory}',
        }), 500

    return jsonify({'ok': True, 'target': target, 'directory': directory})


def _resolve_backup_file(filename):
    """校验备份文件名，拒绝路径穿越，返回绝对路径。"""
    name = os.path.basename(filename or '')
    if name != filename or not name.startswith(BACKUP_PREFIX) or not name.endswith(BACKUP_SUFFIX):
        raise ValueError('备份文件名不合法')
    directory = os.path.realpath(get_backups_dir())
    path = os.path.realpath(os.path.join(directory, name))
    if os.path.dirname(path) != directory or not os.path.isfile(path):
        raise ValueError('备份文件不存在')
    return path


def load_backup_docs(path):
    """读取备份 JSONL，返回 (docs, parse_failures)。"""
    docs, failures = [], []
    with open(path, 'r', encoding='utf-8') as handle:
        for line_no, raw in enumerate(handle, start=1):
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw)
            except ValueError as exc:
                failures.append({
                    'row': line_no, 'id': None, 'stage': 'backup',
                    'code': 'parse_error', 'message': f'JSON 解析失败：{exc}',
                })
                continue
            if not isinstance(obj, dict):
                failures.append({
                    'row': line_no, 'id': None, 'stage': 'backup',
                    'code': 'parse_error', 'message': '每行必须是 JSON 对象',
                })
                continue

            doc_id, id_err = _normalize_import_id(obj.get('id'))
            vector = obj.get('vector')
            fields = obj.get('fields')
            if id_err:
                failures.append({
                    'row': line_no, 'id': None, 'stage': 'backup',
                    'code': 'id_invalid', 'message': id_err,
                })
                continue
            if not isinstance(vector, list) or not vector:
                failures.append({
                    'row': line_no, 'id': doc_id, 'stage': 'backup',
                    'code': 'vector_invalid', 'message': '备份中的向量缺失或不是数组',
                })
                continue
            if not isinstance(fields, dict):
                failures.append({
                    'row': line_no, 'id': doc_id, 'stage': 'backup',
                    'code': 'fields_invalid', 'message': '备份中的 fields 不是对象',
                })
                continue

            docs.append({
                'row': line_no, 'id': doc_id, 'vector': vector, 'fields': fields,
            })
    return docs, failures


# 恢复备份的 ID 冲突策略：fail = 冲突即中止（默认），skip = 只写不存在的，upsert = 覆盖
RESTORE_CONFLICT_POLICIES = ('fail', 'skip', 'upsert')


def plan_restore(docs, existing_ids, dimension, on_conflict='fail'):
    """
    纯函数：算出恢复计划，不写集合、不访问网络。

    docs: 备份文档列表（id / vector / fields）
    existing_ids: 目标集合中已存在的文档 ID
    dimension: 目标集合向量维度；None 表示无法确定，此时跳过维度校验
    on_conflict: 'fail' | 'skip' | 'upsert'

    返回 {'insert', 'skip', 'conflict', 'dimension_mismatch'}：
      insert:             本次会写入的文档数（upsert 含覆盖项）
      skip:               因已存在而跳过的文档数（仅 skip 策略会 > 0）
      conflict:           与既有文档 ID 冲突的文档数（与策略无关）
      dimension_mismatch: 向量长度与集合维度不一致、无法写入的文档数
    """
    policy = on_conflict if on_conflict in RESTORE_CONFLICT_POLICIES else 'fail'
    existing = {str(item) for item in (existing_ids or [])}
    target_dim = normalize_dimension(dimension)
    plan = {'insert': 0, 'skip': 0, 'conflict': 0, 'dimension_mismatch': 0}

    for doc in docs or []:
        if not isinstance(doc, dict):
            continue
        vector = doc.get('vector')
        if target_dim is not None and (
            not isinstance(vector, list) or len(vector) != target_dim
        ):
            plan['dimension_mismatch'] += 1
            continue
        if str(doc.get('id')) in existing:
            plan['conflict'] += 1
            if policy == 'skip':
                plan['skip'] += 1
                continue
            if policy != 'upsert':
                # fail 策略下冲突项不会写入，insert 只统计真正可写的文档
                continue
        plan['insert'] += 1

    return plan


@app.route('/api/backups')
def list_backups_route():
    """列出本机删除备份（可按 collection 过滤）。"""
    collection = (request.args.get('collection') or '').strip() or None
    items = list_delete_backups(collection)
    return safe_jsonify({
        'backups': items,
        'directory': get_backups_dir(),
        'batch_size': IMPORT_BATCH_SIZE,
        'summary': summarize_delete_backups(items),
    })


@app.route('/api/backups/<path:filename>', methods=['DELETE'])
@require_local_request
def delete_backup_route(filename):
    """
    删除单条本机备份（立即永久删除，不提供批量/回收站）。
    主文件 .jsonl 删除成功后，同名 .json 元信息存在则一并删除。
    """
    try:
        path = _resolve_backup_file(filename)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    try:
        freed_bytes = os.path.getsize(path)
    except OSError:
        freed_bytes = None

    meta_path = _backup_meta_path(path)
    meta_exists = os.path.isfile(meta_path)
    try:
        os.remove(path)
    except OSError as exc:
        return jsonify({'error': f'删除备份失败：{exc}'}), 500

    meta_removed = True
    if meta_exists:
        try:
            os.remove(meta_path)
        except OSError:
            meta_removed = False

    summary = summarize_delete_backups(list_delete_backups())
    return safe_jsonify({
        'deleted': os.path.basename(path),
        'freed_bytes': freed_bytes,
        'remaining': summary['count'],
        'total_size': summary['total_size'],
        'meta_removed': meta_removed,
    })


@app.route('/api/backups/<path:filename>/restore', methods=['POST'])
@require_local_request
def restore_backup(filename):
    """
    把备份文件按原样重新插入（复用导入的分批写入逻辑）。

    dry_run=true 时只返回恢复计划（不写集合，也不因冲突/维度不符报错）；
    on_conflict 决定实际写入时的 ID 冲突策略：
      fail（默认）: 写入前发现冲突即中止，不会出现"部分写入后才发现冲突"
      skip:         只写集合里不存在的 ID
      upsert:       覆盖已存在的 ID
    向量维度不一致一律在写入前拒绝。
    """
    client, err = require_client()
    if err:
        return err

    try:
        path = _resolve_backup_file(filename)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    data = request.get_json(force=True, silent=True) or {}
    meta = _read_backup_meta(path)

    on_conflict = data.get('on_conflict') or 'fail'
    if on_conflict not in RESTORE_CONFLICT_POLICIES:
        return jsonify({
            'error': (
                f'不支持的冲突策略：{on_conflict}；'
                f'可选 {" / ".join(RESTORE_CONFLICT_POLICIES)}'
            ),
        }), 400
    dry_run = data.get('dry_run') is True

    # 安全项：备份只能恢复到它自己所属的集合，避免把 A 集合的文档写进 B 集合
    meta_collection = meta.get('collection')
    meta_collection = meta_collection.strip() if isinstance(meta_collection, str) else ''
    requested = data.get('collection')
    requested = requested.strip() if isinstance(requested, str) else ''
    if requested and meta_collection and requested != meta_collection:
        return jsonify({
            'error': (
                f'目标集合与备份元信息不一致：备份属于 {meta_collection}，'
                f'请求恢复到 {requested}'
            ),
        }), 400

    collection_name = requested or meta_collection
    if not collection_name:
        return jsonify({'error': '无法确定要恢复到的集合'}), 400

    try:
        describe_resp = client.describe(collection_name)
        ok, info = format_response(describe_resp)
        if not ok:
            return jsonify({'error': str(info)}), 400
    except Exception as exc:
        return jsonify({'error': f'读取集合信息失败：{exc}'}), 400

    # 维度无法确定时（旧集合信息缺字段）跳过维度校验，不假装通过
    dimension = extract_dimension(info, default=None)

    try:
        docs, parse_failures = load_backup_docs(path)
    except OSError as exc:
        return jsonify({'error': f'读取备份文件失败：{exc}'}), 400

    if not docs and not parse_failures:
        return jsonify({'error': '备份文件没有可恢复的文档'}), 400

    try:
        collection = client.get(collection_name)
        # 备份可能很大：按导入批次大小分批回读已存在的 ID，避免单次 fetch 超限
        found = []
        ids = [doc['id'] for doc in docs]
        for chunk in _chunked(ids, IMPORT_BATCH_SIZE):
            chunk_found, _ = fetch_docs_by_ids(collection, chunk, include_vector=False)
            found.extend(chunk_found)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({'error': f'读取集合现有文档失败：{exc}'}), 500

    existing_ids = {
        str(item.get('id')) for item in found if isinstance(item, dict)
    }
    plan = plan_restore(docs, existing_ids, dimension, on_conflict)
    payload = {
        'collection': collection_name,
        'total': len(docs) + len(parse_failures),
        'dimension': dimension,
        'on_conflict': on_conflict,
        'plan': plan,
        'parse_failures': len(parse_failures),
        'backup': meta or {'filename': filename},
    }

    # 预检：只回计数，不写集合；维度不符也在这里如实报出
    if dry_run:
        return jsonify({
            **payload,
            'dry_run': True,
            'message': (
                f'预检完成：将插入 {plan["insert"]} 条，'
                f'已存在 {plan["conflict"]} 条，'
                f'维度不符 {plan["dimension_mismatch"]} 条'
            ),
        })

    # 维度不符：写入前就报出来，任何策略都不写
    if plan['dimension_mismatch']:
        return jsonify({
            **payload,
            'error': (
                f'{plan["dimension_mismatch"]} 条备份向量维度与集合 {collection_name}'
                f'（{dimension} 维）不一致，已中止，未写入任何文档'
            ),
        }), 400

    # 默认策略：冲突即中止，保证不会写了一半才发现重复 ID
    if on_conflict == 'fail' and plan['conflict']:
        return jsonify({
            **payload,
            'error': (
                f'{plan["conflict"]} 条文档 ID 已存在于集合 {collection_name}，'
                '已中止，未写入任何文档；可改为跳过已存在或覆盖后重试'
            ),
        }), 409

    if on_conflict == 'skip':
        write_docs = [doc for doc in docs if doc['id'] not in existing_ids]
        mode = 'insert'
    elif on_conflict == 'upsert':
        write_docs = list(docs)
        mode = 'upsert'
    else:
        write_docs = list(docs)
        mode = 'insert'

    if not write_docs:
        return jsonify({
            **payload,
            'dry_run': False,
            'message': f'没有需要写入的文档：{plan["skip"]} 条已存在，已全部跳过',
            'submitted': 0,
            'failed': 0,
            'skipped': plan['skip'],
            'batches': 0,
            'batch_size': IMPORT_BATCH_SIZE,
            'errors': [],
            'truncated': False,
        })

    try:
        result = write_docs_in_batches(collection, write_docs, mode=mode)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({'error': f'恢复写入失败：{exc}'}), 500

    failures = parse_failures + result['failures']
    capped, truncated = _cap_import_errors(failures)
    failed_rows = {item['row'] for item in failures}

    return jsonify({
        **payload,
        'dry_run': False,
        'message': (
            f'恢复完成：提交 {result["submitted"]} 条，'
            f'失败 {len(failed_rows)} 条'
        ),
        'submitted': result['submitted'],
        'failed': len(failed_rows),
        'skipped': plan['skip'],
        'batches': result['batches'],
        'batch_size': IMPORT_BATCH_SIZE,
        'errors': capped,
        'truncated': truncated,
    })


# ============================================================
#  路由 — 按 ID 精确取回 / 导出当前视图
# ============================================================

@app.route('/api/collections/<name>/docs/by_ids', methods=['POST'])
@require_local_request
def fetch_docs_by_ids_route(name):
    """
    按 ID 精确取回单条/少量文档。

    请求体: {"ids": ["id1", "id2"], "include_vector": true}
    响应: found 为按请求顺序命中的文档，not_found 为明确未命中的 ID。
    未命中不会伪装成空文档，调用方可区分"不存在"与"存在但字段为空"。
    """
    client, err = require_client()
    if err:
        return err

    data = request.get_json(force=True, silent=True) or {}
    ids, ids_err = normalize_doc_ids(data.get('ids'))
    if ids_err:
        return jsonify({'error': ids_err}), 400

    include_vector = bool(data.get('include_vector', True))
    try:
        collection = client.get(name)
        found, not_found = fetch_docs_by_ids(collection, ids, include_vector=include_vector)
    except RuntimeError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

    payload = build_sample_meta(
        name, len(ids), None,
        sampled=False, method='fetch_by_id', seed=None
    )
    payload.update({
        'requested': ids,
        'found': found,
        'not_found': not_found,
        'count': len(found),
        'include_vector': include_vector,
    })
    return safe_jsonify(payload)


@app.route('/api/collections/<name>/docs/export', methods=['POST'])
@require_local_request
def export_docs(name):
    """
    导出当前视图（文档页或搜索结果）为 zip：
    docs.jsonl + meta.json。

    数据由前端把"当前看到的这一批 docs"原样回传，服务端只做打包，
    不会重新采样，因此导出内容与页面展示严格一致。
    """
    data = request.get_json(force=True, silent=True) or {}
    docs = data.get('docs')
    if docs is None:
        return jsonify({'error': '缺少 docs 数据'}), 400

    include_vector = bool(data.get('include_vector', False))
    fmt = (data.get('format') or 'jsonl').strip().lower()
    meta = data.get('meta')
    # source 由前端在导出请求顶层传入（documents / search）；合并进 manifest 的 meta
    if isinstance(meta, dict):
        meta = dict(meta)
        if data.get('source') is not None:
            meta['source'] = data.get('source')
    try:
        buffer, filename, manifest = build_export_bundle(
            docs,
            meta,
            include_vector=include_vector,
            fmt=fmt,
            collection_name=name,
            query=data.get('query'),
            snippet=data.get('snippet'),
        )
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

    return send_file(
        buffer,
        mimetype='application/zip',
        as_attachment=True,
        download_name=filename,
    )


# ============================================================
#  路由 — 向量搜索
# ============================================================

@app.route('/api/collections/<name>/query', methods=['POST'])
@require_local_request
def query_collection(name):
    """向量搜索 — 按 vector 或 id 检索（精确 TopK，不使用随机采样）"""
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

    # 精确检索没有采样，也不接受 seed 参与复现：
    # 请求里传了也忽略，响应固定 seed=None / sampled=False / method='exact_query'。
    if not vector and not doc_id:
        return jsonify({'error': '请提供 vector 或 id 参数'}), 400

    if filter_cond:
        filter_err = validate_filter_expression(filter_cond)
        if filter_err:
            return jsonify({'error': filter_err}), 400

    try:
        info_resp = client.describe(name)
        ok, info = format_response(info_resp)
        if not ok:
            return jsonify({'error': info}), 400
        metric = extract_collection_metric(info)
        semantics = describe_metric_semantics(metric)

        collection = client.get(name)

        topk_value = int(topk)
        kwargs = {'topk': topk_value, 'include_vector': include_vector}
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
            payload = build_sample_meta(
                name, topk_value, filter_cond,
                sampled=False, method='exact_query', seed=None
            )
            payload.update({
                'results': result_list,
                'metric': metric,
                'score_semantics': semantics,
            })
            return safe_jsonify(payload)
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
    """获取向量 2D PCA 投影用于可视化（与 /docs 共用采样上下文）"""
    if not NUMPY_AVAILABLE:
        return jsonify({'error': 'numpy 未安装，无法进行 PCA 降维'}), 500

    client, err = require_client()
    if err:
        return err

    # 与文档列表共用 SAMPLE_TOPK_LIMIT / clamp_sample_topk 规则
    topk = clamp_sample_topk(request.args.get('topk', 200, type=int), default=200, minimum=2)
    filter_cond = (request.args.get('filter') or '').strip()
    if filter_cond:
        filter_err = validate_filter_expression(filter_cond)
        if filter_err:
            return jsonify({'error': filter_err}), 400

    seed, seed_err = parse_sample_seed(request.args.get('seed'))
    if seed_err:
        return jsonify({'error': seed_err}), 400

    try:
        # 获取集合维度
        info_resp = client.describe(name)
        ok, info = format_response(info_resp)
        if not ok:
            return jsonify({'error': info}), 400

        # 从集合详情提取真实维度（支持 protobuf/dict）
        dimension = extract_dimension(info)

        # 查询文档（含向量）：中心向量由 seed 确定性生成
        collection = client.get(name)
        random_vector = build_sample_vector(dimension, seed)
        query_kwargs = {'topk': topk, 'include_vector': True}
        if filter_cond:
            query_kwargs['filter'] = filter_cond
        resp = collection.query(vector=random_vector, **query_kwargs)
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

        payload = build_sample_meta(
            name, topk, filter_cond,
            sampled=True, method='random_vector_topk', seed=seed
        )

        # 空态也是一次成功的采样结果：返回 200 + 结构化 empty_reason，
        # 让前端展示可重放的空态，而不是"可视化失败"。
        if not docs:
            payload.update({
                'points': [],
                'explained_variance': [0.0, 0.0],
                'total_docs': 0,
                'sample_count': 0,
                'vector_count': 0,
                'dimension': dimension,
                'empty_reason': classify_docs_empty_reason(collection, filter_cond, 0),
            })
            return safe_jsonify(payload)

        if len(vectors) < 2:
            payload.update({
                'points': [],
                'explained_variance': [0.0, 0.0],
                'total_docs': len(vectors),
                'sample_count': len(docs),
                'vector_count': len(vectors),
                'dimension': dimension,
                'empty_reason': 'insufficient_vectors',
            })
            return safe_jsonify(payload)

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

        payload.update({
            'points': points,
            'explained_variance': explained_var,
            'total_docs': len(vectors),
            'sample_count': len(docs),
            'vector_count': len(vectors),
            'dimension': dimension,
            'empty_reason': None,
        })
        return safe_jsonify(payload)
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
    """返回当前应用版本号与代码片段使用的 DashVector SDK 版本"""
    return jsonify({'version': APP_VERSION, 'sdk_version': DASHVECTOR_SDK_VERSION})


@app.route('/api/check_update')
def check_update():
    """
    检查 GitHub Releases 上的最新正式版。
    成功时在原有字段上补充 update_source / manual_download_url / checked_at；
    失败时返回结构化错误码，前端据此区分网络、限流、404、上游 5xx 等。
    """
    checked_at = _now_iso()
    if not GITHUB_REPO or '/' not in GITHUB_REPO:
        manual_url = _update_manual_download_url()
        message = _update_error_message('invalid_source', manual_url)
        _record_update_check(False, 'invalid_source', message, None)
        return jsonify({
            'error': message,
            'error_code': 'invalid_source',
            'retryable': False,
            'current_version': APP_VERSION,
            'update_source': update_source_label(),
            'manual_download_url': manual_url,
            'checked_at': checked_at,
        }), 500

    try:
        data = fetch_latest_release()
        latest_version = _normalize_tag(data.get('tag_name') or '').lstrip('vV')
    except Exception as e:
        code = _classify_update_error(e)
        manual_url = _update_manual_download_url()
        message = _update_error_message(code, manual_url, e)
        http_status = _update_http_status(e)
        update_logger.error('检查更新失败（%s）：%s', code, e)
        _record_update_check(False, code, str(e), http_status)
        return jsonify({
            'error': message,
            'error_code': code,
            'retryable': bool(UPDATE_ERROR_RETRYABLE.get(code)),
            'current_version': APP_VERSION,
            'update_source': update_source_label(),
            'manual_download_url': manual_url,
            'checked_at': checked_at,
        }), 502

    can_auto = can_auto_update()
    _record_update_check(True, None, None, None)
    return jsonify({
        'current_version': APP_VERSION,
        'latest_version': latest_version,
        'has_update': parse_version(latest_version) > parse_version(APP_VERSION),
        'release_url': data.get('html_url'),
        'release_notes': data.get('body') or '',
        'published_at': data.get('published_at'),
        'can_auto_update': can_auto,
        # 自动更新不可用的原因（macos_manual / readonly_dir / source_run 等）；
        # 可用时为 None，前端据此选择"立即更新 / 手动下载"等引导
        'auto_update_reason': (None if can_auto
                               else (auto_update_block_reason() or 'unsupported_platform')),
        # 安装包字节数（atom 回退或缺少资产时为 0，前端据此展示体积提示）
        'asset_size': _release_asset_size(data),
        'update_source': update_source_label(),
        'manual_download_url': _update_manual_download_url(data),
        'checked_at': checked_at,
    })


@app.route('/api/diagnostics')
def diagnostics():
    """
    只读诊断信息（脱敏白名单）：用于反馈更新问题。
    不返回 API Key、Endpoint、连接名、集合名、配置目录路径、文档内容、请求头或 Cookie。
    """
    last_check = get_last_update_check()
    source = describe_config_dir()[1]
    can_auto = can_auto_update()
    return jsonify({
        'app_version': APP_VERSION,
        'platform': {
            'system': platform.system(),
            'release': platform.release(),
            'machine': platform.machine(),
        },
        'frozen': bool(getattr(sys, 'frozen', False)),
        'update': {
            'source': update_source_label(),
            'can_auto_update': can_auto,
            'auto_update_reason': None if can_auto else (
                auto_update_block_reason() or 'unsupported_platform'),
            'last_check': last_check,
        },
        'config': {'source': source},
        'server': {'port': 8899},
    })


@app.route('/api/download_update', methods=['POST'])
@require_local_request
def download_update():
    """后台线程下载最新版安装包（仅 Windows 打包模式），进度经 /api/download_progress 查询"""
    if not can_auto_update():
        return jsonify({'error': '当前环境不支持自动更新（需 Windows 打包模式且目录可写）'}), 400
    with _update_lock:
        if UpdateState.status in ('downloading', 'applying'):
            return jsonify({'ok': True})     # 已在下载/安装中，直接返回
        UpdateState.status = 'downloading'
        UpdateState.progress = 0
        UpdateState.downloaded_bytes = 0
        UpdateState.total_bytes = 0
        UpdateState.error = None
        UpdateState.error_code = None
        UpdateState.retryable = None
        UpdateState.version = None
        UpdateState.sha256 = None
        UpdateState.size = 0
    threading.Thread(target=_download_update_worker, daemon=True).start()
    return jsonify({'ok': True})


@app.route('/api/download_progress')
def download_progress():
    """查询更新包下载进度（progress=-1 时总大小未知，但仍提供已下载字节数）"""
    return jsonify({
        'status': UpdateState.status,
        'progress': UpdateState.progress,
        'downloaded_bytes': UpdateState.downloaded_bytes,
        'total_bytes': UpdateState.total_bytes,
        'error': UpdateState.error,
        'error_code': UpdateState.error_code,
        'retryable': UpdateState.retryable,
    })


@app.route('/api/apply_update', methods=['POST'])
@require_local_request
def apply_update():
    """
    用已下载并通过校验的新版本替换当前 exe 并重启。
    Windows 允许重命名运行中的 exe（不允许覆盖），因此走三步交换：
    当前 exe -> .old；.new -> 当前 exe；拉起新进程后退出旧进程。
    任何一步失败都必须把 .old 还原，避免安装目录里没有可执行文件。
    """
    if not _is_frozen_windows():
        return jsonify({'error': '当前环境不支持自动更新'}), 400

    with _update_lock:
        if UpdateState.status != 'downloaded':
            return jsonify({'error': '当前没有已下载完成的更新包，请先下载'}), 400
        UpdateState.status = 'applying'
        UpdateState.error = None
        target_version = UpdateState.version
        expect_sha256 = UpdateState.sha256
        expect_size = UpdateState.size

    exe = _current_exe_path()
    new_exe = exe + '.new'
    old_exe = exe + '.old'

    # 安装前复验，防止下载完成后文件被替换（TOCTOU）
    try:
        _verify_update_file(new_exe, expect_sha256, expect_size)
    except UpdateError as e:
        _remove_file(new_exe)
        _set_update_state(status='error', error=str(e),
                          error_code='checksum', retryable=False)
        return jsonify({'error': str(e), 'error_code': 'checksum'}), 400

    try:
        _remove_file(old_exe)
        try:
            os.rename(exe, old_exe)      # 运行中的 exe 可重命名
        except OSError as exc:
            raise UpdateError(f'第 1 步重命名失败（{exe} -> {old_exe}）：{exc}') from exc
        try:
            os.rename(new_exe, exe)
        except OSError as exc:
            try:
                os.rename(old_exe, exe)  # 回滚，保证 exe 始终存在
            except OSError as rollback_exc:
                update_logger.error('更新回滚失败：请手动把 %s 改名为 %s', old_exe, exe)
                raise UpdateError(
                    f'第 2 步重命名失败（{new_exe} -> {exe}），回滚也失败（{rollback_exc}），'
                    f'请手动把 {old_exe} 改名为 {exe}。原始错误：{exc}') from exc
            raise UpdateError(
                f'第 2 步重命名失败（{new_exe} -> {exe}），已回滚到旧版本：{exc}') from exc
    except UpdateError as exc:
        update_logger.error('替换安装包失败：%s', exc)
        _set_update_state(status='error', error=str(exc),
                          error_code='readonly_dir', retryable=False)
        return jsonify({'error': f'替换安装包失败：{exc}', 'error_code': 'readonly_dir'}), 500

    _schedule_restart(exe)
    return jsonify({'ok': True, 'version': target_version})


@app.route('/api/open_url', methods=['POST'])
@require_local_request
def open_url():
    """用系统默认浏览器打开项目仓库链接（pywebview 窗口内 JS 无法可靠跳转）"""
    data = request.get_json(silent=True) or {}
    url = str(data.get('url') or '').strip()
    # 只允许项目仓库地址，避免被当成通用"打开任意链接"的入口
    allowed_prefix = f'https://github.com/{GITHUB_REPO}'.lower()
    normalized = url.lower()
    if not (normalized == allowed_prefix or normalized.startswith(allowed_prefix + '/')):
        return jsonify({'error': '仅允许打开项目仓库链接'}), 400
    webbrowser.open(url)
    return jsonify({'ok': True})


# ============================================================
# 启动 - pywebview 原生窗口
# ============================================================

def wait_for_port_free(port=8899, timeout=15):
    """
    等待 8899 端口空闲：更新重启时旧进程可能尚未完全退出。
    用"能否连上"判断占用（Windows 下 SO_REUSEADDR 允许绑定已占用端口，不能作为判据）。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=0.5):
                time.sleep(0.5)      # 仍有服务在监听，继续等
        except OSError:
            return True
    return False


def start_flask():
    """初始化配置存储后在后台线程启动 Flask 服务"""
    init_config_storage()
    if '--update-restart' in sys.argv:
        wait_for_port_free()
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
    record_migration_state()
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


def run_smoke_test():
    """
    打包产物冒烟：不创建窗口、不调用 webview.start()，
    用临时配置目录与随机端口起 Flask，依次检查健康接口、首页与本地 Chart.js。
    """
    global CONFIG_DIR_OVERRIDE
    from werkzeug.serving import make_server

    checks = []
    server = None
    temp_dir = tempfile.mkdtemp(prefix='dvm-smoke-')
    CONFIG_DIR_OVERRIDE = temp_dir
    try:
        init_config_storage()
        server = make_server('127.0.0.1', 0, app)
        port = server.server_port
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def fetch(path):
            with urllib.request.urlopen(
                    f'http://127.0.0.1:{port}{path}', timeout=10) as resp:
                return resp.status, resp.read()

        status, body = fetch('/api/health')
        health = json.loads(body.decode('utf-8'))
        checks.append({'name': '/api/health', 'status': status, 'ok': status == 200 and health.get('status') == 'ok'})
        status, _ = fetch('/')
        checks.append({'name': '/', 'status': status, 'ok': status == 200})
        status, body = fetch('/static/vendor/chart.umd.min.js')
        checks.append({
            'name': '/static/vendor/chart.umd.min.js',
            'status': status,
            'ok': status == 200 and b'Chart' in body,
        })
        if all(item['ok'] for item in checks):
            print(json.dumps({'ok': True, 'port': port, 'checks': checks}, ensure_ascii=False))
            return 0
        print(json.dumps({'ok': False, 'port': port, 'checks': checks}, ensure_ascii=False))
        return 1
    except Exception as exc:  # noqa: BLE001 - 冒烟失败必须退出非零
        print(json.dumps({'ok': False, 'error': str(exc), 'checks': checks}, ensure_ascii=False))
        return 1
    finally:
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
        shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == '__main__':
    if '--smoke-test' in sys.argv:
        sys.exit(run_smoke_test())

    import threading
    import webview

    # 启动阶段只清理未完成的下载残留，.old 备份等健康启动后再删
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
        # Flask 已就绪且窗口已创建，确认当前 exe 存在后才删除上一版本备份
        cleanup_update_files(final=True)
        webview.start()
    else:
        print('Flask 服务启动失败，请检查端口 8899 是否被占用')
