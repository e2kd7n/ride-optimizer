"""Tests for legacy/folium_text.py: escaping free text for the legacy CLI's Folium maps."""

from legacy.folium_text import folium_escape


def test_folium_escape_neutralises_template_literal_breakouts():
    out = folium_escape('a`b${c}\\<script>')
    assert '`' not in out and '$' not in out and '\\' not in out and '<' not in out
