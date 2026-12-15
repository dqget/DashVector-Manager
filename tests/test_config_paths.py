# -*- coding: utf-8 -*-
"""配置文件存放位置测试：平台分支、便携模式、首次启动迁移、POSIX 权限。"""

import json
import logging
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as app_module  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """隔离宿主环境：不读真实环境变量、不命中项目目录里的 portable.flag"""
    monkeypatch.delenv(app_module.CONFIG_DIR_ENV, raising=False)
    monkeypatch.setattr(app_module, 'CONFIG_DIR_OVERRIDE', None)
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(tmp_path / 'app-root'))
    return tmp_path


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding='utf-8')


# ============================================================
#  平台分支：APPDATA / XDG_CONFIG_HOME / HOME
# ============================================================

def test_windows_uses_appdata(monkeypatch, tmp_path):
    appdata = tmp_path / 'Roaming'
    monkeypatch.setenv('APPDATA', str(appdata))
    monkeypatch.setattr(app_module.platform, 'system', lambda: 'Windows')

    assert app_module.get_config_dir() == str(appdata / 'DashVector-Manager')


def test_macos_uses_application_support(monkeypatch, tmp_path):
    home = tmp_path / 'home'
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('USERPROFILE', str(home))  # 兼容在 Windows 上跑测试
    monkeypatch.setattr(app_module.platform, 'system', lambda: 'Darwin')

    expected = os.path.join(str(home), 'Library', 'Application Support', 'DashVector-Manager')
    assert app_module.get_config_dir() == expected


def test_linux_respects_xdg_config_home(monkeypatch, tmp_path):
    xdg = tmp_path / 'xdg'
    monkeypatch.setenv('XDG_CONFIG_HOME', str(xdg))
    monkeypatch.setattr(app_module.platform, 'system', lambda: 'Linux')

    assert app_module.get_config_dir() == str(xdg / 'dashvector-manager')


def test_linux_defaults_to_dot_config(monkeypatch, tmp_path):
    home = tmp_path / 'home'
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('USERPROFILE', str(home))
    monkeypatch.delenv('XDG_CONFIG_HOME', raising=False)
    monkeypatch.setattr(app_module.platform, 'system', lambda: 'Linux')

    assert app_module.get_config_dir() == str(home / '.config' / 'dashvector-manager')


def test_config_files_live_in_config_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(app_module, 'CONFIG_DIR_OVERRIDE', str(tmp_path / 'injected'))

    assert app_module.get_connections_file() == str(tmp_path / 'injected' / 'connections.json')
    assert app_module.get_embeddings_file() == str(tmp_path / 'injected' / 'embeddings.json')
    assert app_module.ConnectionStore.path() == app_module.get_connections_file()
    assert app_module.EmbeddingStore.path() == app_module.get_embeddings_file()


# ============================================================
#  便携模式：portable.flag / DVM_CONFIG_DIR
# ============================================================

def test_portable_flag_keeps_legacy_directory(monkeypatch, tmp_path):
    base = tmp_path / 'app-root'
    base.mkdir()
    (base / app_module.PORTABLE_FLAG_NAME).write_text('', encoding='utf-8')
    monkeypatch.setattr(app_module, 'get_base_dir', lambda: str(base))
    # 便携模式优先级高于平台默认目录
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'xdg'))
    monkeypatch.setattr(app_module.platform, 'system', lambda: 'Linux')

    assert app_module.get_config_dir() == str(base)
    assert app_module.get_connections_file() == str(base / 'connections.json')


def test_portable_flag_absent_uses_platform_directory(monkeypatch, tmp_path):
    xdg = tmp_path / 'xdg'
    monkeypatch.setenv('XDG_CONFIG_HOME', str(xdg))
    monkeypatch.setattr(app_module.platform, 'system', lambda: 'Linux')

    assert app_module.is_portable_mode() is False
    assert app_module.get_config_dir() == str(xdg / 'dashvector-manager')


def test_dvm_config_dir_env_overrides_all(monkeypatch, tmp_path):
    custom = tmp_path / 'usb-config'
    monkeypatch.setenv(app_module.CONFIG_DIR_ENV, str(custom))
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'xdg'))
    monkeypatch.setattr(app_module.platform, 'system', lambda: 'Linux')

    assert app_module.get_config_dir() == str(custom)
    assert app_module.EmbeddingStore.path() == str(custom / 'embeddings.json')


def test_explicit_root_beats_env(monkeypatch, tmp_path):
    monkeypatch.setenv(app_module.CONFIG_DIR_ENV, str(tmp_path / 'from-env'))
    monkeypatch.setattr(app_module, 'CONFIG_DIR_OVERRIDE', str(tmp_path / 'from-injection'))

    assert app_module.get_config_dir() == str(tmp_path / 'from-injection')
    assert app_module.get_config_dir(str(tmp_path / 'explicit')) == str(tmp_path / 'explicit')


