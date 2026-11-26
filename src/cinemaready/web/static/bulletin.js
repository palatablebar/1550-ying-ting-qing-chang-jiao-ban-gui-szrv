'use strict';
// 当班估时公报：签发、回放复算、关窗封存与对账凭证下载。
// 与 desk.js 解耦，所有状态来自 /api/cinemaready/bulletin，刷新后仍可按编号回查。
(function () {
    const base = '/api/cinemaready/bulletin';
    const byId = (id) => document.getElementById(id);
    const state = { bulletin: null, records: null, cutoff: 96 };

    function setStatus(message, warning = false) {
        const node = byId('bulletin-state');
        node.textContent = message;
        node.toggleAttribute('data-warning', warning);
    }

    function table(rows) {
        if (!rows || !rows.length) return '<p class="empty">无记录</p>';
        const keys = Object.keys(rows[0]);
        const head = keys.map((k) => `<th scope="col">${k}</th>`).join('');
        const body = rows.map((row) => '<tr>' + keys.map((k) => {
            const value = row[k];
            return `<td>${value === null || value === undefined || value === '' ? '—' : value}</td>`;
        }).join('') + '</tr>').join('');
        return `<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
    }

    function render(payload) {
        const info = payload['公报'];
        state.bulletin = info;
        byId('bulletin-replay').disabled = false;
        byId('bulletin-credential').disabled = false;
        byId('bulletin-close').disabled = info['关窗状态'] === '已关窗';
        const blocks = [
            ['签发信息', [info]],
            ['晚到隔离（不进入采信集合）', payload['晚到隔离']],
            ['当班票据', payload['当班票据']],
        ];
        byId('bulletin-evidence').innerHTML = blocks
            .map(([title, rows]) => `<h3 class="inner-heading">${title} · ${rows.length}</h3>${table(rows)}`)
            .join('');
        setStatus(`${info['关窗状态']} · 版本 ${info['生效版本']}`, info['暂停分派']);
    }

    async function call(path, options) {
        const response = await fetch(base + path, options);
        const json = await response.json();
        if (!response.ok) throw new Error(json.message || '公报流程失败');
        return json;
    }

    function currentRecords() {
        // 复用 desk.js 已载入的自备批次；未导入时回落到样例接口
        if (state.records) return state.records;
        return fetch('/api/cinemaready/overview').then((r) => r.json()).then(() => null);
    }

    byId('bulletin-publish').addEventListener('click', async () => {
        try {
            const cutoff = Number(byId('cutoff-day').value);
            const batch = window.__cinemareadyBatch || null;
            if (!batch) throw new Error('请先在左侧导入单据或等待样例载入');
            const payload = await call('/publish', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ records: batch.records, cutoff_day: cutoff,
                                       capacity: Number(byId('capacity').value),
                                       strategy: byId('mode').value }),
            });
            state.cutoff = cutoff;
            render(payload);
        } catch (error) {
            setStatus(error.message, true);
        }
    });

    byId('bulletin-replay').addEventListener('click', async () => {
        if (!state.bulletin) return;
        try {
            const batch = window.__cinemareadyBatch;
            const result = await call(`/${state.bulletin['公报编号']}/replay`, {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ records: batch.records }),
            });
            setStatus(`复算一致 · 晚到隔离 ${result['晚到隔离'].length} 条`, false);
        } catch (error) {
            setStatus('复算不符：' + error.message, true);
        }
    });

    byId('bulletin-close').addEventListener('click', async () => {
        if (!state.bulletin) return;
        try {
            const sealed = await call(`/${state.bulletin['公报编号']}/close`, {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ closed_day: state.cutoff + 8 }),
            });
            state.bulletin = sealed;
            byId('bulletin-close').disabled = true;
            setStatus(`已关窗 · 封存于工日 ${sealed['关窗工日戳']}`, false);
        } catch (error) {
            setStatus(error.message, true);
        }
    });

    byId('bulletin-credential').addEventListener('click', async () => {
        if (!state.bulletin) return;
        try {
            const credential = await call(`/${state.bulletin['公报编号']}/credential`);
            const blob = new Blob([JSON.stringify(credential, null, 2)], { type: 'application/json' });
            const url = URL.createObjectURL(blob);
            const link = document.createElement('a');
            link.href = url;
            link.download = `bulletin-${state.bulletin['公报编号']}.json`;
            document.body.append(link);
            link.click();
            link.remove();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
        } catch (error) {
            setStatus(error.message, true);
        }
    });

    // 监听 desk.js 的批次载入，保持公报面板使用同一份单据
    window.addEventListener('cinemaready:batch', (event) => {
        window.__cinemareadyBatch = event.detail;
        state.records = event.detail.records;
    });
})();
