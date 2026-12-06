from __future__ import annotations

import base64
import json
import os
import sys
import time
import types

import pytest

from vinted_mcp import session as sess
from vinted_mcp.cli.main import build_parser, cmd_login
from vinted_mcp.http import Response
from vinted_mcp.session import SessionError, _browser_candidates, find_browser_executable, login_wizard


def _tok(sub: str | None, exp_in: int) -> str:
    payload: dict = {"exp": int(time.time()) + exp_in, "iat": int(time.time())}
    if sub is not None:
        payload["sub"] = sub
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"h.{body}.s"


def _touch(path: os.PathLike | str) -> str:
    p = str(path)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(b"")
    return p


def test_find_browser_explicit_valid_wins_over_env(tmp_path, monkeypatch) -> None:
    exe = _touch(tmp_path / "custom-chrome.exe")
    monkeypatch.setenv("VINTED_BROWSER_PATH", str(tmp_path / "missing-env-chrome"))
    assert find_browser_executable(exe) == exe


def test_find_browser_explicit_missing_raises(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("VINTED_BROWSER_PATH", raising=False)
    missing = str(tmp_path / "does-not-exist.exe")
    with pytest.raises(SessionError, match="browser executable not found"):
        find_browser_executable(missing)
    with pytest.raises(SessionError, match="browser executable not found"):
        find_browser_executable(str(tmp_path))


def test_find_browser_env_var_valid_and_missing(tmp_path, monkeypatch) -> None:
    exe = _touch(tmp_path / "env-chrome")
    monkeypatch.setenv("VINTED_BROWSER_PATH", exe)
    assert find_browser_executable() == exe

    monkeypatch.setenv("VINTED_BROWSER_PATH", str(tmp_path / "missing-chrome"))
    with pytest.raises(SessionError, match="VINTED_BROWSER_PATH"):
        find_browser_executable()


def test_find_browser_windows_candidates_order_and_dedup(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("VINTED_BROWSER_PATH", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    pf = str(tmp_path / "Program Files")
    pf86 = str(tmp_path / "Program Files (x86)")
    local = str(tmp_path / "LocalAppData")
    monkeypatch.setenv("PROGRAMFILES", pf)
    monkeypatch.setenv("PROGRAMFILES(X86)", pf86)
    monkeypatch.setenv("LOCALAPPDATA", local)

    cands = _browser_candidates()
    assert cands == [
        os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(pf, "Chromium", "Application", "chrome.exe"),
        os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
    ]

    # Deduplicates when PROGRAMFILES and PROGRAMFILES(X86) resolve to the same dir (preserving order).
    monkeypatch.setenv("PROGRAMFILES(X86)", pf)
    deduped = _browser_candidates()
    assert deduped == [
        os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(pf, "Chromium", "Application", "chrome.exe"),
        os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
    ]

    # Priority resolution: Edge < Chromium < LocalAppData Chrome < PF Chrome.
    monkeypatch.setenv("PROGRAMFILES(X86)", pf86)
    edge = _touch(os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"))
    assert find_browser_executable() == edge

    edge86 = _touch(os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"))
    assert find_browser_executable() == edge86

    chromium = _touch(os.path.join(pf, "Chromium", "Application", "chrome.exe"))
    assert find_browser_executable() == chromium

    chrome_local = _touch(os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"))
    assert find_browser_executable() == chrome_local

    chrome_pf = _touch(os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"))
    assert find_browser_executable() == chrome_pf


def test_find_browser_macos_candidates(monkeypatch) -> None:
    monkeypatch.delenv("VINTED_BROWSER_PATH", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    chromium = "/Applications/Chromium.app/Contents/MacOS/Chromium"
    assert _browser_candidates() == [chrome, chromium]

    existing = {chromium}
    monkeypatch.setattr(os.path, "isfile", lambda p: p in existing)
    assert find_browser_executable() == chromium

    existing.add(chrome)
    assert find_browser_executable() == chrome


def test_find_browser_linux_candidates(monkeypatch) -> None:
    monkeypatch.delenv("VINTED_BROWSER_PATH", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    expected = [
        "/usr/bin/chromium",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome-stable",
    ]
    assert _browser_candidates() == expected

    existing = {"/usr/bin/google-chrome-stable"}
    monkeypatch.setattr(os.path, "isfile", lambda p: p in existing)
    assert find_browser_executable() == "/usr/bin/google-chrome-stable"

    existing.add("/usr/bin/google-chrome")
    assert find_browser_executable() == "/usr/bin/google-chrome"

    existing.add("/usr/bin/chromium")
    assert find_browser_executable() == "/usr/bin/chromium"


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_find_browser_fallback_to_none(platform: str, monkeypatch) -> None:
    monkeypatch.delenv("VINTED_BROWSER_PATH", raising=False)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(os.path, "isfile", lambda p: False)
    assert find_browser_executable() is None


def test_login_wizard_creates_profile_clears_stale_and_passes_executable(tmp_path, monkeypatch) -> None:
    exe = _touch(tmp_path / "chrome.exe")
    profile_dir = tmp_path / "nested" / "browser-profile"
    session_path = tmp_path / "session.json"
    monkeypatch.setattr(sess, "WIZARD_PROFILE", str(profile_dir))

    stale_cookies = [
        {"name": "refresh_token_web", "value": "stale-rt"},
        {"name": "access_token_web", "value": _tok("42", -3600)},
    ]
    fresh_access = _tok("42", 3600)
    fresh_cookies = [
        {"name": "refresh_token_web", "value": "fresh-rt"},
        {"name": "access_token_web", "value": fresh_access},
    ]

    recorded: dict = {"cleared": [], "launch_kwargs": None, "goto": None, "closed": False}

    class FakePage:
        def __init__(self) -> None:
            self.waits = 0

        def goto(self, url: str) -> None:
            recorded["goto"] = url

        def wait_for_timeout(self, ms: int) -> None:
            self.waits += 1

    class FakeContext:
        def __init__(self) -> None:
            self.pages = [FakePage()]
            self._cookie_calls = 0

        def cookies(self, origin: str) -> list[dict]:
            self._cookie_calls += 1
            if self._cookie_calls == 1:
                return list(stale_cookies)
            if self._cookie_calls == 2:
                # Stale/anonymous state before user completes login
                return [{"name": "refresh_token_web", "value": "anon-rt"},
                        {"name": "access_token_web", "value": _tok(None, 3600)}]
            return list(fresh_cookies)

        def clear_cookies(self, *, name: str | None = None) -> None:
            recorded["cleared"].append(name)

        def close(self) -> None:
            recorded["closed"] = True

    class FakeChromium:
        def launch_persistent_context(self, user_data_dir: str, **kwargs):
            recorded["user_data_dir"] = user_data_dir
            recorded["launch_kwargs"] = kwargs
            return FakeContext()

    class FakePlaywrightCM:
        def __enter__(self):
            return types.SimpleNamespace(chromium=FakeChromium())

        def __exit__(self, exc_type, exc, tb):
            return False

    fake_pw_mod = types.ModuleType("playwright")
    fake_sync_mod = types.ModuleType("playwright.sync_api")
    fake_sync_mod.sync_playwright = lambda: FakePlaywrightCM()
    monkeypatch.setitem(sys.modules, "playwright", fake_pw_mod)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_mod)

    result = login_wizard(domain="de", path=str(session_path), timeout_s=30, executable=exe)
    assert profile_dir.is_dir()
    assert recorded["user_data_dir"] == str(profile_dir)
    assert recorded["launch_kwargs"]["executable_path"] == exe
    assert recorded["launch_kwargs"]["headless"] is False
    assert set(recorded["cleared"]) == {"access_token_web", "refresh_token_web"}
    assert recorded["goto"] == "https://www.vinted.de/member/signup/select_type?ref_url=%2F"
    assert recorded["closed"] is True
    assert result["source"] == "wizard"
    assert result["domain"] == "de"
    assert result["cookies"]["refresh_token_web"] == "fresh-rt"
    assert result["cookies"]["access_token_web"] == fresh_access


def test_cli_login_browser_path_arg_forwarded(tmp_path, monkeypatch, capsys) -> None:
    calls: list[tuple] = []

    def fake_wizard(domain, path, executable=None):
        calls.append((domain, path, executable))
        return {"domain": domain or "de", "source": "wizard", "cookies": {"access_token_web": "a", "refresh_token_web": "r"}}

    class FakeClient:
        def __init__(self) -> None:
            self.http = types.SimpleNamespace(on_unauthorized=lambda: True)

        def get(self, kind: str, ep: str) -> Response:
            return Response(200, {"user": {"id": 123, "login": "tobias"}})

    monkeypatch.setattr("vinted_mcp.cli.main.login_wizard", fake_wizard)
    monkeypatch.setattr("vinted_mcp.cli.main.build_client", lambda path=None: FakeClient())

    session_file = str(tmp_path / "session.json")
    args = build_parser().parse_args([
        "--session", session_file,
        "login", "--wizard", "--domain", "de", "--browser-path", "/custom/chrome",
    ])
    cmd_login(args)
    assert calls == [("de", session_file, "/custom/chrome")]
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["login"] == "tobias" and out["source"] == "wizard"

    # Without --browser-path, executable=None is passed.
    calls.clear()
    args2 = build_parser().parse_args(["--session", session_file, "login", "--wizard"])
    cmd_login(args2)
    assert calls == [(None, session_file, None)]
