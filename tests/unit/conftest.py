# Copyright 2026 Tony Meyer
# See LICENSE file for licensing details.

"""Shared fixtures for the exim charm's unit tests."""

import grp
import os

import pytest


@pytest.fixture(autouse=True)
def no_root_privileges(monkeypatch: pytest.MonkeyPatch):
    """Stub out group lookups and chown so tests can run as a normal user.

    Several functions in exim.py chown files to the Debian-exim group so
    the daemon can read them. That group doesn't exist outside of a real
    install, and chown-ing to an arbitrary group isn't permitted for a
    non-root user anyway, so fake both calls out for every test.
    """

    class _FakeGroup:
        gr_gid = os.getgid()

    monkeypatch.setattr(grp, "getgrnam", lambda name: _FakeGroup())
    monkeypatch.setattr(os, "chown", lambda *args, **kwargs: None)
