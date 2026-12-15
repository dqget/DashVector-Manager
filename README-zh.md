# DashVector Manager

[English](README.md) | 简体中文

阿里云 DashVector 向量数据库可视化管理工具。

## 功能

- **连接管理** - API Key + Endpoint 连接 DashVector 集群
- **集合浏览** - 列表 / 详情 / 统计信息
- **文档浏览** - 查看文档向量与元数据，支持删除
- **向量搜索** - 按向量 / ID / 文本搜索，支持过滤条件与 TopK，相似度图表
- **向量可视化** - PCA 降维 2D 散点图，显示解释方差比
- **管理操作** - 创建 / 删除集合，插入 / 删除文档
- **设置与更新** - 主题（跟随系统 / 亮色 / 暗色）、检查 GitHub Releases 版本、Windows 原地自动更新

## 设置与自动更新

点击右上角齿轮或版本徽标打开设置，可切换主题、检查更新。

- 更新源为 GitHub Releases（`dqget/DashVector-Manager`），可用 `DVM_GITHUB_REPO` 覆盖。
- 安装包必须先通过 Release 附带的 `SHA256SUMS` 校验才会被替换执行；缺少校验清单的 Release 会拒绝自动更新，提示手动下载。
- **自动更新仅支持 Windows。** macOS 产物是 `.app` 压缩包：请退出应用后手动替换 `.app`，再重新打开。
- 更新包暂存在可执行文件同目录，替换前会再次复验；新版本健康启动前，旧版本会保留为 `.old` 备份。

## 技术栈

- 后端: Python 3.13 + Flask 3.1 + dashvector SDK 1.0.23 + numpy
- 前端: 原生 HTML/CSS/JS + Chart.js 4.4

## 快速开始

```bash
# 安装依赖
pip install -r requirements.txt

# 启动服务
python app.py

# 浏览器访问
# http://localhost:8899
```

在页面中输入 DashVector 集群的 API Key 与 Endpoint（DashVector 控制台 -> 集群详情页获取）即可连接使用。

## 项目结构

```
├── app.py                 # Flask 后端，30 个 API 路由
├── version.py             # 默认版本号（CI 会用 git tag 覆盖）
├── templates/
│   └── index.html         # 单页前端
├── static/components/settings/   # 设置面板与主题引擎
├── tests/                 # pytest 回归测试
├── assets/                # 应用图标资源
├── requirements.txt       # 依赖清单
└── .gitignore
```

## 许可证

本项目基于 [MIT 许可证](LICENSE) 开源。
