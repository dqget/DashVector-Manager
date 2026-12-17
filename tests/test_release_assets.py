# -*- coding: utf-8 -*-
"""发版资产静态断言：无 CDN、本地 Chart.js、许可证、版本号与三平台 CI 冒烟。"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / 'templates' / 'index.html'
WORKFLOW = ROOT / '.github' / 'workflows' / 'build.yml'


def test_version_is_141():
    assert (ROOT / 'version.py').read_text(encoding='utf-8').strip().endswith("'1.4.1'")
    assert app_module.APP_VERSION == '1.4.1'


def test_index_no_longer_references_jsdelivr():
    html = INDEX.read_text(encoding='utf-8')
    assert 'cdn.jsdelivr.net' not in html
    assert 'chart.umd.min.js' in html
    assert '/static/vendor/chart.umd.min.js' in html


def test_asset_base_is_computed_before_chart_script():
    html = INDEX.read_text(encoding='utf-8')
    base_pos = html.index('window.DVM_ASSET_BASE =')
    chart_pos = html.index("/static/vendor/chart.umd.min.js")
    assert base_pos < chart_pos


def test_vendor_chart_and_license_exist():
    chart = ROOT / 'static' / 'vendor' / 'chart.umd.min.js'
    license_file = ROOT / 'static' / 'vendor' / 'Chart.js-LICENSE.md'
    assert chart.is_file() and chart.stat().st_size > 100 * 1024
    text = chart.read_text(encoding='utf-8', errors='replace')
    assert 'Chart.js v4.4.1' in text
    assert license_file.is_file()
    lic = license_file.read_text(encoding='utf-8')
    assert '4.4.1' in lic and 'MIT License' in lic


def test_chart_missing_fallback_is_wired():
    html = INDEX.read_text(encoding='utf-8')
    assert '图表库加载失败' in html
    assert 'static/vendor/chart.umd.min.js' in html
    assert 'chartReady()' in html


def test_query_tools_module_is_loaded_with_asset_base():
    html = INDEX.read_text(encoding='utf-8')
    assert '/static/components/query/query-tools.js' in html
    assert (ROOT / 'static' / 'components' / 'query' / 'query-tools.js').is_file()


def test_workflow_runs_tests_on_three_platforms_and_smokes_build():
    workflow = WORKFLOW.read_text(encoding='utf-8')
    assert 'os: [ubuntu-latest, windows-latest, macos-latest]' in workflow
    assert 'pytest==9.1.1' in workflow
    assert 'DashVector-Manager.exe --smoke-test' in workflow
    assert 'DashVector-Manager.app/Contents/MacOS/DashVector-Manager --smoke-test' in workflow
    assert '--add-data "static' in workflow
    assert re.search(r'release:\s*\n\s+needs: build', workflow)


def test_version_endpoint_exposes_sdk_version():
    data = app_module.app.test_client().get('/api/version').get_json()
    assert data['version'] == '1.4.1'
    assert data['sdk_version'] == '1.0.23'


def test_workflow_release_notes_include_manual_upgrade_notice():
    workflow = WORKFLOW.read_text(encoding='utf-8')
    assert 'v1.4.0 用户请手动升级一次' in workflow
    assert '后续版本可恢复正常自动更新' in workflow
    assert 'SHA256SUMS' in workflow


def test_readmes_carry_manual_upgrade_notice():
    for name in ('README.md', 'README-zh.md'):
        text = (ROOT / name).read_text(encoding='utf-8')
        assert '1.4.0' in text and '1.4.1' in text
        assert '手动' in text or 'manually' in text
