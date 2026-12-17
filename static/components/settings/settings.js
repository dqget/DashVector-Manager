/**
 * ============================================================
 * DVMSettings - 全局设置组件（主题引擎 + 设置面板），可独立复用
 * ============================================================
 *
 * 功能：
 *   - 颜色主题：跟随系统 / 亮色 / 暗色，即时生效、平滑过渡、localStorage 持久化
 *   - 关于页：版本信息、检查更新（内联状态反馈）、可配置的外部链接列表
 *   - 设置弹窗：左侧导航 + 右侧内容页，自带样式与响应式布局
 *
 * 依赖：
 *   - settings.css（组件样式，含暗色调色板）
 *   - theme-early.js（建议在 <head> 同步加载，防暗色闪白）
 *   - 宿主页面 :root 设计变量（见 settings.css 头部注释）
 *
 * 接入示例：
 *   <link rel="stylesheet" href="/static/components/settings/settings.css">
 *   <script src="/static/components/settings/theme-early.js"></script>  <!-- head 内 -->
 *   <script src="/static/components/settings/settings.js"></script>     <!-- body 末尾 -->
 *   <script>
 *     DVMSettings.init({
 *       appName: 'DashVector-Manager',
 *       version: () => state.appVersion,
 *       api: { get: url => apiCall('GET', url), post: (url, body) => apiCall('POST', url, body) },
 *       toast: showToast,
 *       links: [{ label: '项目主页', url: 'https://github.com/...' }],
 *       onGoUpdate: data => promptUpdateFlow(data, true),
 *       onThemeChange: applyChartTheme,
 *     });
 *     document.getElementById('settings-btn').onclick = () => DVMSettings.open();
 *   </script>
 *
 * 可扩展：新增设置项只需
 *   1) store.defaults 增加默认值
 *   2) buildDom 模板里新增 pane 与 nav 按钮（data-tab 对应）
 *   3) 用 store.subscribe(key, fn) 实现联动
 */
