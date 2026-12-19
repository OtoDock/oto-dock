"""A URL's origin as a browser writes it, the one answer the install's own
address, the passkey's expected origin and the sign-in's Collabora origin
read (``core/origins.py``)."""

from __future__ import annotations

import pytest

from core import origins


@pytest.mark.parametrize("url, origin", [
    ("https://otodock.example.com", "https://otodock.example.com"),
    ("https://otodock.example.com:443/", "https://otodock.example.com"),
    ("https://Otodock.Example.com:8443/x", "https://otodock.example.com:8443"),
    ("http://192.168.1.10:8400", "http://192.168.1.10:8400"),
    ("http://[::1]:8400", "http://[::1]:8400"),
    ("  http://example.com:80/a  ", "http://example.com"),
    ("", ""), ("otodock.example.com", ""), ("ftp://otodock.example.com", ""), ("http://example.com:99999", ""),
])
def test_a_urls_origin_is_as_a_browser_writes_it(url, origin):
    assert origins.origin_of(url) == origin


@pytest.mark.parametrize("url, loopback", [
    ("http://localhost:8400", True), ("http://LOCALHOST", True), ("http://app.localhost", True),
    ("http://127.0.0.1:8400", True), ("http://127.1.2.3", True), ("http://[::1]:8400", True),
    ("http://192.168.1.10:8400", False), ("https://otodock.example.com", False),
    ("http://localhost.example.com", False), ("", False),
])
def test_a_loopback_host_names_the_computer_it_is_read_on(url, loopback):
    assert origins.is_loopback(url) is loopback
