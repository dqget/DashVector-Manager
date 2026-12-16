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
                        <div class="dvm-settings-pane" data-pane="about">
                            <div class="dvm-group-title">版本信息</div>
                            <div class="dvm-about-row">
                                <div>
                                    <div class="dvm-about-version">${opts.appName} <span class="dvm-version-tag">v-</span></div>
                                    <div class="dvm-update-status">${DEFAULT_CHECK_MSG}</div>
                                </div>
                                <button class="dvm-btn dvm-btn-primary dvm-check-btn">检查更新</button>
                            </div>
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
        btn.disabled = false;
        btn.textContent = '检查更新';

        if (!lastUpdateResult) {
            statusEl.className = 'dvm-update-status';
            statusEl.textContent = DEFAULT_CHECK_MSG;
        } else if (lastUpdateResult.error) {
            statusEl.className = 'dvm-update-status err';
            statusEl.textContent = `检查失败：${lastUpdateResult.error}`;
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
        if (!lastUpdateResult || lastUpdateResult.error || !lastUpdateResult.data.has_update) {
            btn.onclick = checkUpdate;
        }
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
            lastUpdateResult = { error: e.message || String(e) };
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
