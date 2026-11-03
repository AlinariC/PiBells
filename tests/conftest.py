"""All controller tests are silent and cannot contact physical equipment.

Tests that exercise transports must supply explicit fakes. Merely forgetting a
mock must never start an audio process or reach a production controller.
"""

import os
import socket
import subprocess
import urllib.request

import pytest


os.environ["PIBELLS_DISABLE_DAEMON"] = "1"
os.environ["PIBELLS_DISABLE_THREADHALL_SYNC"] = "1"


@pytest.fixture(autouse=True)
def prevent_physical_io(monkeypatch):
    def forbidden_process(*args, **kwargs):
        raise AssertionError("Real subprocesses are forbidden in silent controller tests")

    def forbidden_request(*args, **kwargs):
        raise AssertionError("Real HTTP requests are forbidden in isolated controller tests")

    original_socket = socket.socket

    class IsolatedSocket(original_socket):
        def connect(self, address):
            raise AssertionError("Real socket connections are forbidden in controller tests")

        def connect_ex(self, address):
            raise AssertionError("Real socket connections are forbidden in controller tests")

        def sendto(self, *args, **kwargs):
            raise AssertionError("Real UDP sends are forbidden in controller tests")

    monkeypatch.setattr(subprocess, "Popen", forbidden_process)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden_request)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", forbidden_request)
    monkeypatch.setattr(socket, "socket", IsolatedSocket)
