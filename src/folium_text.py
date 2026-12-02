"""Escape free text (Strava ride/route names, place labels) for Folium maps.

Folium embeds tooltip text and popup HTML *raw* inside JavaScript template
literals, e.g. ``bindTooltip(`<div>{{ text }}</div>`)`` and
``$(`{{ popup_html }}`)``. ``html.escape`` stops a name from closing the
``<script>`` block, but a backtick would end the template literal and ``${…}``
would be evaluated as JavaScript. Encode those (and backslash, which would
otherwise form escape sequences) as HTML entities too: they render identically
once Leaflet puts the string into the DOM.
"""
import re
from html import escape
from html.parser import HTMLParser

# secrets.token_urlsafe output; anything else is refused so it can't break
# out of the attribute it's written into.
_NONCE_RE = re.compile(r'[A-Za-z0-9_-]{16,128}')


def is_valid_nonce(nonce) -> bool:
    return isinstance(nonce, str) and bool(_NONCE_RE.fullmatch(nonce))


class _NonceTargets(HTMLParser):
    """Collect the offsets of real ``<script>``/``<style>`` start tags.

    A tokenizer, not a regex: text *inside* a script or style element (JS
    strings holding popup HTML, say) is raw text to the parser, so a
    ``<script`` substring there is never mistaken for a tag (#681).
    """

    def __init__(self, html: str):
        super().__init__(convert_charrefs=False)
        self._line_starts = [0]
        for m in re.finditer('\n', html):
            self._line_starts.append(m.end())
        self.targets = []  # (offset just after the tag name, already has nonce)
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            line, col = self.getpos()
            offset = self._line_starts[line - 1] + col + 1 + len(tag)
            self.targets.append((offset, any(name == 'nonce' for name, _ in attrs)))

    handle_startendtag = handle_starttag


def stamp_csp_nonce(html: str, nonce: str) -> str:
    """Add ``nonce="..."`` to every real inline-capable tag in ``html``.

    Used on server-rendered Folium maps that commute.js loads into a blob:
    iframe, which inherits the embedding page's CSP and so its nonce.
    """
    if not is_valid_nonce(nonce):
        raise ValueError('invalid CSP nonce')
    out, prev = [], 0
    for offset, has_nonce in _NonceTargets(html).targets:
        if has_nonce:
            continue
        out.append(html[prev:offset])
        out.append(f' nonce="{nonce}"')
        prev = offset
    out.append(html[prev:])
    return ''.join(out)


def folium_escape(value) -> str:
    """HTML-escape ``value`` and make it inert inside a JS template literal."""
    return (
        escape(str(value))
        .replace('\\', '&#92;')
        .replace('`', '&#96;')
        .replace('$', '&#36;')
    )
