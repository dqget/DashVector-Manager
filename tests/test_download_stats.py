"""回归测试：产品内已不再提供下载统计（接口与设置页 UI 均已移除）。"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as app_module  # noqa: E402


def test_stats_route_is_gone():
    rules = {rule.rule for rule in app_module.app.url_map.iter_rules()}
    assert '/api/stats/downloads' not in rules
    assert app_module.app.test_client().get('/api/stats/downloads').status_code == 404


def test_index_html_has_no_download_stats_nodes():
    html = (ROOT / 'templates' / 'index.html').read_text(encoding='utf-8')
    assert '累计下载' not in html
    assert '使用情况' not in html
    assert '/api/stats/downloads' not in html


def test_settings_component_has_no_stats_residue():
    js = (ROOT / 'static' / 'components' / 'settings' / 'settings.js').read_text(encoding='utf-8')
    css = (ROOT / 'static' / 'components' / 'settings' / 'settings.css').read_text(encoding='utf-8')
    assert 'dvm-stats' not in js
    assert '/api/stats/downloads' not in js
    assert 'dvm-stats' not in css
