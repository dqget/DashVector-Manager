# -*- coding: utf-8 -*-
"""
仓库内的默认版本号（发版时与 tag 同步更新）。

CI 打 v* tag 时会把 tag 写进 `_version.py`，app.py 优先读取它；
日常构建与源码运行没有 `_version.py`，回退到这里，避免出现
"源码运行永远提示有新版本"的假更新。
"""

APP_VERSION = '1.4.0'
