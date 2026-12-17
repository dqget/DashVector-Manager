# DashVector Manager

[English](README.md) | 简体中文

阿里云 DashVector 向量数据库可视化管理工具。

> **v1.4.0 用户请手动安装 v1.4.1。** v1.4.0 的检查更新存在超时元组缺陷，可能直接失败。请到 Releases 页面下载 v1.4.1，退出应用、替换安装包后重新打开；已保存的连接、Embedding 配置与本地备份均会保留。从 v1.4.1 起应用内更新恢复可用。

## 功能

- **连接管理** - API Key + Endpoint 连接 DashVector 集群
- **集合浏览** - 列表 / 详情 / 统计信息
- **文档浏览** - 查看文档向量与元数据，支持勾选删除、删除前备份与恢复
- **批量导入** - JSONL / CSV 三步式导入（预览 → 校验 → 分批写入），失败行可下载重试
- **删除备份** - 删除前把完整文档落到本机 `backups/`，恢复前可预检并选择跳过或覆盖已存在文档
- **向量搜索** - 按向量 / ID / 文本搜索，支持过滤条件与 TopK，相似度图表
- **查询交付** - 复制可运行的 Python / cURL 片段、按集合保存查询预设、导出查询报告（`query.json` + README + 片段）
- **向量可视化** - PCA 降维 2D 散点图，显示解释方差比，点选可查看文档 / 相似 TopK / 生成片段
- **管理操作** - 创建 / 删除集合，插入 / 删除文档
- **设置与更新** - 主题（跟随系统 / 亮色 / 暗色）、检查 GitHub Releases 版本、Windows 原地自动更新；失败时提供重试、手动下载与脱敏诊断信息。Chart.js 已本地化，无 CDN 环境也能正常显示图表。

## 批量导入与删除备份

### 三步式导入

文档页的「批量导入」支持单个 `.jsonl` / `.ndjson` / `.csv` 文件（≤20MB）：

1. **预览**：上传一次，服务端解析后缓存在内存并用 token 引用；返回字段列、总行数和前 50 行。
2. **校验**：带 token 对整份文件逐行校验，返回带行号的错误清单（维度不符、行内 ID 重复、字段类型冲突、ID / 向量为空等）。
3. **提交**：带 token 分批写入，前端轮询进度；单批失败会逐条重试定位失败行，不影响后续批次。完成后按 ID 抽 10 条回读，界面展示「提交 N / 确认 M / 失败明细」；回读报错时明确标注未确认，不当作成功。

校验或写入失败的行可下载为 JSONL（`{"id", "vector", "fields"}`），可直接重新上传做重试。

### 写入语义

- 使用 dashvector SDK 的 `Collection.insert` / `Collection.upsert`（见 `dashvector/core/collection.py`）。
- **insert（默认）**：严格新增，重复主键由服务端返回错误，不覆盖已有文档；适合常规导入，避免误覆盖。
- **upsert（可选）**：主键已存在则覆盖，不存在则插入；由用户在导入前显式切换。
- SDK 另有 `update`（只更新已存在的文档），新文档会失败，不适合导入场景，因此未使用。
- 两种方法都只返回整批的 `code / message / request_id`，没有逐条结果，因此批次失败时会退化为逐条写入来收集失败行，失败行数如实统计。
- 文件内部重复 ID 一律在 dry-run 阶段拒绝，不做静默去重。

### 删除备份

删除单条或勾选的文档时，先按 ID 取回完整文档（`id + vector + fields`），写入配置目录下的 `backups/`（文件名含集合名与时间戳）后再调用删除。删除页下方的备份列表展示文件、集合、条数、时间；「恢复（可先预检）」会先做 dry-run，展示将插入 / 已存在 / 维度不符的条数，再由你选择「跳过已存在」或「覆盖已存在」后写入；维度不符会在写入前报出。批量删除只作用于当前勾选的 ID，不做按 filter 删除。

## 设置与自动更新

点击右上角齿轮或版本徽标打开设置，可切换主题、检查更新。

- 更新源为 GitHub Releases（`dqget/DashVector-Manager`），可用 `DVM_GITHUB_REPO` 覆盖。
- 安装包必须先通过 Release 附带的 `SHA256SUMS` 校验才会被替换执行；缺少校验清单的 Release 会拒绝自动更新，提示手动下载。
- **自动更新仅支持 Windows。** macOS 产物是 `.app` 压缩包：请退出应用后手动替换 `.app`，再重新打开。
- 更新包暂存在可执行文件同目录，替换前会再次复验；新版本健康启动前，旧版本会保留为 `.old` 备份。

## 配置文件位置

连接与 Embedding 凭据默认不存放在安装目录，而是按平台存放：

| 平台 | 默认目录 |
| --- | --- |
| Windows | `%APPDATA%\DashVector-Manager\`（如 `C:\Users\<用户名>\AppData\Roaming\DashVector-Manager\`） |
| macOS | `~/Library/Application Support/DashVector-Manager/` |
| Linux | `$XDG_CONFIG_HOME/dashvector-manager/`，未设置时为 `~/.config/dashvector-manager/` |

目录内文件：

- `connections.json` - 已保存的 DashVector 连接（含 API Key）
- `embeddings.json` - 已保存的 Embedding 模型（含 API Key）
- `backups/` - 删除文档前写入的完整文档备份

**便携模式**：在应用根目录（打包后为 exe 所在目录，源码运行为 `app.py` 所在目录）放置空文件 `portable.flag`，配置读写会切换到应用目录；删除该文件后回到系统默认目录。

优先级（从高到低）：`DVM_CONFIG_DIR` 环境变量 > `portable.flag` > 系统默认目录。「设置 → 数据与配置」会显示实际生效的目录与来源。

首次启动时，旧位置（应用目录）中的配置文件会复制到新目录，旧文件重命名为 `*.bak` 保留在原目录，不会被静默删除。

> 这些文件包含明文凭据，请不要提交到版本库或对外共享。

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
├── app.py                 # Flask 后端（含批量导入与删除备份路由）
├── version.py             # 默认版本号（CI 会用 git tag 覆盖）
├── templates/
│   └── index.html         # 单页前端
├── static/components/settings/   # 设置面板与主题引擎
├── static/components/query/      # 片段 / 报告 / 预设纯函数
├── static/vendor/                # 本地 Chart.js 4.4.1（不再依赖 CDN）
├── tests/                 # pytest 回归测试
├── assets/                # 应用图标资源
├── requirements.txt       # 依赖清单
└── .gitignore
```

## 三平台验证

CI 在三个平台运行测试套件与打包产物冒烟：

| 平台 | 测试套件 | 打包产物 `--smoke-test` |
| --- | --- | --- |
| Ubuntu（GitHub Actions `ubuntu-latest`） | ✅ | —（不提供 Linux 打包） |
| Windows（GitHub Actions `windows-latest`） | ✅ | ✅ `DashVector-Manager.exe --smoke-test` |
| macOS（GitHub Actions `macos-latest`） | ✅ | ✅ `DashVector-Manager.app/Contents/MacOS/DashVector-Manager --smoke-test` |

冒烟测试使用临时配置目录与随机端口启动 Flask，检查 `/api/health`、`/` 与本地 `static/vendor/chart.umd.min.js`。

## 许可证

本项目基于 [MIT 许可证](LICENSE) 开源。
