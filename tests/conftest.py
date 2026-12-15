"""Unit/integration tests must stub remote HTTP; loopback fixtures remain real."""

from __future__ import annotations

import ipaddress
import urllib.error
import urllib.request
from urllib.parse import urlsplit

import pytest


@pytest.fixture(autouse=True)
def isolated_test_http(monkeypatch, request):
    original = urllib.request.OpenerDirector.open

    def open_fixture(opener, fullurl, *args, **kwargs):
        url = fullurl.full_url if isinstance(fullurl, urllib.request.Request) else str(fullurl)
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        try:
            local = ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = host.lower() == "localhost"
        official_debian = (
            request.node.get_closest_marker("real_debian_download") is not None
            and parsed.scheme == "https"
            and parsed.username is None
            and parsed.password is None
            and (
                (host == "cloud.debian.org" and parsed.path.startswith("/images/cloud/"))
                or (host == "cloudfront.debian.net" and parsed.path.startswith("/cdimage/cloud/"))
                or (
                    host == "chuangtzu.ftp.acc.umu.se"
                    and parsed.path.startswith(("/images/cloud/", "/cdimage/cloud/"))
                )
            )
        )
        if not local and not official_debian:
            raise urllib.error.URLError("Remote HTTP is disabled in tests; stub the transport")
        return original(opener, fullurl, *args, **kwargs)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", open_fixture)


def pytest_runtest_logreport(report):
    """Name failed tests in CI annotations, where logs may be unreachable."""
    import os

    if not report.failed or os.environ.get("GITHUB_ACTIONS") != "true":
        return
    nodeid = (
        report.nodeid.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    )
    path = report.nodeid.split("::", 1)[0]
    print(f"::error file={path},line=1,title=pytest::{nodeid}", flush=True)


def pytest_collectreport(report):
    import os

    if report.failed and os.environ.get("GITHUB_ACTIONS") == "true":
        nodeid = report.nodeid.replace("%", "%25").replace("\n", "%0A")
        print(f"::error title=pytest collection::{nodeid}", flush=True)
