/**
 * match-review-core.js — pure helpers for the match review page and the nav
 * badge (#617). No DOM, so tests/js/match-review.test.js runs them in node.
 */
(function (root) {
    'use strict';

    /** Badge text for a queue length; '' hides the badge (empty queue). */
    function badgeText(count) {
        const n = Number(count) || 0;
        if (n <= 0) return '';
        return n > 99 ? '99+' : String(n);
    }

    /** The two numbers behind a match, in words: "tracks 85 m apart, 82% overlap". */
    function describeMetrics(p95m, coverage) {
        if (p95m == null || coverage == null) return '';
        const apart = Math.round(Number(p95m));
        const overlap = Math.round(Number(coverage) * 100);
        return `95% of each track within ${apart} m of the other, ${overlap}% overlap`;
    }

    /** The app's current call for a pair, in words. */
    function currentDecision(item) {
        if (!item) return '';
        if (item.kind === 'commute') return 'Not counted as a commute';
        if (item.kind === 'detour') return 'Same route; detour flag decided by length';
        return item.current === 'same' ? 'Grouped as the same route' : 'Grouped as different routes';
    }

    const TITLES = {
        conflict: 'Your answers disagree',
        groups: 'Are these one route?',
        pair: 'Same route?',
        commute: 'Is this a commute?',
        detour: 'Was this a detour?',
    };

    function questionTitle(item) {
        return (item && TITLES[item.kind]) || 'Same route?';
    }

    /** Buttons for a question: [{answer, label, variant}]; answer null = Skip. */
    function answerButtons(kind) {
        if (kind === 'commute' || kind === 'detour') {
            return [
                { answer: 'yes', label: 'Yes', variant: 'primary' },
                { answer: 'no', label: 'No', variant: 'outline-primary' },
                { answer: null, label: 'Skip', variant: 'link' },
            ];
        }
        if (kind === 'conflict') {
            return [
                { answer: 'same', label: 'Same route', variant: 'primary' },
                { answer: 'different', label: 'Different', variant: 'outline-primary' },
                { answer: null, label: 'Skip', variant: 'link' },
            ];
        }
        return [
            { answer: 'same', label: 'Same route', variant: 'primary' },
            { answer: 'different', label: 'Different', variant: 'outline-primary' },
            { answer: 'unsure', label: 'Not sure', variant: 'outline-secondary' },
            { answer: null, label: 'Skip', variant: 'link' },
        ];
    }

    /** Request body for an answer. */
    function answerPayload(item, answer) {
        const body = { kind: item.kind, a: item.a, answer };
        if (item.b != null && item.kind !== 'commute' && item.kind !== 'detour') body.b = item.b;
        if (item.kind === 'commute') body.direction = item.direction;
        return body;
    }

    /** "6 fewer groups" / "2 more groups" / "no change in group count". */
    function groupChangeText(delta) {
        const n = Number(delta) || 0;
        if (n === 0) return 'about the same number of groups';
        return n < 0 ? `about ${-n} fewer group${n === -1 ? '' : 's'}` : `about ${n} more group${n === 1 ? '' : 's'}`;
    }

    const api = {
        badgeText, describeMetrics, currentDecision, questionTitle, answerButtons,
        answerPayload, groupChangeText,
    };
    root.MatchReviewCore = api;
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);
