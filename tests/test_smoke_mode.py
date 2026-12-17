# -*- coding: utf-8 -*-
"""打包冒烟模式：子进程运行 app.py --smoke-test，不创建窗口并输出一行 JSON。"""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_smoke_test_exits_zero_with_json():
    proc = subprocess.run(
        [sys.executable, 'app.py', '--smoke-test'],
        cwd=str(ROOT), capture_output=True, text=True, timeout=90,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [line for line in proc.stdout.splitlines() if line.strip().startswith('{')]
    assert lines, proc.stdout
    data = json.loads(lines[-1])
    assert data['ok'] is True
    assert isinstance(data['port'], int) and data['port'] > 0
    checks = {item['name']: item for item in data['checks']}
    assert checks['/api/health']['status'] == 200 and checks['/api/health']['ok'] is True
    assert checks['/']['status'] == 200 and checks['/']['ok'] is True
    assert checks['/static/vendor/chart.umd.min.js']['status'] == 200
    assert checks['/static/vendor/chart.umd.min.js']['ok'] is True
