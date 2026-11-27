/**
 * Data Cleanup page (#633): review duplicate / fragment / name-sync findings,
 * approve Garmin fixes (run in the background by the server) and keep a
 * checklist of Strava fixes done by hand on strava.com (#634).
 */
(function () {
    'use strict';

    const api = window.apiClient;
    const esc = (s) => window.escapeHtml(String(s == null ? '' : s));
    const PAGE = 40;

    const state = {
        findings: null,
        status: null,
        tab: 'duplicates',
        shown: PAGE,
        keep: {},          // item_id -> chosen keeper id (unsaved)
        pollTimer: null,
        lastActive: false,
    };

    const REVIEWED = new Set(['queued', 'running', 'done', 'failed', 'held', 'not_dupe', 'skip',
        'strava_deleted', 'strava_renamed']);
    const FINISHED = new Set(['done', 'failed', 'strava_deleted', 'strava_renamed']);

    const STATUS_BADGE = {
        open: ['text-bg-light', 'To review'],
        queued: ['text-bg-info', 'Approved — waiting to run'],
        running: ['text-bg-primary', 'Running'],
        done: ['text-bg-success', 'Done'],
        failed: ['text-bg-danger', 'Failed'],
        held: ['text-bg-warning', 'Needs your decision'],
        not_dupe: ['text-bg-secondary', 'Not a dupe'],
        skip: ['text-bg-secondary', 'Skipped'],
        strava_deleted: ['text-bg-success', 'Deleted on Strava'],
        strava_renamed: ['text-bg-success', 'Renamed on Strava'],
    };

    const TAB_INTRO = {
        duplicates: 'The same activity recorded or uploaded more than once. The suggested keeper is the copy with Strava kudos, then a typed name, then achievements; on Garmin it is the copy that matches your Strava ride.',
        closer: 'Duplicates whose numbers disagree (distance, moving time, sport or names) — check before approving.',
        fragments: 'Short recordings that sit almost entirely inside a longer activity of the same sport.',
        renames: 'Garmin activities with a default name whose one-to-one Strava twin has a real name.',
        held: 'Approved items the runner sent back: something changed or looked risky. Decide again here.',
        done: 'Finished work. Run "Update activity cache" to bring your route analysis in line.',
    };

    // ------------------------------------------------------------ formatting
    const km = (m) => window.formatDistance((m || 0) / 1000);
    const dur = (s) => window.formatDuration((s || 0) / 60);
    // Server timestamps carry microseconds; trim to milliseconds, the most
    // fractional digits every browser's Date parser accepts.
    const isoMs = (iso) => String(iso).replace(/(\.\d{3})\d+/, '$1');
    const when = (iso) => {
        if (!iso) return '';
        const d = new Date(isoMs(iso));
        return isNaN(d) ? esc(iso) : d.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
    };
    const platformBadge = (p) => p === 'garmin'
        ? '<span class="badge cleanup-platform cleanup-platform-garmin">Garmin</span>'
        : '<span class="badge cleanup-platform cleanup-platform-strava">Strava</span>';

    function statusBadge(item) {
        const [cls, label] = STATUS_BADGE[item.status] || STATUS_BADGE.open;
        return `<span class="badge ${cls}">${esc(label)}</span>`;
    }

    // ------------------------------------------------------------ data
    function allItems() {
        const f = state.findings || {};
        return [...(f.groups || []), ...(f.fragments || []), ...(f.renames || [])];
    }

    function tabItems(tab) {
        const f = state.findings || {};
        switch (tab) {
            case 'duplicates': return (f.groups || []).filter((g) => !g.closer_look);
            case 'closer': return (f.groups || []).filter((g) => g.closer_look);
            case 'fragments': return f.fragments || [];
            case 'renames': return f.renames || [];
            case 'held': return allItems().filter((i) => i.status === 'held');
            case 'done': return allItems().filter((i) => FINISHED.has(i.status));
            default: return [];
        }
    }

    function searchText(item) {
        const acts = item.members || [item.fragment, item.container, item.garmin, item.strava].filter(Boolean);
        return [item.start, ...acts.flatMap((a) => [a.name, a.device, a.sport, String(a.id)])]
            .join(' ').toLowerCase();
    }

    function visibleItems() {
        const platform = document.getElementById('filter-platform').value;
        const q = document.getElementById('filter-search').value.trim().toLowerCase();
        const hide = document.getElementById('filter-hide-reviewed').checked;
        return tabItems(state.tab).filter((it) => {
            if (platform && it.platform !== platform) return false;
            if (hide && !['held', 'done'].includes(state.tab) && REVIEWED.has(it.status)) return false;
            if (q && !searchText(it).includes(q)) return false;
            return true;
        });
    }

    function effective(item) {
        const d = item.decision, r = item.result;
        if (r && (!d || (r.at || '') >= (d.at || ''))) return r.state || 'open';
        if (d) return d.state === 'approved' ? 'queued' : d.state;
        return 'open';
    }

    // ------------------------------------------------------------ rendering
    function actRow(a, opts = {}) {
        const { itemId, keepId, selectable, roleBadge } = opts;
        const isKeep = keepId != null && a.id === keepId;
        const badge = roleBadge || (keepId == null ? '' : isKeep
            ? '<span class="badge text-bg-success">Keep</span>'
            : '<span class="badge text-bg-danger">Delete</span>');
        const radio = selectable
            ? `<input class="form-check-input" type="radio" name="keep-${esc(itemId)}" value="${a.id}" ${isKeep ? 'checked' : ''}
                   aria-label="Keep this one" data-action="keep" data-item="${esc(itemId)}">`
            : '';
        const kudos = a.platform === 'strava' && (a.kudos || a.achievements)
            ? `<span class="text-muted small ms-1" title="Kudos / achievements"><i class="bi bi-hand-thumbs-up" aria-hidden="true"></i> ${a.kudos} · <i class="bi bi-trophy" aria-hidden="true"></i> ${a.achievements}</span>`
            : '';
        return `
        <tr class="${isKeep ? 'cleanup-keep' : ''}">
            <td class="text-nowrap">${radio} ${badge}</td>
            <td>
                <a href="${esc(a.url)}" target="_blank" rel="noopener noreferrer">${esc(a.name || '(no name)')}</a>
                ${a.name_kind && a.name_kind !== 'user' ? `<span class="text-muted small">(${esc(a.name_kind)} name)</span>` : ''}
                ${kudos}
                <div class="small text-muted">${platformBadge(a.platform)} ${esc(a.sport || '')} · ${esc(a.device || 'device unknown')} · ${when(a.start)}</div>
            </td>
            <td class="text-end text-nowrap">${km(a.distance_m)}<div class="small text-muted">${dur(a.moving_s)} moving</div></td>
        </tr>`;
    }

    function reasonsHtml(item) {
        const chips = (item.reasons || []).map((r) => `<span class="badge text-bg-warning-subtle border border-warning-subtle text-body">${esc(r)}</span>`);
        return chips.length ? `<div class="d-flex flex-wrap gap-1 mt-1">${chips.join('')}</div>` : '';
    }

    function noteHtml(item) {
        const notes = [];
        if (item.strava_twin) {
            notes.push(`Strava copy: <a href="${esc(item.strava_twin.url)}" target="_blank" rel="noopener noreferrer">${esc(item.strava_twin.name || '(no name)')}</a>`);
        }
        if (item.keeper_switched_to_match_strava) notes.push('Keeper chosen to match the Strava recording.');
        if (item.result && item.result.note) notes.push(`<strong>${esc(item.result.note)}</strong>`);
        return notes.length ? `<div class="small mt-2">${notes.join(' · ')}</div>` : '';
    }

    function actionsHtml(item, kind) {
        const id = esc(item.id);
        const btn = (action, label, cls = 'btn-outline-secondary', extra = '') =>
            `<button type="button" class="btn btn-sm ${cls}" data-action="${action}" data-item="${id}" ${extra}>${label}</button>`;
        const decided = item.decision ? btn('clear', 'Undo decision', 'btn-link btn-sm') : '';
        if (item.status === 'held' || item.status === 'failed') {
            return [btn('approve', 'Approve anyway', 'btn-warning', 'data-confirm="1"'), btn('not_dupe', 'Not a dupe'),
                btn('skip', 'Skip'), decided].join(' ');
        }
        if (item.platform === 'garmin') {
            const approveLabel = kind === 'rename' ? 'Approve rename' : kind === 'fragment' ? 'Approve delete' : 'Approve';
            return [btn('approve', approveLabel, 'btn-primary'),
                kind !== 'rename' ? btn('not_dupe', kind === 'fragment' ? 'Keep both' : 'Not a dupe') : '',
                btn('skip', 'Skip'), decided].join(' ');
        }
        // Strava: manual checklist
        return [btn('strava_deleted', kind === 'fragment' ? 'I deleted it on Strava' : 'I deleted the extra copies on Strava', 'btn-primary'),
            kind === 'duplicate' && item.rename ? btn('strava_renamed', 'I renamed + deleted on Strava') : '',
            btn('not_dupe', kind === 'fragment' ? 'Keep both' : 'Not a dupe'), btn('skip', 'Skip'), decided].join(' ');
    }

    function renameField(item, keepId) {
        if (!item.rename || keepId !== item.keeper_id) return '';
        const id = esc(item.id);
        const label = item.platform === 'garmin' ? 'Rename the keeper to' : 'Give the keeper this name on Strava';
        return `
            <div class="form-check mt-2">
                <input class="form-check-input" type="checkbox" id="rn-${id}" data-rename-toggle="${id}" checked>
                <label class="form-check-label small" for="rn-${id}">${label}</label>
            </div>
            <input type="text" class="form-control form-control-sm mt-1" maxlength="250" data-rename-input="${id}"
                   value="${esc(item.rename.name)}" aria-label="New name">`;
    }

    function groupCard(item) {
        const keepId = state.keep[item.id] != null ? state.keep[item.id]
            : (item.decision && item.decision.keep) || item.keeper_id;
        const selectable = !FINISHED.has(item.status) && item.status !== 'running';
        const rows = item.members.map((m) => actRow(m, { itemId: item.id, keepId, selectable })).join('');
        const sport = item.members[0] ? item.members[0].sport : '';
        const stravaLinks = item.platform === 'strava'
            ? `<div class="small mt-2 text-muted"><i class="bi bi-box-arrow-up-right" aria-hidden="true"></i> Open each copy on Strava, delete the ones marked Delete (⋯ → Delete), then mark it here.</div>`
            : '';
        return `
        <article class="card cleanup-card mb-2" data-id="${esc(item.id)}">
            <div class="card-body">
                <div class="d-flex flex-wrap justify-content-between gap-2">
                    <div><strong>${when(item.start)}</strong> · ${esc(sport)} · ${item.members.length} copies ${platformBadge(item.platform)}</div>
                    <div>${statusBadge(item)}</div>
                </div>
                ${reasonsHtml(item)}
                <div class="table-responsive"><table class="table table-sm align-middle mb-0 mt-2"><tbody>${rows}</tbody></table></div>
                ${renameField(item, keepId)}
                ${noteHtml(item)}${stravaLinks}
                <div class="d-flex flex-wrap gap-2 mt-2">${actionsHtml(item, 'duplicate')}</div>
            </div>
        </article>`;
    }

    function fragmentCard(item) {
        const rows = actRow(item.fragment, { roleBadge: '<span class="badge text-bg-danger">Fragment</span>' })
            + actRow(item.container, { roleBadge: '<span class="badge text-bg-success">Inside</span>' });
        return `
        <article class="card cleanup-card mb-2" data-id="${esc(item.id)}">
            <div class="card-body">
                <div class="d-flex flex-wrap justify-content-between gap-2">
                    <div><strong>${when(item.start)}</strong> · ${item.contained_pct}% inside a longer ${esc(item.container.sport)} ${platformBadge(item.platform)}
                        ${item.redundant_sensor ? '<span class="badge text-bg-light border">speed sensor</span>' : ''}</div>
                    <div>${statusBadge(item)}</div>
                </div>
                ${reasonsHtml(item)}
                <div class="table-responsive"><table class="table table-sm align-middle mb-0 mt-2"><tbody>${rows}</tbody></table></div>
                ${noteHtml(item)}
                <div class="d-flex flex-wrap gap-2 mt-2">${actionsHtml(item, 'fragment')}</div>
            </div>
        </article>`;
    }

    function renameCard(item) {
        const c = item.checks || {};
        const check = (ok, label) => `<span class="${ok ? 'text-success' : 'text-danger'}"><i class="bi ${ok ? 'bi-check-circle' : 'bi-x-circle'}" aria-hidden="true"></i> ${label}</span>`;
        const editable = item.status === 'open' || item.status === 'held' || item.status === 'failed';
        const name = (item.decision && item.decision.rename && item.decision.rename.name) || item.new_name;
        return `
        <article class="card cleanup-card mb-2" data-id="${esc(item.id)}">
            <div class="card-body">
                <div class="d-flex flex-wrap justify-content-between gap-2">
                    <div><strong>${when(item.start)}</strong> · ${esc(item.garmin.sport)} · ${km(item.garmin.distance_m)}</div>
                    <div>${statusBadge(item)} ${item.import_title ? '<span class="badge text-bg-light border">import-style title</span>' : ''}
                        ${item.too_long ? '<span class="badge text-bg-danger">too long for Garmin</span>' : ''}</div>
                </div>
                <div class="mt-2">
                    <a href="${esc(item.garmin.url)}" target="_blank" rel="noopener noreferrer">${esc(item.garmin.name || '(no name)')}</a>
                    <i class="bi bi-arrow-right mx-1" aria-hidden="true"></i>
                    ${editable
                        ? `<input type="text" class="form-control form-control-sm d-inline-block w-auto cleanup-rename-input" maxlength="250" data-rename-input="${esc(item.id)}" value="${esc(name)}" aria-label="New Garmin name">`
                        : `<strong>${esc(name)}</strong>`}
                    <div class="small text-muted mt-1">from <a href="${esc(item.strava.url)}" target="_blank" rel="noopener noreferrer">Strava</a> ·
                        ${check(c.start_60s, 'start ≤60 s')} ${check(c.distance_2pct, 'distance ≤2%')} ${check(c.moving_5pct, 'moving ≤5%')}</div>
                </div>
                ${noteHtml(item)}
                <div class="d-flex flex-wrap gap-2 mt-2">${actionsHtml(item, 'rename')}</div>
            </div>
        </article>`;
    }

    function card(item) {
        if (item.kind === 'duplicate') return groupCard(item);
        if (item.kind === 'fragment') return fragmentCard(item);
        return renameCard(item);
    }

    function renderCounts() {
        for (const tab of ['duplicates', 'closer', 'fragments', 'renames', 'held', 'done']) {
            const items = tabItems(tab);
            const n = ['held', 'done'].includes(tab) ? items.length : items.filter((i) => !REVIEWED.has(i.status)).length;
            const el = document.querySelector(`[data-count="${tab}"]`);
            if (el) el.textContent = n.toLocaleString();
        }
    }

    function renderList() {
        const list = document.getElementById('cleanup-list');
        document.getElementById('tab-intro').textContent = TAB_INTRO[state.tab] || '';
        renderBulkPanel();
        if (!state.findings || !state.findings.generated_at) {
            list.innerHTML = window.renderEmptyState(
                'No scan yet',
                state.status && !state.status.garmin_connected
                    ? 'Connect Garmin in Settings, then press "Refresh from Garmin".'
                    : 'Press "Refresh from Garmin" to fetch your history and look for duplicates.',
                'bi-search');
            document.getElementById('btn-more').classList.add('d-none');
            return;
        }
        const items = visibleItems();
        if (!items.length) {
            list.innerHTML = window.renderEmptyState('Nothing here', 'All clear for this view.', 'bi-check2-circle');
            document.getElementById('btn-more').classList.add('d-none');
            return;
        }
        list.innerHTML = items.slice(0, state.shown).map(card).join('');
        const more = document.getElementById('btn-more');
        more.classList.toggle('d-none', items.length <= state.shown);
        more.textContent = `Show more (${(items.length - state.shown).toLocaleString()} left)`;
    }

    async function renderBulkPanel() {
        const panel = document.getElementById('bulk-panel');
        panel.innerHTML = '';
        if (!state.findings || !state.findings.generated_at) return;
        if (state.tab === 'renames') {
            let p;
            try { p = await api.get('/cleanup/bulk-renames'); } catch (e) { return; }
            if (state.tab !== 'renames') return;
            if (!p.high_confidence && !p.import_titles) return;
            panel.innerHTML = `
            <div class="card cleanup-bulk mb-3"><div class="card-body">
                <div class="fw-bold mb-1">Approve the high-confidence renames in one go</div>
                <ul class="small mb-2">${p.criteria.map((c) => `<li>${esc(c)}</li>`).join('')}</ul>
                <div class="small text-muted mb-2">${p.high_confidence.toLocaleString()} meet all of these.
                    ${p.import_titles ? `${p.import_titles.toLocaleString()} more have import-style date titles (e.g. "02/21/2013 …"), counted separately.` : ''}
                    ${p.other ? `${p.other.toLocaleString()} need a look one by one.` : ''}
                    ${p.too_long ? `${p.too_long.toLocaleString()} are too long for Garmin and are skipped.` : ''}</div>
                ${p.import_titles ? `<div class="form-check mb-2"><input class="form-check-input" type="checkbox" id="bulk-include-import">
                    <label class="form-check-label small" for="bulk-include-import">Include the import-style titles</label></div>` : ''}
                <button type="button" class="btn btn-primary btn-sm" data-action="bulk-renames" id="bulk-renames-btn"></button>
            </div></div>`;
            const btn = document.getElementById('bulk-renames-btn');
            const include = document.getElementById('bulk-include-import');
            const label = () => {
                const n = p.high_confidence + (include && include.checked ? p.import_titles : 0);
                btn.textContent = `Approve ${n.toLocaleString()} renames`;
                btn.disabled = n === 0;
            };
            if (include) include.addEventListener('change', label);
            label();
        } else if (state.tab === 'fragments') {
            const n = (state.findings.fragments || []).filter((f) => f.platform === 'garmin' && f.redundant_sensor
                && !(f.reasons || []).length && f.status === 'open').length;
            if (!n) return;
            panel.innerHTML = `
            <div class="card cleanup-bulk mb-3"><div class="card-body d-flex flex-wrap align-items-center gap-2">
                <span class="small">${n.toLocaleString()} Garmin fragments were recorded by a speed sensor inside another ride — redundant copies.</span>
                <button type="button" class="btn btn-primary btn-sm" data-action="bulk-sensor">Approve deleting all ${n.toLocaleString()}</button>
            </div></div>`;
        }
    }

    function renderStatus() {
        const s = state.status;
        if (!s) return;
        document.getElementById('status-garmin').innerHTML = s.garmin_connected
            ? '<span class="text-success"><i class="bi bi-check-circle" aria-hidden="true"></i> Connected</span>'
            : '<span class="text-danger"><i class="bi bi-x-circle" aria-hidden="true"></i> Not connected</span> — <a href="/settings.html">connect in Settings</a>';
        document.getElementById('status-history').textContent = s.history_fetched_at
            ? `${(s.history_count || 0).toLocaleString()} activities · fetched ${window.formatRelativeTime(isoMs(s.history_fetched_at))}`
            : 'Not fetched yet';
        const r = s.runner || {};
        const counts = ['done', 'failed', 'held'].filter((k) => r[k]).map((k) => `${r[k]} ${k}`).join(', ');
        let runnerText = `${(r.queue || 0).toLocaleString()} approved Garmin fixes waiting`;
        if (r.status === 'running' || r.status === 'paused') runnerText = r.label || 'Running…';
        else if (r.label && r.finished_at) runnerText += ` · last batch: ${r.label.toLowerCase()}${counts ? ` (${counts})` : ''}`;
        document.getElementById('status-runner').textContent = runnerText;

        const refreshing = (s.refresh || {}).status === 'running';
        const running = r.status === 'running' || r.status === 'paused';
        document.getElementById('btn-refresh').disabled = refreshing || running || !s.garmin_connected;
        document.getElementById('btn-run').disabled = refreshing || running || !s.garmin_connected || !r.queue;
        document.getElementById('btn-stop').classList.toggle('d-none', !running);
        document.getElementById('btn-reconcile').disabled = running;
        document.getElementById('status-progress').textContent = refreshing
            ? (s.refresh.label || 'Refreshing…')
            : ((s.refresh || {}).status === 'error' ? `Refresh failed: ${s.refresh.label}` : '');

        const warnings = [];
        const est = s.cache_removal_estimate || {};
        if (est.near_backup_guard) {
            warnings.push(`The approved deletes would remove ${est.removals.toLocaleString()} of ${est.cache_count.toLocaleString()} cached activities — close to the nightly backup's 2% shrink guard. Consider running them over several days.`);
        }
        ((s.reconcile || {}).warnings || []).forEach((w) => warnings.push(w));
        document.getElementById('status-warnings').innerHTML = warnings
            .map((w) => `<div class="alert alert-warning py-2 small mb-1">${esc(w)}</div>`).join('');
        return refreshing || running;
    }

    // ------------------------------------------------------------ loading
    async function loadStatus() {
        try {
            state.status = await api.get('/cleanup/status');
        } catch (e) {
            window.showToast(`Could not load status: ${e.message}`, 'danger');
            return false;
        }
        return renderStatus();
    }

    async function loadFindings() {
        try {
            state.findings = await api.get('/cleanup/findings');
        } catch (e) {
            window.renderErrorStateInto(document.getElementById('cleanup-list'), esc(`Could not load findings: ${e.message}`),
                { retry: loadFindings });
            return;
        }
        renderCounts();
        renderList();
    }

    async function poll() {
        clearTimeout(state.pollTimer);
        const active = await loadStatus();
        if (state.lastActive && !active) {
            await loadFindings();       // a refresh or batch just finished
        } else if (active && state.status && state.status.runner && state.status.runner.status === 'running') {
            await loadFindings();       // show per-item progress while running
        }
        state.lastActive = active;
        state.pollTimer = setTimeout(poll, active ? 4000 : 30000);
    }

    // ------------------------------------------------------------ actions
    function findItem(id) {
        return allItems().find((i) => i.id === id);
    }

    async function decide(item, action, confirm) {
        const body = { item_id: item.id, state: action === 'approve' ? 'approved' : action };
        if (confirm) body.confirm = true;
        if (item.kind === 'duplicate' && ['approve', 'strava_deleted', 'strava_renamed'].includes(action)) {
            const keep = state.keep[item.id] != null ? state.keep[item.id] : ((item.decision && item.decision.keep) || item.keeper_id);
            body.keep = keep;
            body.delete_ids = item.members.map((m) => m.id).filter((id) => id !== keep);
            const toggle = document.querySelector(`[data-rename-toggle="${CSS.escape(item.id)}"]`);
            const input = document.querySelector(`[data-rename-input="${CSS.escape(item.id)}"]`);
            body.rename = toggle && toggle.checked && input && input.value.trim()
                ? { id: keep, name: input.value.trim() } : null;
            if (action === 'strava_renamed') {
                if (!body.rename) { window.showToast('Enter the name you gave it on Strava.', 'warning'); return; }
                body.id = keep;
                body.name = body.rename.name;
            }
        }
        if (item.kind === 'rename' && action === 'approve') {
            const input = document.querySelector(`[data-rename-input="${CSS.escape(item.id)}"]`);
            if (input) body.name = input.value.trim();
        }
        try {
            const res = await api.post('/cleanup/decision', body);
            item.decision = action === 'clear' ? null : res.decision;
            item.status = effective(item);
            delete state.keep[item.id];
        } catch (e) {
            window.showToast(e.message, 'danger');
            return;
        }
        renderCounts();
        renderList();
        loadStatus();
    }

    function onListClick(ev) {
        const el = ev.target.closest('[data-action]');
        if (!el) return;
        const action = el.dataset.action;
        if (action === 'bulk-renames') {
            const include = document.getElementById('bulk-include-import');
            el.disabled = true;
            api.post('/cleanup/bulk-renames', { include_import_titles: !!(include && include.checked) })
                .then((r) => { window.showToast(`Approved ${r.approved.toLocaleString()} renames — press "Run approved Garmin fixes".`, 'success'); return loadFindings(); })
                .catch((e) => window.showToast(e.message, 'danger'))
                .finally(() => { el.disabled = false; loadStatus(); });
            return;
        }
        if (action === 'bulk-sensor') {
            el.disabled = true;
            api.post('/cleanup/bulk-sensor-fragments', {})
                .then((r) => { window.showToast(`Approved ${r.approved.toLocaleString()} fragment deletes.`, 'success'); return loadFindings(); })
                .catch((e) => window.showToast(e.message, 'danger'))
                .finally(() => { el.disabled = false; loadStatus(); });
            return;
        }
        const item = findItem(el.dataset.item);
        if (!item) return;
        if (action === 'keep') {
            state.keep[item.id] = Number(el.value);
            renderList();
            return;
        }
        decide(item, action, el.dataset.confirm === '1');
    }

    async function post(path, body, okMsg) {
        try {
            const r = await api.post(path, body || {});
            if (okMsg) window.showToast(typeof okMsg === 'function' ? okMsg(r) : okMsg, 'success');
            return r;
        } catch (e) {
            window.showToast(e.message, e.status === 409 ? 'warning' : 'danger');
            return null;
        } finally {
            poll();
        }
    }

    function init() {
        document.getElementById('cleanup-tabs').addEventListener('click', (ev) => {
            const b = ev.target.closest('[data-tab]');
            if (!b) return;
            document.querySelectorAll('#cleanup-tabs .nav-link').forEach((n) => {
                n.classList.toggle('active', n === b);
                n.setAttribute('aria-selected', n === b ? 'true' : 'false');
            });
            state.tab = b.dataset.tab;
            state.shown = PAGE;
            renderList();
        });
        document.getElementById('cleanup-list').addEventListener('click', onListClick);
        document.getElementById('bulk-panel').addEventListener('click', onListClick);
        const rerender = () => { state.shown = PAGE; renderList(); };
        document.getElementById('filter-platform').addEventListener('change', rerender);
        document.getElementById('filter-hide-reviewed').addEventListener('change', rerender);
        document.getElementById('filter-search').addEventListener('input', window.debounce(rerender, 250));
        document.getElementById('btn-more').addEventListener('click', () => { state.shown += PAGE; renderList(); });

        document.getElementById('btn-refresh').addEventListener('click', () =>
            post('/cleanup/refresh', { fetch_garmin: true }, 'Fetching your Garmin history — this takes a minute or two.'));
        document.getElementById('btn-run').addEventListener('click', () =>
            post('/cleanup/run', {}, 'Running approved Garmin fixes in the background. You can leave this page.'));
        document.getElementById('btn-stop').addEventListener('click', () => post('/cleanup/stop', {}, 'Stopping after the current action.'));
        document.getElementById('btn-reconcile').addEventListener('click', async () => {
            const r = await post('/cleanup/reconcile', {}, (res) => {
                const rep = res.report || {};
                return `Cache updated: ${(rep.removed || []).length} removed, ${(rep.rekeyed || []).length} re-keyed, ${(rep.renamed || []).length} renamed.`;
            });
            if (r) loadFindings();
        });

        loadFindings().then(poll);
    }

    document.addEventListener('DOMContentLoaded', init);
})();
