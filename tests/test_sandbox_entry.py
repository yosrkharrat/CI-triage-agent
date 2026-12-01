"""The sandbox job's entrypoint (sandbox/entry.py), run in-process.

It is stdlib only and is not a package module, so it is loaded from its path.
The upload is captured by replacing `urllib.request.urlopen`.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

from ci_triage.sandbox import SETUP_OK, _result

ENTRY = Path(__file__).parent.parent / "sandbox" / "entry.py"
RESULT_URL = ("https://acct.blob.core.windows.net/sandbox-results/x.json"
              "?sv=2023-11-03&sr=b&sp=cw&sig=SECRET")


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sandbox_entry", ENTRY)
    assert spec and spec.loader
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    return entry


class _Sent:
    def __init__(self) -> None:
        self.requests: list = []

    def urlopen(self, req, timeout=None):  # type: ignore[no-untyped-def]
        self.requests.append(req)

        class _Resp:
            def __enter__(self):  # type: ignore[no-untyped-def]
                return self

            def __exit__(self, *a):  # type: ignore[no-untyped-def]
                return False

        return _Resp()


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> _Sent:
    s = _Sent()
    monkeypatch.setattr("urllib.request.urlopen", s.urlopen)
    monkeypatch.setenv("RESULT_URL", RESULT_URL)
    return s


def test_upload_puts_the_result_to_the_sas_url(sent: _Sent) -> None:
    load().upload({"exit_code": 1, "timed_out": False, "output": "boom"})
    [req] = sent.requests
    assert req.get_method() == "PUT" and req.full_url == RESULT_URL
    assert req.headers["X-ms-blob-type"] == "BlockBlob"
    assert json.loads(req.data) == {"exit_code": 1, "timed_out": False, "output": "boom"}


def test_upload_is_create_only(sent: _Sent) -> None:
    load().upload({"exit_code": 0, "timed_out": False, "output": ""})
    [req] = sent.requests
    assert req.headers["If-none-match"] == "*"


def test_the_command_never_sees_the_result_url(sent: _Sent,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI_TRIAGE_SCRIPT", "env")
    assert load().main() == 0
    [req] = sent.requests
    output = json.loads(req.data)["output"]
    assert "RESULT_URL" not in output and "sig=" not in output


def test_a_long_output_keeps_the_setup_marker() -> None:
    raw = SETUP_OK + "\n" + "x" * 100 + "\n" * 2 + ("PASSED test\n" * 10_000) + "FAILED test_y\n"
    clipped = load().clip(raw)
    assert len(clipped) < len(raw)
    assert clipped.startswith(SETUP_OK)
    assert clipped.endswith("FAILED test_y\n")
    assert _result("pytest", "abc", False, 1, False, 0.0, clipped).setup_failed is None
