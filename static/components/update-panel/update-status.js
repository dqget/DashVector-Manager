/**
 * ============================================================
 * DVMUpdateStatus - 自动更新浮窗的纯状态推导
 * ============================================================
 *
 * 不依赖 DOM，可被浏览器与 node（单元测试）共同加载。
 * 后端状态机保持不变，前端只按现有字段推导展示状态：
 *   - downloading 且 progress >= 100  -> verifying（校验中）
 *   - 进度回落（低于本轮峰值）        -> retrying（重试中）
 *   - downloading / downloaded / applying 之外的错误按文案归类
 *
 * 输入：{ checking, check, progress, previousProgress }
 *   check:    /api/check_update 的返回（含 auto_update_reason / asset_size）
 *   progress: /api/download_progress 的返回（含字节数）
 * 输出：{ phase, errorKind, latestVersion, currentVersion, percent,
 *         downloadedBytes, totalBytes, error, manualOnly, reason }
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    if (root) root.DVMUpdateStatus = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
    'use strict';

    /** 失败文案归类：只认四类（网络超时 / 403 限流 / 校验不通过 / 目录只读） */
    /** error_code -> 已有四类展示（缺失时回退正则） */
    function classifyUpdateErrorCode(code) {
        switch (String(code || '')) {
            case 'network_error':
            case 'invalid_response':
            case 'unknown':
                return 'network';
            case 'rate_limited':
                return 'rate_limit';
            case 'checksum':
                return 'checksum';
            case 'readonly_dir':
            case 'readonly':
                return 'readonly';
            case 'not_found':
                return 'not_found';
            case 'upstream_error':
                return 'upstream';
            case 'invalid_source':
                return 'invalid_source';
            default:
                return null;
        }
    }

    function classifyUpdateError(text) {
        const value = String(text === null || text === undefined ? '' : text);
        // 只读目录优先：其文案里可能同时出现"下载失败"等词
        if (/目录不可写|不可写|无法写入|只读|磁盘已满|permission denied|EACCES|read-?only/i.test(value)) {
            return 'readonly';
        }
        if (/403|限流|rate.?limit|too many requests/i.test(value)) {
            return 'rate_limit';
        }
        if (/校验|sha256|哈希|digest|MZ|有效.{0,4}可执行|大小不符/i.test(value)) {
            return 'checksum';
        }
        return 'network';
    }

    function toNumber(value) {
        const num = Number(value);
        return Number.isFinite(num) ? num : 0;
    }

    function deriveUpdateState(input) {
        const src = input || {};
        const check = src.check || null;
        const progress = src.progress || null;

        const state = {
            phase: 'idle',
            errorKind: null,
            latestVersion: (check && check.latest_version) || '',
            currentVersion: (check && check.current_version) || '',
            percent: null,
            downloadedBytes: 0,
            totalBytes: 0,
            error: '',
            errorCode: null,
            manualOnly: false,
            reason: (check && check.auto_update_reason) || null,
        };

        // 后台下载状态优先：一旦开始下载，检查结果不再决定展示
        if (progress && progress.status === 'error') {
            const error = progress.error || '';
            return Object.assign(state, {
                phase: 'error',
                error: error,
                errorCode: progress.error_code || null,
                errorKind: classifyUpdateErrorCode(progress.error_code) ||
                    classifyUpdateError(error),
                downloadedBytes: toNumber(progress.downloaded_bytes),
                totalBytes: toNumber(progress.total_bytes),
            });
        }
        if (progress && (progress.status === 'downloaded' || progress.status === 'applying')) {
            const size = toNumber(progress.downloaded_bytes) ||
                toNumber(progress.total_bytes) || toNumber(check && check.asset_size);
            return Object.assign(state, {
                phase: 'awaiting_restart',
                percent: 100,
                downloadedBytes: size,
                totalBytes: toNumber(progress.total_bytes) || size,
            });
        }
        if (progress && progress.status === 'downloading') {
            const percent = Number(progress.progress);
            const known = Number.isFinite(percent) && percent >= 0;
            const previous = Number(src.previousProgress);
            const prevKnown = Number.isFinite(previous) && previous >= 0;
            const bytes = {
                percent: known ? percent : null,
                downloadedBytes: toNumber(progress.downloaded_bytes),
                totalBytes: toNumber(progress.total_bytes),
            };
            if (known && percent >= 100) {
                return Object.assign(state, bytes, { phase: 'verifying' });
            }
            // 进度回落到本轮峰值以下：后端正在自动重试
            if (known && prevKnown && previous > percent) {
                return Object.assign(state, bytes, { phase: 'retrying' });
            }
            return Object.assign(state, bytes, { phase: 'downloading' });
        }

        if (src.checking) {
            return Object.assign(state, { phase: 'checking' });
        }
        if (check && check.error) {
            return Object.assign(state, {
                phase: 'error',
                error: check.error,
                errorCode: check.error_code || null,
                errorKind: classifyUpdateErrorCode(check.error_code) ||
                    classifyUpdateError(check.error),
            });
        }
        if (check && check.has_update) {
            if (!check.can_auto_update) {
                const reason = check.auto_update_reason || 'unsupported_platform';
                state.reason = reason;
                state.manualOnly = true;
                if (reason === 'readonly_dir') {
                    return Object.assign(state, {
                        phase: 'error',
                        errorKind: 'readonly',
                    });
                }
                if (reason === 'macos_manual') {
                    return Object.assign(state, { phase: 'manual' });
                }
                return Object.assign(state, { phase: 'available' });
            }
            return Object.assign(state, { phase: 'available' });
        }
        if (check && check.has_update === false) {
            return Object.assign(state, { phase: 'latest' });
        }
        return state;
    }

    return { classifyUpdateError: classifyUpdateError, classifyUpdateErrorCode: classifyUpdateErrorCode, deriveUpdateState: deriveUpdateState };
});
