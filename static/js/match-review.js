/**
 * match-review.js — the match review page (#617): one question at a time,
 * both rides overlaid on one map, answers saved as rules for the next
 * analysis run. Pure helpers live in match-review-core.js.
 */
(function () {
    'use strict';

    const core = window.MatchReviewCore;
    const api = window.apiClient;
    const COLOR_A = '#0B6FA6';   // cobalt: identity series 1 (brand book)
    const COLOR_B = '#E8702A';   // orange: identity series 4

    let items = [];
    let skipped = new Set();
    let map = null;
    let layers = [];

    const byId = id => document.getElementById(id);

    function announce(msg) {
        const el = byId('review-live');
        if (el) el.textContent = msg;
    }

    function fmtDate(ts) {
        if (!ts) return '';
        const d = new Date(ts);
        return isNaN(d) ? '' : d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
    }

    function fmtKm(km) {
        return window.formatDistance ? window.formatDistance(km) : `${Number(km).toFixed(1)} km`;
    }

    function rideLegend(ride, color, label) {
        if (!ride) return '';
        const group = ride.group_name
            ? `<div class="small text-muted">${escapeHtml(ride.group_name)} · ${ride.group_size} ride${ride.group_size === 1 ? '' : 's'}${ride.is_centre ? ' · centre ride' : ''}</div>`
            : '';
        return `<div class="review-ride">
            <span class="review-swatch" data-color="${color}" aria-hidden="true"></span>
            <div>
                <div class="fw-semibold">${label}: ${escapeHtml(ride.name || 'Ride')}</div>
                <div class="small">${fmtDate(ride.timestamp)} · ${fmtKm(ride.distance_km)}</div>
                ${group}
            </div>
        </div>`;
    }

    function drawMap(detail) {
        const el = byId('review-map');
        if (!el || typeof L === 'undefined') return;
        if (!map) {
            map = L.map(el);
            L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
                attribution: '© OpenStreetMap contributors', maxZoom: 19,
            }).addTo(map);
        }
        layers.forEach(l => l.remove());
        layers = [];
        const bounds = [];
        [[detail.b, COLOR_B, 7], [detail.a, COLOR_A, 4]].forEach(([ride, color, weight]) => {
            if (ride && Array.isArray(ride.coordinates) && ride.coordinates.length > 1) {
                const line = L.polyline(ride.coordinates, { color, weight, opacity: 0.8 }).addTo(map);
                layers.push(line);
                bounds.push(line.getBounds());
            }
        });
        if (bounds.length) {
            const all = bounds.reduce((acc, b) => acc.extend(b), L.latLngBounds(bounds[0].getSouthWest(), bounds[0].getNorthEast()));
            map.fitBounds(all, { padding: [24, 24] });
        }
        setTimeout(() => map && map.invalidateSize(), 50);
    }

    function current() {
        return items.find(it => !skipped.has(it.id)) || null;
    }

    async function showQuestion() {
        const box = byId('question');
        const item = current();
        renderUpNext();
        if (!item) {
            box.innerHTML = `<div class="text-center py-4">
                <i class="bi bi-check2-circle review-done-icon" aria-hidden="true"></i>
                <h2 id="question-title" class="h5 mt-2">Nothing to review</h2>
                <p class="text-muted mb-0">${skipped.size ? 'You skipped the rest for now. Reload the page to see them again.' : 'Every uncertain match has an answer.'}</p>
            </div>`;
            return;
        }
        box.innerHTML = `<div class="text-center py-4"><div class="spinner-border text-primary" role="status"><span class="visually-hidden">Loading…</span></div></div>`;
        let detail;
        try {
            const q = new URLSearchParams({ kind: item.kind, a: item.a });
            if (item.b != null) q.set('b', item.b);
            detail = await api.get(`/match-review/detail?${q}`);
        } catch (e) {
            box.innerHTML = `<div class="alert alert-warning mb-0">Couldn't load these rides: ${escapeHtml(e.message || '')}</div>`;
            return;
        }
        const metrics = detail.metrics || (item.p95_m != null ? { p95_m: item.p95_m, coverage: item.coverage } : null);
        const extra = item.kind === 'commute'
            ? `${Math.round((item.corridor_share || 0) * 100)}% of it follows your usual ${item.direction === 'home_to_work' ? 'home → work' : 'work → home'} corridor.`
            : item.kind === 'detour'
                ? `${Math.round(((item.ratio || 1) - 1) * 100)}% longer than the route's usual ride.`
                : (metrics ? core.describeMetrics(metrics.p95_m, metrics.coverage) + '.' : '');
        const buttons = core.answerButtons(item.kind).map((b, i) =>
            `<button type="button" class="btn btn-${b.variant} btn-sm" data-answer-index="${i}">${b.label}</button>`).join('');
        box.innerHTML = `
            <h2 id="question-title" class="h4 mb-1">${core.questionTitle(item)}</h2>
            <p class="mb-3">${escapeHtml(item.reason || '')}</p>
            <div class="row g-3">
                <div class="col-lg-8"><div id="review-map" class="review-map" aria-label="Both rides on one map"></div></div>
                <div class="col-lg-4">
                    ${rideLegend(detail.a, COLOR_A, item.kind === 'commute' ? 'This ride' : 'Ride A')}
                    ${rideLegend(detail.b, COLOR_B, item.kind === 'commute' ? 'Your usual route' : (item.kind === 'detour' ? 'Usual ride' : 'Ride B'))}
                    <dl class="review-facts small mt-3 mb-0">
                        <dt>The numbers</dt><dd>${escapeHtml(extra)}</dd>
                        <dt>Current decision</dt><dd>${escapeHtml(core.currentDecision(item))}</dd>
                    </dl>
                </div>
            </div>
            <div class="d-flex flex-wrap gap-2 mt-3" role="group" aria-label="Your answer">${buttons}</div>`;
        box.querySelectorAll('.review-swatch').forEach(el => { el.style.backgroundColor = el.dataset.color; });
        box.querySelectorAll('[data-answer-index]').forEach(btn => {
            btn.addEventListener('click', () => answer(item, core.answerButtons(item.kind)[Number(btn.dataset.answerIndex)].answer));
        });
        map = null;   // the map element was replaced
        drawMap(detail);
        announce(core.questionTitle(item));
    }

    function renderUpNext() {
        const list = byId('upnext');
        const rest = items.filter(it => !skipped.has(it.id)).slice(1, 6);
        list.innerHTML = rest.length
            ? rest.map(it => `<li>${core.questionTitle(it)} <span class="text-muted">— ${escapeHtml(it.reason || '')}</span></li>`).join('')
            : '<li class="text-muted review-upnext-empty">No more questions.</li>';
    }

    async function answer(item, value) {
        if (value === null) {
            skipped.add(item.id);
            announce('Skipped');
            showQuestion();
            return;
        }
        try {
            await api.post('/match-review/answer', core.answerPayload(item, value));
        } catch (e) {
            window.showToast ? showToast(`Couldn't save the answer: ${e.message}`, 'error') : null;
            return;
        }
        items = items.filter(it => it.id !== item.id);
        announce('Answer saved');
        await loadStatus();
        showQuestion();
        if (window.refreshMatchReviewBadge) window.refreshMatchReviewBadge();
    }

    async function loadQueue() {
        try {
            const data = await api.get('/match-review/queue?limit=200');
            items = data.items || [];
            renderStatus(data);
            if (!data.has_review_data) {
                byId('question').innerHTML = `<p class="text-muted mb-0">No review data yet. Run an analysis (Settings → Analyze) and the questions will appear here.</p>`;
                renderUpNext();
                return;
            }
        } catch (e) {
            byId('question').innerHTML = `<div class="alert alert-warning mb-0">Couldn't load the review queue.</div>`;
            return;
        }
        showQuestion();
    }

    async function loadStatus() {
        try {
            const data = await api.get('/match-review/queue?limit=1');
            renderStatus(data);
        } catch (_) { /* keep the old numbers */ }
    }

    function renderStatus(data) {
        byId('status-queue').textContent = `${data.total ?? 0}`;
        byId('status-answers').textContent = `${data.answers ?? 0}`;
        byId('status-pending').textContent = `${data.pending_answers ?? 0}`;
        const btn = byId('btn-apply');
        const note = byId('apply-note');
        btn.disabled = !data.pending_answers || data.analysis_running;
        note.textContent = data.analysis_running
            ? 'An analysis is running; answers saved now apply on the run after it.'
            : 'Answers also apply on the next scheduled analysis.';
    }

    async function applyNow() {
        const btn = byId('btn-apply');
        btn.disabled = true;
        try {
            const res = await api.post('/match-review/apply', {});
            byId('apply-note').textContent = res.regrouping
                ? 'Regrouping in the background. New groups appear when it finishes.'
                : 'An analysis is already running; your answers apply on the next one.';
        } catch (e) {
            btn.disabled = false;
            byId('apply-note').textContent = `Couldn't start the regroup: ${e.message}`;
        }
    }

    function cutoffText(c) {
        return c ? `${Math.round(c.max_p95_deviation_m)} m apart, ${Math.round(c.min_coverage * 100)}% overlap` : '';
    }

    async function loadCalibration() {
        const box = byId('calibration');
        let c;
        try {
            c = await api.get('/match-review/calibration');
        } catch (_) {
            box.textContent = "Couldn't load the calibration.";
            return;
        }
        const undoButton = c.applied
            ? `<button type="button" id="btn-cal-undo" class="btn btn-outline-secondary btn-sm">Undo: go back to ${cutoffText(c.previous || c.base)}</button>`
            : '';
        const undo = c.applied
            ? `<p class="mb-2">Using your fitted cut-offs: ${cutoffText(c.current)} (config: ${cutoffText(c.base)}).</p>${undoButton}`
            : '';
        if (!c.ready) {
            box.innerHTML = `<p class="mb-2">${escapeHtml(c.reason || `After about ${c.needed} answers the app can suggest cut-offs that fit them. You have ${c.answers}.`)}</p>
                <div class="progress review-progress" role="progressbar" aria-label="Answers towards calibration" aria-valuenow="${c.answers}" aria-valuemin="0" aria-valuemax="${c.needed}">
                    <div class="progress-bar" data-width="${Math.min(100, Math.round(100 * c.answers / Math.max(1, c.needed)))}"></div>
                </div>${undo ? `<div class="mt-3">${undo}</div>` : ''}`;
            box.querySelectorAll('[data-width]').forEach(el => { el.style.width = `${el.dataset.width}%`; });
        } else {
            const ho = c.held_out
                ? `<li>On answers the fit didn't see: ${Math.round(c.held_out.fitted * 100)}% right (current cut-offs: ${Math.round(c.held_out.current * 100)}%).</li>`
                : '';
            box.innerHTML = `
                <p class="mb-2">Suggested: <strong>${cutoffText(c.suggested)}</strong> (now ${cutoffText(c.current)}).</p>
                <ul class="mb-2">
                    <li>With your answers: ${escapeHtml(core.groupChangeText(c.estimated_group_change))}; ${c.after.different_would_match} pair${c.after.different_would_match === 1 ? '' : 's'} you marked different would match (now ${c.before.different_would_match}).</li>
                    <li>Agrees with ${c.after.agree} of your ${c.answers} answers (now ${c.before.agree}).</li>
                    ${ho}
                </ul>
                <div class="form-check mb-2">
                    <input class="form-check-input" type="checkbox" id="cal-confirm">
                    <label class="form-check-label" for="cal-confirm">Use these cut-offs and regroup. I can undo this.</label>
                </div>
                <div class="d-flex flex-wrap gap-2">
                    <button type="button" id="btn-cal-apply" class="btn btn-primary btn-sm" disabled>Apply cut-offs</button>
                    ${undoButton}
                </div>`;
            const confirm = byId('cal-confirm');
            const apply = byId('btn-cal-apply');
            confirm.addEventListener('change', () => { apply.disabled = !confirm.checked; });
            apply.addEventListener('click', async () => {
                apply.disabled = true;
                try {
                    await api.post('/match-review/calibration/apply', { confirm: true });
                    announce('New cut-offs applied');
                } catch (e) {
                    announce(`Couldn't apply: ${e.message}`);
                }
                loadCalibration();
                loadStatus();
            });
        }
        const undoBtn = byId('btn-cal-undo');
        if (undoBtn) {
            undoBtn.addEventListener('click', async () => {
                undoBtn.disabled = true;
                try {
                    await api.post('/match-review/calibration/undo', {});
                    announce('Cut-offs restored');
                } catch (e) {
                    announce(`Couldn't undo: ${e.message}`);
                }
                loadCalibration();
                loadStatus();
            });
        }
    }

    document.addEventListener('DOMContentLoaded', () => {
        byId('btn-apply').addEventListener('click', applyNow);
        loadQueue();
        loadCalibration();
    });
})();
