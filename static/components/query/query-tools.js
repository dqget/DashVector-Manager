/**
 * ============================================================
 * DVMQueryTools - 查询交付纯函数（片段 / 报告 / 预设）
 * ============================================================
 *
 * 不依赖 DOM、不读写 localStorage、不发请求；浏览器与 Node 共用。
 * 相同输入必须产生完全相同的输出，便于单测与报告复现。
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    if (root) root.DVMQueryTools = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
    'use strict';

    const PRESET_STORAGE_KEY = 'dvm.queryPresets.v1';
    const PRESET_MAX_PER_COLLECTION = 20;
    const PRESET_MAX_TOTAL_BYTES = 512 * 1024;
    const PRESET_MAX_VECTOR_BYTES = 128 * 1024;
    const PRESET_MAX_NAME = 40;
    const FILTER_MAX_LENGTH = 4096;
    const FILTER_MAX_CONDITIONS = 20;
    const VECTOR_MAX_DIMENSION = 4096;
    const DEFAULT_SDK_VERSION = '1.0.23';

    /* ---------------- 通用转义 / 格式化 ---------------- */

    /** JSON 双引号字面量同时是合法 Python 字符串字面量：引号、反斜杠、换行都会转义 */
    function quote(value) {
        return JSON.stringify(String(value === null || value === undefined ? '' : value));
    }

    function utf8Bytes(text) {
        let bytes = 0;
        for (const ch of String(text)) {
            const code = ch.codePointAt(0);
            if (code <= 0x7f) bytes += 1;
            else if (code <= 0x7ff) bytes += 2;
            else if (code <= 0xffff) bytes += 3;
            else bytes += 4;
        }
        return bytes;
    }

    function isFiniteNumber(value) {
        return typeof value === 'number' && Number.isFinite(value);
    }

    function isPresent(value) {
        if (value === null || value === undefined || value === '') return false;
        if (Array.isArray(value)) return value.length > 0;
        return true;
    }

    function formatNumber(value) {
        if (Number.isInteger(value)) return String(value);
        const text = String(Number(value.toPrecision(12)));
        return text === '-0' ? '0' : text;
    }

    /** 向量字面量：每行 8 个数字，缩进 8 空格，末尾保留逗号 */
    function formatVectorLiteral(vector) {
        const values = vector.map(formatNumber);
        const rows = [];
        for (let i = 0; i < values.length; i += 8) {
            rows.push('        ' + values.slice(i, i + 8).join(', ') + ',');
        }
        return '[\n' + rows.join('\n') + '\n    ]';
    }

    function embeddingInfo(input) {
        const raw = input && input.embedding_model;
        if (typeof raw === 'string') return { name: raw, model: raw, provider: null };
        if (raw && typeof raw === 'object') {
            const model = raw.model || raw.name || '';
            return {
                name: raw.name || model,
                model: model,
                provider: raw.provider || null,
            };
        }
        return { name: '', model: '', provider: null };
    }

    function snippetInputInvalid(input) {
        const errors = [];
        if (!input || typeof input !== 'object') return ['缺少查询参数'];
        if (!input.collection || typeof input.collection !== 'string') {
            errors.push('缺少集合名');
        }
        const mode = input.mode;
        if (!['vector', 'id', 'text'].includes(mode)) {
            errors.push('查询模式必须是 vector / id / text');
        }
        if (mode === 'vector') {
            if (!Array.isArray(input.vector) || input.vector.length === 0) {
                errors.push('查询向量为空或不是数组');
            } else if (input.vector.length > VECTOR_MAX_DIMENSION) {
                errors.push('当前查询向量维度超出片段支持范围（最多 4096 维）');
            } else if (!input.vector.every(isFiniteNumber)) {
                errors.push('查询向量包含非数字或非有限数值');
            } else if (input.dimension && Number(input.dimension) !== input.vector.length) {
                errors.push(`查询向量长度（${input.vector.length}）与集合维度（${input.dimension}）不一致`);
            }
        }
        if (mode === 'id' && !String(input.doc_id || '').trim()) {
            errors.push('缺少文档 ID');
        }
        if (mode === 'text') {
            if (!String(input.text || '').trim()) errors.push('搜索文本为空');
            if (!embeddingInfo(input).model) errors.push('缺少 Embedding 模型');
        }
        try {
            JSON.stringify(input.filter || '');
        } catch (e) {
            errors.push('过滤条件无法转义');
        }
        return errors;
    }

    function buildPythonSnippet(input) {
        const sdk = input.sdk_version || DEFAULT_SDK_VERSION;
        const includeVector = input.include_vector !== false;
        const filter = String(input.filter || '');
        const topk = Number(input.topk) || 10;
        const model = embeddingInfo(input);
        const lines = [`# DashVector SDK ${sdk}`, 'from dashvector import Client'];
        if (input.mode === 'text') {
            lines.push('from openai import OpenAI', '');
            lines.push('embedding_client = OpenAI(');
            lines.push('    api_key="<EMBEDDING_API_KEY>",');
            lines.push('    base_url="<EMBEDDING_BASE_URL>",  # DashScope 兼容模式：https://dashscope.aliyuncs.com/compatible-mode/v1');
            lines.push(')');
            lines.push('query_vector = embedding_client.embeddings.create(');
            lines.push('    model=' + quote(model.model) + ',');
            lines.push('    input=' + quote(input.text) + ',');
            const dimension = Number(input.dimension || (input.embedding_model && input.embedding_model.dimension));
            if (dimension) lines.push('    dimensions=' + dimension + ',  # 与集合维度一致；模型不支持时删除此行');
            lines.push(').data[0].embedding', '');
        }
        lines.push('client = Client(');
        lines.push('    api_key="<DASHVECTOR_API_KEY>",');
        lines.push('    endpoint="<DASHVECTOR_ENDPOINT>",');
        lines.push(')');
        lines.push('collection = client.get(' + quote(input.collection) + ')', '');
        lines.push('res = collection.query(');
        if (input.mode === 'text') {
            lines.push('    vector=query_vector,');
        } else if (input.mode === 'id') {
            lines.push('    id=' + quote(input.doc_id) + ',');
        } else {
            lines.push('    vector=' + formatVectorLiteral(input.vector) + ',');
        }
        lines.push('    topk=' + topk + ',');
        if (filter) lines.push('    filter=' + quote(filter) + ',');
        lines.push('    include_vector=' + (includeVector ? 'True' : 'False') + ',');
        lines.push(')', '');
        lines.push('for doc in res:');
        lines.push('    print(doc.id, doc.score, doc.fields)');
        return lines.join('\n');
    }

    function shellSingleQuote(text) {
        return "'" + String(text).replace(/'/g, "'\\''") + "'";
    }

    function curlQueryBody(input, vectorLiteral) {
        const body = {};
        const topk = Number(input.topk) || 10;
        body.vector = vectorLiteral;
        if (input.mode === 'id') {
            delete body.vector;
            body.id = input.doc_id;
        }
        body.topk = topk;
        if (String(input.filter || '')) body.filter = String(input.filter);
        body.include_vector = input.include_vector !== false;
        return body;
    }

    function buildCurlSnippet(input) {
        const collection = encodeURIComponent(input.collection);
        const model = embeddingInfo(input);
        const lines = [];
        let vectorLiteral;
        if (input.mode === 'text') {
            const dimension = Number(input.dimension || (input.embedding_model && input.embedding_model.dimension));
            const payload = { model: model.model, input: String(input.text) };
            if (dimension) payload.dimensions = dimension;
            lines.push('# ① 先获取查询向量');
            lines.push('curl -X POST "<EMBEDDING_BASE_URL>/embeddings" \\');
            lines.push('  -H "Content-Type: application/json" \\');
            lines.push('  -H "Authorization: Bearer <EMBEDDING_API_KEY>" \\');
            lines.push('  -d ' + shellSingleQuote(JSON.stringify(payload)));
            lines.push('');
            lines.push('# ② 把返回的 data[0].embedding 填入 <QUERY_VECTOR> 后执行');
            vectorLiteral = '<QUERY_VECTOR>';
        } else if (input.mode === 'id') {
            vectorLiteral = null;
        } else {
            vectorLiteral = input.vector.map(formatNumber);
        }
        const body = curlQueryBody(input, vectorLiteral);
        lines.push('curl -X POST \\');
        lines.push(`  "https://<DASHVECTOR_ENDPOINT>/v1/collections/${collection}/query" \\`);
        lines.push('  -H "Content-Type: application/json" \\');
        lines.push('  -H "dashvector-auth-token: <DASHVECTOR_API_KEY>" \\');
        lines.push("  --data @- <<'JSON'");
        lines.push(JSON.stringify(body, null, 2).replace('"<QUERY_VECTOR>"', '<QUERY_VECTOR>'));
        lines.push('JSON');
        return lines.join('\n');
    }

    /**
     * 生成 Python / cURL 片段。
     * 输入非法时抛 Error（message 为可展示原因），前端据此禁用复制并给出提示。
     */
    function buildSnippet(input) {
        const errors = snippetInputInvalid(input);
        if (errors.length) throw new Error(errors[0]);
        return {
            python: buildPythonSnippet(input),
            curl: buildCurlSnippet(input),
        };
    }

    /* ---------------- 查询报告（预览用，服务端负责最终 zip） ---------------- */

    function buildQueryReport(input) {
        const src = input || {};
        const mode = src.mode || 'vector';
        const embedding = embeddingInfo(src);
        const vector = Array.isArray(src.vector) ? src.vector.slice() : null;
        const dimension = Number(src.dimension || (src.embedding_model && src.embedding_model.dimension)) || (vector ? vector.length : null);
        const snippets = src.snippet || {};
        const files = ['docs.jsonl', 'meta.json', 'query.json', 'README.md'];
        if (snippets.python) files.push('snippet.py');
        if (snippets.curl) files.push('snippet.sh');
        const results = Array.isArray(src.results) ? src.results.slice(0, 1000) : [];
        const totalResults = Array.isArray(src.results) ? src.results.length : 0;
        return {
            report_version: 1,
            generated_at: src.generated_at || new Date().toISOString(),
            app_version: src.app_version || '',
            collection: src.collection || '',
            query: {
                mode: mode,
                input: {
                    text: mode === 'text' ? (src.text || null) : null,
                    doc_id: mode === 'id' ? (src.doc_id || null) : null,
                    vector: mode === 'vector' ? vector : null,
                    vector_dimension: dimension,
                },
                filter: src.filter || null,
                filter_conditions: Array.isArray(src.filter_conditions) ? src.filter_conditions : [],
                filter_logic: src.filter_logic || 'and',
                topk: Number(src.topk) || 10,
                include_vector: src.include_vector !== false,
                embedding: {
                    name: embedding.name || null,
                    provider: embedding.provider,
                    model: embedding.model || null,
                    dimension: dimension,
                },
                metric: src.metric || 'unknown',
                score_semantics: src.score_semantics || { label: '未知度量', higher_is_better: null, percent_0_1: false },
                method: 'exact_query',
                sampled: false,
                seed: null,
            },
            result: {
                count: totalResults,
                items: results.map(item => ({
                    id: item && item.id,
                    score: item && item.score,
                })),
                include_vector: src.include_vector !== false,
            },
            files: files,
            warnings: [],
        };
    }

    /* ---------------- 查询预设（纯归一化 + 显式 storage 参数） ---------------- */

    function normalizePreset(input) {
        if (!input || typeof input !== 'object') return null;
        const mode = ['vector', 'id', 'text'].includes(input.mode) ? input.mode : 'text';
        const vector = Array.isArray(input.vector) ? input.vector.slice() : null;
        const now = input.updated_at || input.created_at || new Date().toISOString();
        const embedding = embeddingInfo(input);
        return {
            id: input.id || `qp_${Date.now()}_${Math.random().toString(16).slice(2, 6)}`,
            name: String(input.name === undefined || input.name === null ? '' : input.name).trim(),
            mode: mode,
            text: mode === 'text' ? String(input.text || '') : null,
            doc_id: mode === 'id' ? String(input.doc_id || '') : null,
            vector: mode === 'vector' ? vector : null,
            vector_saved: mode === 'vector' ? !!vector && vector.length > 0 : false,
            filter: String(input.filter || '').trim(),
            filter_conditions: Array.isArray(input.filter_conditions) ? input.filter_conditions : [],
            filter_logic: input.filter_logic === 'or' ? 'or' : 'and',
            topk: (input.topk === undefined || input.topk === null || input.topk === '')
                ? 10 : Number(input.topk),
            include_vector: input.include_vector !== false,
            embedding_model: embedding.name || null,
            created_at: input.created_at || now,
            updated_at: now,
        };
    }

    function validatePreset(input) {
        const preset = normalizePreset(input);
        const errors = [];
        if (!preset) return { ok: false, errors: ['预设必须是对象'] };
        if (!preset.name) errors.push('预设名称不能为空');
        if (preset.name.length > PRESET_MAX_NAME) errors.push(`预设名称最多 ${PRESET_MAX_NAME} 个字符`);
        if (!Number.isInteger(preset.topk) || preset.topk < 1 || preset.topk > 1000) {
            errors.push('TopK 必须是 1–1000 的整数');
        }
        if (preset.filter && preset.filter.length > FILTER_MAX_LENGTH) {
            errors.push(`过滤条件最多 ${FILTER_MAX_LENGTH} 个字符`);
        }
        if (preset.filter_conditions.length > FILTER_MAX_CONDITIONS) {
            errors.push(`过滤条件最多 ${FILTER_MAX_CONDITIONS} 条`);
        }
        if (preset.mode === 'text' && !preset.text.trim()) errors.push('文本模式必须填写搜索文本');
        if (preset.mode === 'id' && !preset.doc_id.trim()) errors.push('ID 模式必须填写文档 ID');
        if (preset.mode === 'vector') {
            if (!preset.vector || !preset.vector.length) {
                errors.push('向量模式必须填写查询向量');
            } else if (preset.vector.length > VECTOR_MAX_DIMENSION) {
                errors.push(`查询向量最多 ${VECTOR_MAX_DIMENSION} 维`);
            } else if (!preset.vector.every(isFiniteNumber)) {
                errors.push('查询向量包含非数字或非有限数值');
            } else if (utf8Bytes(JSON.stringify(preset.vector)) > PRESET_MAX_VECTOR_BYTES) {
                errors.push('预设向量超过 128 KB，请改用查询报告导出');
            }
        }
        return { ok: errors.length === 0, errors };
    }

    function emptyStore() {
        return { version: 1, byCollection: {} };
    }

    function readStore(storage) {
        if (!storage || typeof storage.getItem !== 'function') {
            return { ok: false, error: '本地存储不可用', data: emptyStore() };
        }
        let raw;
        try {
            raw = storage.getItem(PRESET_STORAGE_KEY);
        } catch (e) {
            return { ok: false, error: '本地存储不可用', data: emptyStore() };
        }
        if (!raw) return { ok: true, data: emptyStore() };
        try {
            const parsed = JSON.parse(raw);
            if (!parsed || typeof parsed !== 'object' || typeof parsed.byCollection !== 'object') {
                throw new Error('bad shape');
            }
            parsed.version = 1;
            return { ok: true, data: parsed };
        } catch (e) {
            // 损坏数据回退空列表，但不覆盖原 key，直到用户下一次保存
            return { ok: false, error: '预设数据损坏，已回退为空列表', data: emptyStore(), corrupted: true };
        }
    }

    function listPresets(storage, collection) {
        const store = readStore(storage);
        const items = (store.data.byCollection && store.data.byCollection[collection]) || [];
        return {
            ok: store.ok,
            error: store.error || null,
            presets: Array.isArray(items) ? items.slice() : [],
        };
    }

    function writeStore(storage, data) {
        const text = JSON.stringify(data);
        if (utf8Bytes(text) > PRESET_MAX_TOTAL_BYTES) {
            return { ok: false, error: '本地预设总容量超过 512 KB，请先删除旧预设' };
        }
        try {
            storage.setItem(PRESET_STORAGE_KEY, text);
            return { ok: true };
        } catch (e) {
            return { ok: false, error: '本地存储空间不足，预设未保存' };
        }
    }

    function savePreset(storage, collection, input, options) {
        const opts = options || {};
        const preset = normalizePreset(input);
        const validation = validatePreset(preset);
        if (!validation.ok) return { ok: false, error: validation.errors[0], errors: validation.errors };
        const store = readStore(storage);
        if (!store.ok && store.corrupted) {
            // 损坏数据不阻止用户保存：从空 store 开始，本次保存会重建结构
            store.data = emptyStore();
        } else if (!store.ok) {
            return { ok: false, error: store.error };
        }
        const data = store.data;
        data.byCollection = data.byCollection || {};
        const list = Array.isArray(data.byCollection[collection]) ? data.byCollection[collection] : [];
        const duplicateIndex = list.findIndex(item => item && item.name === preset.name);
        if (duplicateIndex >= 0 && !opts.overwrite) {
            return { ok: false, error: '同名预设已存在', duplicate: true };
        }
        let next;
        if (duplicateIndex >= 0) {
            next = list.slice();
            next[duplicateIndex] = Object.assign({}, list[duplicateIndex], preset, {
                id: list[duplicateIndex].id,
                created_at: list[duplicateIndex].created_at,
                updated_at: preset.updated_at,
            });
        } else {
            if (list.length >= PRESET_MAX_PER_COLLECTION) {
                return { ok: false, error: '每个集合最多 20 条预设，请先删除旧预设' };
            }
            next = list.concat([preset]);
        }
        data.byCollection[collection] = next;
        const written = writeStore(storage, data);
        if (!written.ok) return written;
        return {
            ok: true,
            preset: duplicateIndex >= 0 ? next[duplicateIndex] : preset,
            presets: next,
            overwritten: duplicateIndex >= 0,
        };
    }

    function deletePreset(storage, collection, id) {
        const store = readStore(storage);
        if (!store.ok) return { ok: false, error: store.error };
        const data = store.data;
        const list = (data.byCollection && data.byCollection[collection]) || [];
        const next = list.filter(item => item && item.id !== id);
        if (next.length === list.length) return { ok: false, error: '预设不存在' };
        data.byCollection[collection] = next;
        const written = writeStore(storage, data);
        return written.ok ? { ok: true, presets: next } : written;
    }

    function renamePreset(storage, collection, id, name) {
        const trimmed = String(name === undefined || name === null ? '' : name).trim();
        if (!trimmed) return { ok: false, error: '预设名称不能为空' };
        if (trimmed.length > PRESET_MAX_NAME) return { ok: false, error: `预设名称最多 ${PRESET_MAX_NAME} 个字符` };
        const store = readStore(storage);
        if (!store.ok) return { ok: false, error: store.error };
        const data = store.data;
        const list = (data.byCollection && data.byCollection[collection]) || [];
        if (list.some(item => item && item.id !== id && item.name === trimmed)) {
            return { ok: false, error: '同名预设已存在' };
        }
        let found = false;
        const next = list.map(item => {
            if (!item || item.id !== id) return item;
            found = true;
            return Object.assign({}, item, { name: trimmed, updated_at: new Date().toISOString() });
        });
        if (!found) return { ok: false, error: '预设不存在' };
        data.byCollection[collection] = next;
        const written = writeStore(storage, data);
        return written.ok ? { ok: true, presets: next } : written;
    }

    return {
        PRESET_STORAGE_KEY: PRESET_STORAGE_KEY,
        DEFAULT_SDK_VERSION: DEFAULT_SDK_VERSION,
        PRESET_MAX_PER_COLLECTION: PRESET_MAX_PER_COLLECTION,
        PRESET_MAX_TOTAL_BYTES: PRESET_MAX_TOTAL_BYTES,
        PRESET_MAX_VECTOR_BYTES: PRESET_MAX_VECTOR_BYTES,
        buildSnippet: buildSnippet,
        buildQueryReport: buildQueryReport,
        normalizePreset: normalizePreset,
        validatePreset: validatePreset,
        readStore: readStore,
        listPresets: listPresets,
        savePreset: savePreset,
        deletePreset: deletePreset,
        renamePreset: renamePreset,
        utf8Bytes: utf8Bytes,
    };
});