# ============================================================
#  首次启动迁移：新空旧有 / 两边都有 / 两边都空
# ============================================================

def make_dirs(tmp_path):
    legacy = tmp_path / 'legacy'
    target = tmp_path / 'target'
    legacy.mkdir()
    return legacy, target


def test_migrate_copies_when_target_empty(tmp_path, caplog):
    legacy, target = make_dirs(tmp_path)
    write_json(legacy / 'connections.json', [{'name': 'c1', 'api_key': 'k'}])
    write_json(legacy / 'embeddings.json', [{'name': 'e1'}])

    with caplog.at_level(logging.INFO, logger='dashvector.config'):
        migrated = app_module.migrate_legacy_config(str(target), str(legacy))

    assert {name for name, _ in migrated} == {'connections.json', 'embeddings.json'}
    assert json.loads((target / 'connections.json').read_text(encoding='utf-8')) == [
        {'name': 'c1', 'api_key': 'k'}
    ]
    # 旧文件改名备份而非删除
    assert not (legacy / 'connections.json').exists()
    assert (legacy / 'connections.json.bak').exists()
    assert (legacy / 'embeddings.json.bak').exists()
    # 整个迁移只记一条日志
    assert len(caplog.records) == 1
    assert '配置迁移' in caplog.messages[0]


def test_migrate_keeps_new_file_when_both_exist(tmp_path):
    legacy, target = make_dirs(tmp_path)
    target.mkdir()
    write_json(legacy / 'connections.json', [{'name': 'old'}])
    write_json(target / 'connections.json', [{'name': 'new'}])

    migrated = app_module.migrate_legacy_config(str(target), str(legacy))

    assert migrated == [('connections.json', '保留新文件')]
    assert json.loads((target / 'connections.json').read_text(encoding='utf-8')) == [
        {'name': 'new'}
    ]
    assert (legacy / 'connections.json.bak').exists()
    assert not (legacy / 'connections.json').exists()


def test_migrate_backup_does_not_overwrite_existing_bak(tmp_path):
    legacy, target = make_dirs(tmp_path)
    (legacy / 'connections.json.bak').write_text('older-backup', encoding='utf-8')
    write_json(legacy / 'connections.json', [{'name': 'c1'}])

    app_module.migrate_legacy_config(str(target), str(legacy))

    assert (legacy / 'connections.json.bak').read_text(encoding='utf-8') == 'older-backup'
    assert (legacy / 'connections.json.bak.1').exists()


def test_migrate_noop_when_both_empty(tmp_path):
    legacy, target = make_dirs(tmp_path)

    assert app_module.migrate_legacy_config(str(target), str(legacy)) == []
    assert not target.exists() or not list(target.iterdir())


def test_migrate_skipped_in_portable_mode(tmp_path):
    base = tmp_path / 'app-root'
    base.mkdir()
    write_json(base / 'connections.json', [{'name': 'c1'}])

    assert app_module.migrate_legacy_config(str(base), str(base)) == []
    assert (base / 'connections.json').exists()
    assert not (base / 'connections.json.bak').exists()


# ============================================================
#  POSIX 文件权限 0600
# ============================================================

@pytest.mark.skipif(os.name == 'nt', reason='Windows 依赖用户目录隔离，不设 POSIX 权限位')
def test_new_config_file_is_owner_only(tmp_path):
    path = tmp_path / 'nested' / 'connections.json'

    app_module.write_json_config(str(path), [{'name': 'c1', 'api_key': 'secret'}])

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name == 'nt', reason='Windows 依赖用户目录隔离，不设 POSIX 权限位')
def test_store_save_creates_owner_only_file(monkeypatch, tmp_path):
    monkeypatch.setattr(app_module, 'CONFIG_DIR_OVERRIDE', str(tmp_path / 'cfg'))

    app_module.ConnectionStore.save([{'name': 'c1', 'api_key': 'secret'}])

    saved = tmp_path / 'cfg' / 'connections.json'
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert app_module.ConnectionStore.load() == [{'name': 'c1', 'api_key': 'secret'}]


@pytest.mark.skipif(os.name == 'nt', reason='Windows 依赖用户目录隔离，不设 POSIX 权限位')
def test_migrated_file_is_owner_only(tmp_path):
    legacy, target = make_dirs(tmp_path)
    write_json(legacy / 'embeddings.json', [{'name': 'e1'}])

    app_module.migrate_legacy_config(str(target), str(legacy))

    assert stat.S_IMODE((target / 'embeddings.json').stat().st_mode) == 0o600
