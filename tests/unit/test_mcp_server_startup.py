from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from appbuilder import mcp_server

requires_fastmcp = pytest.mark.skipif(
    importlib.util.find_spec("fastmcp") is None,
    reason='requires optional server dependencies: install appbuilder[server]',
)


class _FakeMcp:
    def __init__(self, run_calls: list[str | None]) -> None:
        self.run_calls = run_calls

    def run(self) -> None:
        self.run_calls.append(os.environ.get("FASTMCP_CHECK_FOR_UPDATES"))


def test_main_defaults_fastmcp_update_lookup_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FASTMCP_CHECK_FOR_UPDATES", raising=False)
    run_calls: list[str | None] = []
    monkeypatch.setattr(mcp_server, "create_mcp_server", lambda: _FakeMcp(run_calls))

    mcp_server.main()

    assert run_calls == ["off"]


def test_main_preserves_explicit_fastmcp_update_lookup_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FASTMCP_CHECK_FOR_UPDATES", "prerelease")
    run_calls: list[str | None] = []
    monkeypatch.setattr(mcp_server, "create_mcp_server", lambda: _FakeMcp(run_calls))

    mcp_server.main()

    assert run_calls == ["prerelease"]


@requires_fastmcp
def test_mcp_startup_does_not_call_fastmcp_update_http_path(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    probe = tmp_path / "mcp_update_probe.py"
    probe.write_text(
        "\n".join(
            [
                "from appbuilder import mcp_server",
                "",
                "def fail_update_request(*args, **kwargs):",
                "    raise AssertionError('FastMCP update-check HTTP path was invoked')",
                "",
                "original_create = mcp_server.create_mcp_server",
                "",
                "def create_and_block_update_request():",
                "    mcp = original_create()",
                "    from fastmcp.utilities import version_check",
                "",
                "    version_check.httpx.get = fail_update_request",
                "    return mcp",
                "",
                "mcp_server.create_mcp_server = create_and_block_update_request",
                "mcp_server.main()",
            ]
        ),
        encoding="utf-8",
    )
    env = os.environ.copy()
    env.pop("FASTMCP_CHECK_FOR_UPDATES", None)
    env["FASTMCP_SHOW_SERVER_BANNER"] = "1"
    env["FASTMCP_HOME"] = str(tmp_path / "fastmcp-home")
    pythonpath = str(repo_root)
    if env.get("PYTHONPATH"):
        pythonpath += os.pathsep + env["PYTHONPATH"]
    env["PYTHONPATH"] = pythonpath

    result = subprocess.run(
        [sys.executable, str(probe)],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert "FastMCP update-check HTTP path was invoked" not in result.stderr


def test_create_mcp_server_reports_missing_optional_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "fastmcp", None)

    with pytest.raises(RuntimeError, match="EdgeForge is not on PyPI") as exc_info:
        mcp_server.create_mcp_server()

    message = str(exc_info.value)
    assert "python -m pip install -c requirements-lock.txt -r requirements.txt" in message
    assert 'python -m pip install "<path to the appbuilder wheel>[server]"' in message
    assert 'pip install "appbuilder' not in message


def test_main_prints_missing_optional_dependency_without_traceback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def missing_dependency() -> object:
        raise mcp_server._ServerDependencyError(mcp_server.SERVER_DEPENDENCY_MESSAGE)

    monkeypatch.setattr(mcp_server, "create_mcp_server", missing_dependency)

    with pytest.raises(SystemExit) as exc_info:
        mcp_server.main()

    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "EdgeForge is not on PyPI" in captured.err
    assert "python -m pip install -c requirements-lock.txt -r requirements.txt" in captured.err
    assert 'python -m pip install "<path to the appbuilder wheel>[server]"' in captured.err
    assert 'pip install "appbuilder' not in captured.err
    assert "Traceback" not in captured.err