window.DVMSettings = (function () {
    'use strict';

    /* ---------------- 内部状态 ---------------- */
    let opts = null;          // 合并后的配置
    let root = null;          // 弹窗根元素（.dvm-overlay）
    let media = null;         // prefers-color-scheme 媒体查询
    let animTimer = null;     // 主题过渡类移除定时器
    let lastUpdateResult = null;   // 最近一次检查更新结果缓存

    const DEFAULT_CHECK_MSG = '点击"检查更新"获取最新版本信息';

    /* ---------------- 设置存储（localStorage 持久化） ---------------- */
    const store = {
        KEY: 'app_settings',
        defaults: { theme: 'system' },
        data: { theme: 'system' },
        _subs: {},
        /** 从 localStorage 恢复（与默认值合并，容错损坏数据） */
        load() {
            this.data = Object.assign({}, this.defaults);
            try {
                Object.assign(this.data, JSON.parse(localStorage.getItem(this.KEY) || '{}'));
            } catch (e) { /* 数据损坏时回退默认值 */ }
            return this.data;
        },
        get(key) { return this.data[key]; },
        /** 写入并持久化，随后通知订阅者（即时生效的联动都挂在这里） */
        set(key, value) {
            this.data[key] = value;
            localStorage.setItem(this.KEY, JSON.stringify(this.data));
            (this._subs[key] || []).forEach(fn => fn(value));
        },
        subscribe(key, fn) { (this._subs[key] = this._subs[key] || []).push(fn); },
    };

    /* ---------------- 主题引擎 ---------------- */
    /** 当前实际生效的主题（偏好为 system 时看系统） */
    function themeEffective() {
        const pref = store.get('theme');
        if (pref === 'system') return media && media.matches ? 'dark' : 'light';
        return pref;
    }

    function applyTheme(animate) {
        const html = document.documentElement;
        if (animate) {
            // 切换瞬间给全页加过渡类，350ms 后移除，避免影响日常交互
            html.classList.add('theme-anim');
            clearTimeout(animTimer);
            animTimer = setTimeout(() => html.classList.remove('theme-anim'), 350);
        }
        html.dataset.theme = themeEffective();
        safeCall(opts && opts.onThemeChange);
    }

    function setTheme(theme) {
        store.set('theme', theme);
        renderThemeCards();
    }

    /* ---------------- 工具 ---------------- */
    function safeCall(fn, ...args) {
        try { return typeof fn === 'function' ? fn(...args) : undefined; }
        catch (e) { /* 宿主回调异常不影响组件运行 */ return undefined; }
    }

    function defaultApi() {
        const handle = resp => {
            if (!resp.ok) throw new Error(`服务请求失败 (HTTP ${resp.status})`);
            return resp.json();
        };
        return {
            get: url => fetch(url, { headers: { 'X-DVM-Client': '1' } }).then(handle),
            post: (url, body) => fetch(url, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-DVM-Client': '1' },
                body: JSON.stringify(body || {}),
            }).then(handle),
        };
    }

    /* ---------------- 弹窗 DOM 构建 ---------------- */
    function themePreviewHalf(mode) {
        return `<span class="dvm-tp-half dvm-tp-${mode}"><span class="dvm-tp-bar"></span>` +
            `<span class="dvm-tp-lines"><span class="dvm-tp-line"></span>` +
            `<span class="dvm-tp-line" style="width:60%"></span></span></span>`;
    }

    function buildDom() {
        const linksHtml = (opts.links || []).map(l =>
            `<button class="dvm-link-item" data-url="${l.url}">` +
            `<span class="dvm-link-label">${l.label}</span><span class="dvm-link-arrow">↗</span></button>`
        ).join('');

        root = document.createElement('div');
        root.className = 'dvm-overlay';
        root.innerHTML = `
            <div class="dvm-settings-modal">
                <div class="dvm-settings-header">
                    <span class="dvm-settings-title">设置</span>
                    <button class="dvm-settings-close" title="关闭">&times;</button>
                </div>
                <div class="dvm-settings-body">
                    <div class="dvm-settings-nav">
                        <button class="dvm-settings-nav-item active" data-tab="appearance">◑ 外观</button>
                        <button class="dvm-settings-nav-item" data-tab="data">🗂 数据与配置</button>
                        <button class="dvm-settings-nav-item" data-tab="about">ⓘ 关于</button>
                    </div>
                    <div class="dvm-settings-content">
                        <div class="dvm-settings-pane active" data-pane="appearance">
                            <div class="dvm-group-title">颜色主题</div>
                            <div class="dvm-theme-options">
                                <button class="dvm-theme-option" data-theme-value="system" title="自动同步操作系统主题">
                                    <span class="dvm-theme-preview">${themePreviewHalf('light')}<span class="dvm-tp-divider"></span>${themePreviewHalf('dark')}</span>
                                    <span class="dvm-theme-option-name">跟随系统</span>
                                    <span class="dvm-theme-option-desc">自动同步操作系统设置</span>
                                </button>
                                <button class="dvm-theme-option" data-theme-value="light" title="始终使用浅色界面">
                                    <span class="dvm-theme-preview">${themePreviewHalf('light')}</span>
                                    <span class="dvm-theme-option-name">亮色模式</span>
                                    <span class="dvm-theme-option-desc">浅色界面配色</span>
                                </button>
                                <button class="dvm-theme-option" data-theme-value="dark" title="始终使用深色界面">
                                    <span class="dvm-theme-preview">${themePreviewHalf('dark')}</span>
                                    <span class="dvm-theme-option-name">暗色模式</span>
                                    <span class="dvm-theme-option-desc">深色界面配色</span>
                                </button>
                            </div>
                        </div>
                        <div class="dvm-settings-pane" data-pane="data" id="dvmDataPane">
                            <div class="dvm-groups">
                                <div class="dvm-group">
                                    <div class="dvm-group-head">
                                        <span class="dvm-group-title">配置目录</span>
                                        <button class="dvm-icon-btn" type="button" id="dvmDirRefresh">↻ 刷新</button>
                                    </div>
                                    <div class="dvm-group-body">
                                        <div class="dvm-path"><code id="dvmDirPath">读取中…</code></div>
                                        <div class="dvm-meta-line">来源：<span class="dvm-badge" id="dvmDirSource">读取中…</span></div>
                                        <div id="dvmDirNotes"></div>
                                        <div class="dvm-actions">
                                            <button class="dvm-btn dvm-btn-secondary dvm-btn-sm" type="button" id="dvmDirCopy">复制路径</button>
                                            <button class="dvm-btn dvm-btn-secondary dvm-btn-sm" type="button" id="dvmDirOpen">打开目录</button>
                                        </div>
                                    </div>
                                    <div class="dvm-loading"><span class="dvm-spinner-mini"></span> 读取中…</div>
                                </div>

                                <div class="dvm-group">
                                    <div class="dvm-group-head">
                                        <span class="dvm-group-title">配置文件</span>
                                        <span class="dvm-badge">仅元信息</span>
                                    </div>
                                    <div class="dvm-group-body" id="dvmFileList"></div>
                                    <div class="dvm-loading"><span class="dvm-spinner-mini"></span> 读取中…</div>
                                </div>

                                <div class="dvm-group">
                                    <div class="dvm-group-head">
                                        <span class="dvm-group-title">便携模式</span>
                                        <span class="dvm-badge" id="dvmPortableBadge">读取中…</span>
                                    </div>
                                    <div class="dvm-group-body">
                                        <div class="dvm-path"><code id="dvmPortablePath">读取中…</code></div>
                                        <div class="dvm-foot-hint">在应用根目录放置空文件 <code>portable.flag</code> 后，配置读写切换到应用目录；删除该文件后回到系统默认目录。切换只影响之后的读写，不会自动搬迁已有文件。</div>
                                        <div id="dvmPortableNotes"></div>
                                    </div>
                                    <div class="dvm-loading"><span class="dvm-spinner-mini"></span> 读取中…</div>
                                </div>

                                <div class="dvm-group">
                                    <div class="dvm-group-head">
                                        <span class="dvm-group-title">最近一次配置迁移</span>
                                        <span class="dvm-badge" id="dvmMigBadge">读取中…</span>
                                    </div>
                                    <div class="dvm-group-body">
                                        <div id="dvmMigBody"></div>
                                        <div class="dvm-foot-hint">旧文件已重命名为 <code>*.bak</code> 保留在原目录，不会被删除。</div>
                                    </div>
                                    <div class="dvm-loading"><span class="dvm-spinner-mini"></span> 读取中…</div>
                                </div>

                                <div class="dvm-group">
                                    <div class="dvm-group-head">
                                        <span class="dvm-group-title">本机删除备份</span>
                                        <span class="dvm-badge" id="dvmBkBadge">读取中…</span>
                                    </div>
                                    <div class="dvm-group-body">
                                        <div class="dvm-summary" id="dvmBkSummary">读取中…</div>
                                        <div id="dvmBkUnknown"></div>
                                        <div id="dvmBkEmpty"></div>
                                        <div class="dvm-actions">
                                            <button class="dvm-btn dvm-btn-secondary dvm-btn-sm" type="button" id="dvmBkOpen">打开备份目录</button>
                                        </div>
                                        <div class="dvm-foot-hint">单条删除请到『管理 → 删除备份』操作。</div>
                                    </div>
                                    <div class="dvm-loading"><span class="dvm-spinner-mini"></span> 读取中…</div>
                                </div>
                            </div>

                            <div class="dvm-error-block" id="dvmDataError">
                                <div class="dvm-error-title">读取配置与备份信息失败</div>
                                <div id="dvmDataErrorText"></div>
                                <div class="dvm-actions">
                                    <button class="dvm-btn dvm-btn-secondary dvm-btn-sm" type="button" id="dvmDataRetry">重试</button>
                                </div>
                            </div>
                        </div>
                        <div class="dvm-settings-pane" data-pane="about">
                            <div class="dvm-group-title">版本信息</div>
                            <div class="gate-banner" id="dvmGateBanner" style="display:none">
                                <span class="gb-ic">⚠</span>
                                <span><b>v1.4.0 的检查更新可能失败，请手动下载 v1.4.1。</b>
                                修复检查更新超时缺陷，并新增查询片段 / 预设 / 查询报告、本地 Chart.js 与更新失败诊断。
                                升级不会删除已保存的连接、配置与本地数据。
                                <button class="btn-link" id="dvmGateLink" type="button">查看升级指引</button></span>
                            </div>
                            <div class="dvm-about-row">
                                <div>
                                    <div class="dvm-about-version">${opts.appName} <span class="dvm-version-tag">v-</span></div>
                                    <div class="dvm-update-status">${DEFAULT_CHECK_MSG}</div>
                                </div>
                                <button class="dvm-btn dvm-btn-secondary dvm-check-btn">检查更新</button>
                            </div>
                            <div id="dvmUpdateError" style="display:none"></div>
                            <div class="dvm-group-title">链接</div>
                            <div class="dvm-link-list">${linksHtml}</div>
                        </div>
                    </div>
                </div>
            </div>`;
        document.body.appendChild(root);
    }

    /* ---------------- 事件绑定 ---------------- */
    function bindEvents() {
        // 关闭：右上角按钮 / 点击遮罩空白处
        root.querySelector('.dvm-settings-close').onclick = close;
        root.addEventListener('click', e => { if (e.target === root) close(); });

        // 左侧导航切换
        root.querySelectorAll('.dvm-settings-nav-item').forEach(btn =>
            btn.onclick = () => switchTab(btn.dataset.tab));

        // 主题选项卡片：点击即写入偏好并持久化，订阅后即时生效
        root.querySelectorAll('.dvm-theme-option').forEach(optBtn =>
            optBtn.onclick = () => setTheme(optBtn.dataset.themeValue));

        // 检查更新
        root.querySelector('.dvm-check-btn').onclick = checkUpdate;
        const gateLink = root.querySelector('#dvmGateLink');
        if (gateLink) {
            gateLink.onclick = () => {
                const url = `https://github.com/${opts.repo || 'dqget/DashVector-Manager'}/releases`;
                openManualDownload(url, root.querySelector('.dvm-settings-pane[data-pane="about"]'));
            };
        }

        // 数据与配置
        root.querySelector('#dvmDirRefresh').onclick = loadDataConfig;
        root.querySelector('#dvmDataRetry').onclick = loadDataConfig;
        root.querySelector('#dvmDirCopy').onclick = copyConfigPath;
        root.querySelector('#dvmDirOpen').onclick = () => openConfigDir('config');
        root.querySelector('#dvmBkOpen').onclick = () => openConfigDir('backups');

        // 外部链接
        root.querySelectorAll('.dvm-link-item').forEach(btn =>
            btn.onclick = () => openExternalLink(btn));
    }

    /* ---------------- 渲染 ---------------- */
    function switchTab(tab) {
        root.querySelectorAll('.dvm-settings-nav-item').forEach(b =>
            b.classList.toggle('active', b.dataset.tab === tab));
        root.querySelectorAll('.dvm-settings-pane').forEach(p =>
            p.classList.toggle('active', p.dataset.pane === tab));
        // 每次进入「数据与配置」都重新请求，不做前端缓存
        if (tab === 'data') loadDataConfig();
    }

    function renderThemeCards() {
        const cur = store.get('theme');
        root.querySelectorAll('.dvm-theme-option').forEach(o =>
            o.classList.toggle('active', o.dataset.themeValue === cur));
    }

    function renderVersion() {
        const v = safeCall(opts.version);
        root.querySelector('.dvm-version-tag').textContent =
            (v === undefined || v === null || v === '') ? 'v-' : (String(v).startsWith('v') ? v : 'v' + v);
    }

    /** 渲染检查更新按钮与状态文案（idle / 最新 / 新版本 / 错误） */
    function renderUpdateStatus() {
        const statusEl = root.querySelector('.dvm-update-status');
        const btn = root.querySelector('.dvm-check-btn');
        const gate = root.querySelector('#dvmGateBanner');
        const errorWrap = root.querySelector('#dvmUpdateError');
        const currentVersion = String(safeCall(opts.version) || '');
        if (gate) gate.style.display = currentVersion === '1.4.0' ? 'flex' : 'none';

        btn.disabled = false;
        btn.textContent = '检查更新';
        btn.onclick = checkUpdate;
        if (errorWrap) {
            errorWrap.style.display = 'none';
            errorWrap.innerHTML = '';
        }

        if (!lastUpdateResult) {
            statusEl.className = 'dvm-update-status';
            statusEl.textContent = DEFAULT_CHECK_MSG;
        } else if (lastUpdateResult.error) {
            const data = lastUpdateResult.data || {};
            statusEl.className = 'dvm-update-status err';
            statusEl.textContent = `检查失败 · ${data.error_code || 'unknown'}`;
            btn.textContent = '重试';
            if (errorWrap) {
                errorWrap.style.display = 'block';
                errorWrap.innerHTML = updateErrorCardHtml(data);
                bindUpdateErrorActions(errorWrap, data);
            }
        } else if (!lastUpdateResult.data.has_update) {
            statusEl.className = 'dvm-update-status ok';
            statusEl.textContent = `已是最新版本 (v${lastUpdateResult.data.latest_version})`;
        } else {
            const data = lastUpdateResult.data;
            statusEl.className = 'dvm-update-status new';
            statusEl.textContent = `发现新版本 v${data.latest_version}（当前 v${data.current_version}）`;
            btn.textContent = '去更新';
            btn.onclick = () => safeCall(opts.onGoUpdate, data);
        }
    }

    function updateErrorCardHtml(data) {
        const retryable = data.retryable !== false;
        const code = data.error_code || 'unknown';
        const manualUrl = data.manual_download_url ||
            `https://github.com/${opts.repo || 'dqget/DashVector-Manager'}/releases`;
        const message = data.error || '检查更新失败，请稍后重试。';
        const source = data.update_source || '';
        const checkedAt = String(data.checked_at || '').replace('T', ' ').replace(/([+-]\d\d:\d\d|Z)$/, '');
        return `<div class="update-error-card">
            <div class="uec-head">
                <span class="uec-dot"></span>
                <span class="uec-title">检查更新失败</span>
                <code class="uec-code">${escData(code)}</code>
                <span class="tag ${retryable ? 'tag-orange' : 'tag-gray'}">${retryable ? '可重试' : '不可重试'}</span>
            </div>
            <p class="uec-msg">${escData(message)}</p>
            <dl class="uec-meta">
                <div><dt>当前版本</dt><dd>v${escData(data.current_version || '')}</dd></div>
                <div><dt>更新源</dt><dd>${escData(source)}</dd></div>
                <div><dt>上次检查</dt><dd>${escData(checkedAt || '—')}</dd></div>
                <div><dt>手动下载</dt><dd>${escData(manualUrl)}</dd></div>
            </dl>
            <div class="uec-actions">
                ${retryable ? '<button class="dvm-btn dvm-btn-secondary" type="button" data-uec-retry>↻ 重试</button>' : ''}
                <button class="dvm-btn dvm-btn-primary" type="button" data-uec-manual>↓ 手动下载</button>
                <button class="dvm-btn dvm-btn-secondary" type="button" data-uec-diag>⧉ 复制诊断信息</button>
            </div>
        </div>`;
    }

    function bindUpdateErrorActions(container, data) {
        const manualUrl = data.manual_download_url ||
            `https://github.com/${opts.repo || 'dqget/DashVector-Manager'}/releases`;
        const retryBtn = container.querySelector('[data-uec-retry]');
        if (retryBtn) retryBtn.onclick = checkUpdate;
        const manualBtn = container.querySelector('[data-uec-manual]');
        if (manualBtn) manualBtn.onclick = () => openManualDownload(manualUrl, container);
        const diagBtn = container.querySelector('[data-uec-diag]');
        if (diagBtn) diagBtn.onclick = () => copyDiagnostics(data);
    }

    async function openManualDownload(url, container) {
        try {
            await opts.api.post('/api/open_url', { url });
            safeCall(opts.toast, '已在系统浏览器中打开下载页', 'success');
        } catch (e) {
            safeCall(opts.toast, `打开失败：${e.message}。可手动复制下方地址访问`, 'error');
            let fallback = container.querySelector('.uec-url');
            if (!fallback) {
                fallback = document.createElement('div');
                fallback.className = 'uec-url';
                fallback.innerHTML = `<input readonly value="${escData(url)}">
                    <button class="dvm-btn dvm-btn-secondary dvm-btn-sm" type="button">复制链接</button>
                    <div class="form-hint" style="color:var(--warning);width:100%">无法自动打开系统浏览器，请手动复制上方地址访问。</div>`;
                const host = container.querySelector('.update-error-card') || container;
                host.appendChild(fallback);
                fallback.querySelector('button').onclick = async () => {
                    const ok = await writeClipboard(url);
                    safeCall(opts.toast, ok ? '下载地址已复制' : '复制失败，请手动选择地址', ok ? 'success' : 'error');
                    if (!ok) fallback.querySelector('input').select();
                };
            }
            const input = fallback.querySelector('input');
            if (input) input.select();
        }
    }

    function fallbackDiagnosticsText(data) {
        const version = String(safeCall(opts.version) || '');
        const platformText = `${navigator.platform || 'unknown'} · ${navigator.userAgent ? navigator.userAgent.split(' ').slice(0, 2).join(' ') : ''}`;
        const checked = String((data && data.checked_at) || '').replace('T', ' ').replace(/([+-]\d\d:\d\d|Z)$/, '');
        return [
            `DashVector-Manager v${version}`,
            platformText,
            `更新源 ${(data && data.update_source) || ''}`,
            `上次检查 ${checked || '—'} · ${(data && data.error_code) || 'unknown'}`,
            (data && data.error) || '',
        ].filter(Boolean).join('\n');
    }

    /** 复制诊断信息：优先接口，失败回退最小信息；剪贴板失败时提供可手动选择的文本框 */
    async function copyDiagnostics(data) {
        let text = '';
        let fallback = false;
        try {
            const diag = await opts.api.get('/api/diagnostics');
            text = JSON.stringify(diag, null, 2);
        } catch (e) {
            fallback = true;
            text = fallbackDiagnosticsText(data);
            safeCall(opts.toast, '诊断接口不可用，已复制基础信息', 'info');
        }
        const ok = await writeClipboard(text);
        if (ok) {
            safeCall(opts.toast, fallback ? '诊断接口不可用，已复制基础信息' : '诊断信息已复制', fallback ? 'info' : 'success');
            return;
        }
        showDiagnosticsFallback(text);
    }

    function showDiagnosticsFallback(text) {
        const overlay = document.createElement('div');
        overlay.className = 'dvm-overlay show';
        overlay.style.zIndex = 1002;
        overlay.innerHTML = `<div class="dvm-diag-modal">
            <div class="dvm-diag-head">
                <span class="dvm-diag-title">诊断信息</span>
                <button class="dvm-settings-close" type="button">×</button>
            </div>
            <div class="dvm-diag-body">
                <div class="dvm-note warn"><span class="ic">⚠</span><span>复制失败：剪贴板不可用，请手动选择文本。</span></div>
                <textarea readonly class="dvm-diag-textarea"></textarea>
                <div class="form-hint">输入框只读，点击即可全选；内容仅保存在本机，不会上传。</div>
            </div>
            <div class="dvm-diag-foot">
                <button class="dvm-btn dvm-btn-secondary" type="button" data-diag-close>关闭</button>
                <button class="dvm-btn dvm-btn-primary" type="button" data-diag-copy>重新复制</button>
            </div>
        </div>`;
        document.body.appendChild(overlay);
        const textarea = overlay.querySelector('textarea');
        textarea.value = text;
        textarea.focus();
        textarea.select();
        const close = () => overlay.remove();
        overlay.querySelector('.dvm-settings-close').onclick = close;
        overlay.querySelector('[data-diag-close]').onclick = close;
        overlay.onclick = e => { if (e.target === overlay) close(); };
        overlay.querySelector('[data-diag-copy]').onclick = async () => {
            textarea.focus();
            textarea.select();
            const ok = await writeClipboard(text);
            safeCall(opts.toast, ok ? '诊断信息已复制' : '复制失败，请手动选择文本', ok ? 'success' : 'error');
        };
    }

    /** 检查更新：按钮进入加载态，结果就地展示（错误内联展示，不弹 toast） */
    async function checkUpdate() {
        const statusEl = root.querySelector('.dvm-update-status');
        const btn = root.querySelector('.dvm-check-btn');
        btn.disabled = true;
        btn.innerHTML = '<span class="dvm-spinner-mini"></span> 检查中';
        statusEl.className = 'dvm-update-status';
        statusEl.textContent = '正在检查更新...';
        try {
            lastUpdateResult = { data: await opts.api.get('/api/check_update') };
        } catch (e) {
            lastUpdateResult = { error: e.message || String(e), data: e.data || {} };
        }
        renderUpdateStatus();
    }

    /** 外部链接按钮：加载态指示 + 异常兜底（失败时给出可手动访问的地址） */
    async function openExternalLink(btn) {
        const url = btn.dataset.url;
        const label = btn.querySelector('.dvm-link-label');
        const original = label.innerHTML;
        btn.disabled = true;
        label.innerHTML = '<span class="dvm-spinner-mini"></span> 正在打开...';
        try {
            await opts.api.post('/api/open_url', { url });
            safeCall(opts.toast, '已在系统浏览器中打开', 'success');
        } catch (e) {
            safeCall(opts.toast, `打开失败：${e.message}。可手动访问 ${url}`, 'error');
        } finally {
            btn.disabled = false;
            label.innerHTML = original;
        }
    }

    /* ---------------- 数据与配置页 ---------------- */
    let dataInfo = null;
    let dataRequestSeq = 0;

    function escData(value) {
        return String(value === null || value === undefined ? '' : value)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    /** 与设置页共用的字节格式：<1KB 显示 N B，<1MB 显示 N.N KB，其余 N.N MB */
    function formatDataBytes(bytes) {
        if (bytes === null || bytes === undefined || bytes === '') return '—';
        const value = Number(bytes);
        if (!Number.isFinite(value) || value < 0) return '—';
        if (value < 1024) return `${Math.round(value)} B`;
        if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
        return `${(value / (1024 * 1024)).toFixed(1)} MB`;
    }

    function formatDataTime(value) {
        if (!value) return '—';
        return String(value).replace('T', ' ').replace(/([+-]\d\d:\d\d|Z)$/, '');
    }

    function dataNoteHtml(type, text) {
        const icon = type === 'err' || type === 'warn' ? '⚠' : 'ℹ';
        return `<div class="dvm-note ${type}"><span class="ic">${icon}</span><span>${text}</span></div>`;
    }

    function setDataLoading(loading) {
        const pane = root.querySelector('#dvmDataPane');
        pane.classList.toggle('is-loading', loading);
        if (loading) pane.classList.remove('is-error');
        pane.querySelectorAll('button').forEach(btn => { btn.disabled = loading; });
    }

    function showDataError(message) {
        const pane = root.querySelector('#dvmDataPane');
        pane.classList.remove('is-loading');
        pane.classList.add('is-error');
        pane.querySelectorAll('button').forEach(btn => { btn.disabled = false; });
        root.querySelector('#dvmDataErrorText').textContent = `无法读取配置信息：${message}`;
    }

    function renderDirGroup(data) {
        const directory = data.directory || '';
        root.querySelector('#dvmDirPath').textContent = directory || '—';
        root.querySelector('#dvmDirSource').textContent = data.source_label || '来源未知';

        const notes = [];
        if (!data.directory_exists) {
            notes.push(dataNoteHtml('warn', '目录尚未创建，将在首次保存连接或写入备份时自动创建。'));
        } else if (!data.writable) {
            notes.push(dataNoteHtml('err', '当前目录不可写，保存连接和写入备份会失败。'));
        }
        const portable = data.portable || {};
        if (portable.exists && portable.shadowed_by) {
            const text = portable.shadowed_by === 'override'
                ? '已检测到 portable.flag，但当前被显式指定的目录覆盖，未生效。'
                : '已检测到 portable.flag，但当前被环境变量 DVM_CONFIG_DIR 覆盖，未生效。';
            notes.push(dataNoteHtml('warn', text));
        }
        root.querySelector('#dvmDirNotes').innerHTML = notes.join('');
        root.querySelector('#dvmDirOpen').disabled = !data.directory_exists;
    }

    function renderFileGroup(data) {
        const files = Array.isArray(data.files) ? data.files : [];
        const html = files.map(file => {
            let badge = '未创建';
            let badgeClass = '';
            if (file.exists && !file.readable) {
                badge = '无法读取';
                badgeClass = 'err';
            } else if (file.exists) {
                badge = '已存在';
                badgeClass = 'ok';
            }
            const showMeta = file.exists && file.readable;
            const sizeText = showMeta ? formatDataBytes(file.size) : '—';
            const timeText = showMeta ? formatDataTime(file.modified_at) : '—';
            return `<div class="dvm-file-row">
                <div class="dvm-file-name"><code>${escData(file.name)}</code><span class="dvm-badge ${badgeClass}">${badge}</span></div>
                <div class="dvm-file-meta">${sizeText} · ${timeText}</div>
            </div>`;
        }).join('');
        root.querySelector('#dvmFileList').innerHTML = html
            + '<div class="dvm-note warn">连接与 Embedding 凭据以明文保存在此目录，请勿提交到版本库或对外共享。</div>'
            + '<div class="dvm-foot-hint">这里只读取文件名、大小与修改时间，不读取也不展示文件内容。</div>';
    }

    function renderPortableGroup(data) {
        const portable = data.portable || {};
        root.querySelector('#dvmPortablePath').textContent = portable.path || '—';
        const badge = root.querySelector('#dvmPortableBadge');
        badge.textContent = portable.exists ? '已启用' : '未启用';
        badge.className = 'dvm-badge ' + (portable.exists
            ? (portable.shadowed_by ? 'warn' : 'ok')
            : '');
        const notes = [];
        if (portable.exists && portable.shadowed_by) {
            notes.push(dataNoteHtml('warn', portable.shadowed_by === 'override'
                ? '已启用便携模式，但被显式指定的目录覆盖，实际未生效。'
                : '已启用便携模式，但被环境变量 DVM_CONFIG_DIR 覆盖，实际未生效。'));
        }
        notes.push(`<div class="dvm-foot-hint">当前解析到的配置目录：<code>${escData(data.directory || '')}</code></div>`);
        root.querySelector('#dvmPortableNotes').innerHTML = notes.join('');
    }

    function renderMigrationGroup(data) {
        const migration = data.migration || {};
        const badge = root.querySelector('#dvmMigBadge');
        const body = root.querySelector('#dvmMigBody');
        const items = Array.isArray(migration.items) ? migration.items : [];

        if (migration.error) {
            badge.className = 'dvm-badge err';
            badge.textContent = '迁移失败';
            body.innerHTML = dataNoteHtml('err', `迁移检查失败：${escData(migration.error)}`)
                + `<div class="dvm-foot-hint">配置目录：<code>${escData(data.directory || '')}</code></div>`;
            return;
        }
        if (!migration.checked) {
            badge.className = 'dvm-badge warn';
            badge.textContent = '未检查';
            body.innerHTML = dataNoteHtml('warn', '本次启动未执行迁移检查（服务以嵌入方式启动）。');
            return;
        }
        if (migration.portable_skipped) {
            badge.className = 'dvm-badge info';
            badge.textContent = '已跳过';
            body.innerHTML = '<div class="dvm-summary">当前为便携模式，新旧目录相同，已跳过迁移。</div>';
            return;
        }
        badge.className = 'dvm-badge ok';
        badge.textContent = '已检查';
        if (!items.length) {
            body.innerHTML = '<div class="dvm-summary">本次启动未发现需要迁移的旧配置（应用目录中没有 connections.json / embeddings.json）。</div>';
            return;
        }
        const rows = items.map(item => {
            const action = item.action === 'kept_new'
                ? ['保留新目录文件，旧文件已备份', 'warn']
                : ['已复制到配置目录', 'ok'];
            return `<tr><td><code>${escData(item.file)}</code></td><td><span class="dvm-badge ${action[1]}">${action[0]}</span></td></tr>`;
        }).join('');
        body.innerHTML = `<table class="dvm-mini-table"><thead><tr><th>文件名</th><th>处理结果</th></tr></thead><tbody>${rows}</tbody></table>`
            + (migration.legacy_dir
                ? `<div class="dvm-foot-hint">旧文件已重命名为 <code>*.bak</code> 保留在原目录：<code>${escData(migration.legacy_dir)}</code>，不会被删除。</div>`
                : '');
    }

    function renderBackupGroup(data) {
        const backups = data.backups || {};
        const count = Number(backups.count) || 0;
        const unknown = Number(backups.unknown_size_count) || 0;
        const badge = root.querySelector('#dvmBkBadge');
        badge.textContent = `${count} 个`;
        const summary = root.querySelector('#dvmBkSummary');
        const unknownEl = root.querySelector('#dvmBkUnknown');
        const emptyEl = root.querySelector('#dvmBkEmpty');

        if (count === 0) {
            summary.innerHTML = '共 <b>0</b> 个备份';
            emptyEl.innerHTML = '<div class="dvm-foot-hint">还没有删除备份。删除文档时会先把完整文档写入此目录。</div>';
        } else {
            const totalText = `合计 <b>${formatDataBytes(backups.total_size)}</b>`
                + (unknown ? `（另有 ${unknown} 个文件大小未知）` : '');
            summary.innerHTML = `共 <b>${count}</b> 个备份 · ${totalText} · 最近 ${formatDataTime(backups.latest_created_at)}`;
            emptyEl.innerHTML = '';
        }
        unknownEl.innerHTML = unknown && count > 0
            ? `<div class="dvm-foot-hint">另有 ${unknown} 个文件大小未知，未计入合计。</div>`
            : '';
        if (!backups.exists) {
            unknownEl.innerHTML += '<div class="dvm-foot-hint">备份目录尚未创建</div>';
        }
        root.querySelector('#dvmBkOpen').disabled = !backups.exists;
    }

    function renderDataInfo(data) {
        dataInfo = data;
        renderDirGroup(data);
        renderFileGroup(data);
        renderPortableGroup(data);
        renderMigrationGroup(data);
        renderBackupGroup(data);
    }

    async function loadDataConfig() {
        const seq = ++dataRequestSeq;
        setDataLoading(true);
        try {
            const data = await opts.api.get('/api/config/info');
            if (seq !== dataRequestSeq) return;
            setDataLoading(false);
            renderDataInfo(data);
        } catch (e) {
            if (seq !== dataRequestSeq) return;
            dataInfo = null;
            showDataError(e.message || String(e));
        }
    }

    async function writeClipboard(text) {
        try {
            if (navigator.clipboard && window.isSecureContext) {
                await navigator.clipboard.writeText(text);
                return true;
            }
            const area = document.createElement('textarea');
            area.value = text;
            area.style.position = 'fixed';
            area.style.opacity = '0';
            document.body.appendChild(area);
            area.select();
            const ok = document.execCommand('copy');
            area.remove();
            return ok !== false;
        } catch (e) {
            return false;
        }
    }

    async function copyConfigPath() {
        const path = (dataInfo && dataInfo.directory) || '';
        if (!path) {
            safeCall(opts.toast, '配置目录路径尚未读取完成', 'error');
            return;
        }
        const ok = await writeClipboard(path);
        if (ok) safeCall(opts.toast, '已复制配置目录路径', 'success');
        else safeCall(opts.toast, '复制失败，请手动选择配置目录路径', 'error');
    }

    async function openConfigDir(target) {
        const path = target === 'backups'
            ? ((dataInfo && dataInfo.backups && dataInfo.backups.directory) || '')
            : ((dataInfo && dataInfo.directory) || '');
        try {
            await opts.api.post('/api/config/open_dir', { target });
            safeCall(opts.toast, '已在文件管理器中打开', 'success');
        } catch (e) {
            const message = e.message || String(e);
            const hint = path && !message.includes(path) ? `；请手动打开 ${path}` : '';
            safeCall(opts.toast, `${message}${hint}`, 'error');
        }
    }

    /* ---------------- 开放接口 ---------------- */
    function open(tab) {
        switchTab(tab || 'appearance');
        renderThemeCards();
        renderVersion();
        renderUpdateStatus();
        root.classList.add('show');
    }

    function close() {
        root.classList.remove('show');
    }

    function init(options) {
        opts = Object.assign({
            appName: document.title || '',
            version: () => '',
            links: [],
            onGoUpdate: null,
            onThemeChange: null,
            toast: null,
            api: defaultApi(),
        }, options);

        store.load();

        // 系统主题变化时，"跟随系统"模式实时响应
        media = window.matchMedia('(prefers-color-scheme: dark)');
        media.addEventListener('change', () => {
            if (store.get('theme') === 'system') applyTheme(true);
        });
        // 任何主题偏好变化（含首次设置）都即时生效
        store.subscribe('theme', () => applyTheme(true));

        buildDom();
        bindEvents();
        applyTheme(false);   // 启动时对齐（theme-early.js 已提前应用，此处不加动画）
    }

    return {
        init,
        open,
        close,
        store,
        getTheme: () => store.get('theme'),
        setTheme,
        themeEffective,
    };
})();
