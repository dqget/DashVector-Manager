/**
 * DVMSettings 组件 - 主题防闪白脚本
 * 在 <head> 中同步加载：渲染前读取持久化主题偏好并设置 <html data-theme>，
 * 避免暗色模式刷新时出现白色闪烁。存储键与 settings.js 的 SettingsStore 一致。
 *
 * 使用：<script src="/static/components/settings/theme-early.js"></script>
 */
(function () {
    'use strict';
    try {
        var pref = JSON.parse(localStorage.getItem('app_settings') || '{}').theme || 'system';
        var dark = pref === 'dark' ||
            (pref === 'system' && window.matchMedia('(prefers-color-scheme: dark)').matches);
        document.documentElement.dataset.theme = dark ? 'dark' : 'light';
    } catch (e) {
        document.documentElement.dataset.theme = 'light';
    }
})();
