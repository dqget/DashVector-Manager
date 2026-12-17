# -*- coding: utf-8 -*-
"""更新浮窗状态推导：直接执行前端 update-status.js，校验与后端字段推导一致。"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATUS_JS = ROOT / 'static' / 'components' / 'update-panel' / 'update-status.js'
NODE = shutil.which('node') or shutil.which('nodejs')

pytestmark = pytest.mark.skipif(NODE is None, reason='需要 node 执行前端状态推导模块')

RUNNER = (
    "const fs = require('fs');"
    "const mod = require(process.argv[1]);"
    "const input = JSON.parse(fs.readFileSync(0, 'utf8'));"
    "process.stdout.write(JSON.stringify(mod.deriveUpdateState(input)));"
)


def derive(**inputs):
    """把输入交给 node 执行真实的 deriveUpdateState，返回解析后的结果"""
    proc = subprocess.run(
        [NODE, '-e', RUNNER, str(STATUS_JS)],
        input=json.dumps(inputs), capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def check(**overrides):
    data = {
        'current_version': '1.3.0',
        'latest_version': '1.4.0',
        'has_update': True,
        'can_auto_update': True,
        'auto_update_reason': None,
        'asset_size': 2048,
        'release_url': 'https://github.com/dqget/DashVector-Manager/releases/tag/v1.4.0',
    }
    data.update(overrides)
    return data


def progress(**overrides):
    data = {
        'status': 'downloading',
        'progress': 42.5,
        'downloaded_bytes': 870400,
        'total_bytes': 2048000,
        'error': None,
    }
    data.update(overrides)
    return data


# ============================================================
#  检查 / 可用 / 最新
# ============================================================

def test_checking_phase():
    assert derive(checking=True)['phase'] == 'checking'


def test_latest_phase():
    state = derive(check=check(has_update=False, latest_version='1.3.0'))
    assert state['phase'] == 'latest'


def test_available_phase_reports_versions():
    state = derive(check=check())
    assert state['phase'] == 'available'
    assert state['currentVersion'] == '1.3.0'
    assert state['latestVersion'] == '1.4.0'
    assert state['manualOnly'] is False


def test_available_without_auto_update_is_manual_only():
    state = derive(check=check(can_auto_update=False, auto_update_reason='source_run'))
    assert state['phase'] == 'available'
    assert state['manualOnly'] is True
    assert state['reason'] == 'source_run'


def test_macos_requires_manual_download():
    state = derive(check=check(can_auto_update=False, auto_update_reason='macos_manual'))
    assert state['phase'] == 'manual'
    assert state['manualOnly'] is True


def test_readonly_dir_is_failure_state():
    state = derive(check=check(can_auto_update=False, auto_update_reason='readonly_dir'))
    assert state['phase'] == 'error'
    assert state['errorKind'] == 'readonly'


# ============================================================
#  下载进度推导（不改后端状态机）
# ============================================================

def test_downloading_reports_percent_and_bytes():
    state = derive(check=check(), progress=progress())
    assert state['phase'] == 'downloading'
    assert state['percent'] == 42.5
    assert state['downloadedBytes'] == 870400
    assert state['totalBytes'] == 2048000


def test_downloading_without_total_size_still_reports_bytes():
    """progress=-1 时必须仍能给出已下载字节数"""
    state = derive(check=check(), progress=progress(progress=-1, total_bytes=0))
    assert state['phase'] == 'downloading'
    assert state['percent'] is None
    assert state['downloadedBytes'] == 870400
    assert state['totalBytes'] == 0


def test_progress_ge_100_means_verifying():
    state = derive(check=check(), progress=progress(progress=100))
    assert state['phase'] == 'verifying'


def test_progress_fallback_means_retrying():
    state = derive(check=check(), progress=progress(progress=3.5), previousProgress=42.5)
    assert state['phase'] == 'retrying'


def test_progress_at_peak_is_not_retrying():
    state = derive(check=check(), progress=progress(progress=42.5), previousProgress=42.5)
    assert state['phase'] == 'downloading'


def test_downloaded_means_awaiting_restart():
    state = derive(check=check(), progress=progress(status='downloaded', progress=100))
    assert state['phase'] == 'awaiting_restart'
    assert state['percent'] == 100


def test_applying_also_means_awaiting_restart():
    state = derive(check=check(), progress=progress(status='applying', progress=100))
    assert state['phase'] == 'awaiting_restart'


# ============================================================
#  失败四类
# ============================================================

@pytest.mark.parametrize('message,kind', [
    ('下载安装包失败：网络连接异常或超时（timed out），请检查网络或代理后重试', 'network'),
    ('下载安装包失败：GitHub 返回 403（请求过于频繁，已触发限流）', 'rate_limit'),
    ('文件校验不通过：sha256 不符（期望 a，实际 b）', 'checksum'),
    ('无法写入 /opt/app/x.exe.new（目录不可写或磁盘已满）', 'readonly'),
])
def test_download_failure_classification(message, kind):
    state = derive(check=check(), progress=progress(status='error', error=message))
    assert state['phase'] == 'error'
    assert state['errorKind'] == kind
    assert state['error'] == message


def test_check_failure_403_is_rate_limited():
    state = derive(check={'error': '检查更新失败，GitHub 返回 403（请求过于频繁，已触发限流）'})
    assert state['phase'] == 'error'
    assert state['errorKind'] == 'rate_limit'


def test_download_state_wins_over_check_result():
    state = derive(check=check(has_update=False), progress=progress(status='error', error='timeout'))
    assert state['phase'] == 'error'
    assert state['errorKind'] == 'network'


def test_idle_without_any_input():
    assert derive()['phase'] == 'idle'


# ============================================================
#  error_code 优先，缺失时回退既有正则
# ============================================================

def test_check_error_code_wins_over_misleading_text():
    state = derive(check={
        'error': '连接超时（文案里故意出现 timeout）',
        'error_code': 'rate_limited',
        'retryable': True,
    })
    assert state['phase'] == 'error'
    assert state['errorKind'] == 'rate_limit'
    assert state['errorCode'] == 'rate_limited'


def test_progress_error_code_wins_over_regex():
    state = derive(check=check(), progress=progress(
        status='error', error='网络连接异常或超时', error_code='readonly_dir'))
    assert state['phase'] == 'error'
    assert state['errorKind'] == 'readonly'
    assert state['errorCode'] == 'readonly_dir'


def test_unknown_error_code_falls_back_to_regex():
    state = derive(check={
        'error': 'GitHub 返回 403（请求过于频繁，已触发限流）',
        'error_code': 'something_new',
    })
    assert state['errorKind'] == 'rate_limit'


def test_not_found_and_upstream_codes_are_distinct():
    not_found = derive(check={'error': '404', 'error_code': 'not_found'})
    upstream = derive(check={'error': '500', 'error_code': 'upstream_error'})
    assert not_found['errorKind'] == 'not_found'
    assert upstream['errorKind'] == 'upstream'
