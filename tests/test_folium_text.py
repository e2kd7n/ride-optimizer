"""Tests for src/folium_text.py: Folium text escaping and CSP nonce stamping (#681)."""

import re

import pytest

from src.folium_text import folium_escape, is_valid_nonce, stamp_csp_nonce

NONCE = 'AbCdEfGhIjKlMnOpQrStUv'


def _real_tags(html):
    """(tag, has_our_nonce) for each start tag the browser would build."""
    from html.parser import HTMLParser

    found = []

    class P(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag in ('script', 'style'):
                found.append((tag, dict(attrs).get('nonce') == NONCE))

    P().feed(html)
    return found


def test_folium_escape_neutralises_template_literal_breakouts():
    out = folium_escape('a`b${c}\\<script>')
    assert '`' not in out and '$' not in out and '\\' not in out and '<' not in out


@pytest.mark.parametrize('nonce,ok', [
    (NONCE, True),
    ('short', False),
    ('x" onload="alert(1)', False),
    (None, False),
    ('A' * 200, False),
])
def test_nonce_validation(nonce, ok):
    assert is_valid_nonce(nonce) is ok


def test_stamps_every_real_script_and_style_tag():
    html = (
        '<!DOCTYPE html>\n<html><head>\n'
        '<script src="https://cdn.example/leaflet.js"></script>\n'
        '<style>html, body {width: 100%;}</style>\n'
        '<SCRIPT>var x = 1;</SCRIPT>\n'
        '</head><body><script>\nvar y = 2;\n</script></body></html>'
    )
    out = stamp_csp_nonce(html, NONCE)
    assert _real_tags(out) == [('script', True), ('style', True), ('script', True), ('script', True)]
    assert out.count(f'nonce="{NONCE}"') == 4


def test_script_text_inside_a_script_is_not_stamped():
    # Popup HTML lives inside JS strings; a "<script" substring there is raw
    # text, not a tag. The old client-side regex nonced it (#681).
    html = '<script>var popup = $(`<div><script>alert(1)</div>`); var s = "<style>";</script>'
    out = stamp_csp_nonce(html, NONCE)
    assert out.count('nonce=') == 1
    assert out.startswith(f'<script nonce="{NONCE}">')
    assert '`<div><script>alert(1)' in out


def test_existing_nonce_left_alone():
    html = '<script nonce="other">1</script><style>a{}</style>'
    out = stamp_csp_nonce(html, NONCE)
    assert '<script nonce="other">' in out
    assert f'<style nonce="{NONCE}">' in out


def test_invalid_nonce_refused():
    with pytest.raises(ValueError):
        stamp_csp_nonce('<script></script>', '"><script>')


def test_real_folium_map_fully_stamped():
    folium = pytest.importorskip('folium')
    m = folium.Map(location=[0, 0], zoom_start=3)
    folium.Marker([0, 0], popup=folium.Popup(folium_escape('<script>x</script> `${1}`'), max_width=300),
                  tooltip=folium_escape('Ride <b>`$`</b>')).add_to(m)
    html = m.get_root().render() + '<script>/* highlight */</script>'
    out = stamp_csp_nonce(html, NONCE)
    tags = _real_tags(out)
    assert tags and all(ok for _, ok in tags)
    # Nothing outside real tags gained a nonce.
    assert len(re.findall(r'nonce="', out)) == len(tags)
