from __future__ import annotations

import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from vinted_mcp import config, mcp_server as m
from vinted_mcp.client import Vinted
from vinted_mcp.http import Response


def _names(allow_writes: bool) -> set[str]:
    server = m.build_server(allow_writes)
    tools = asyncio.run(server.list_tools())
    return {t.name for t in tools}


def test_writes_hidden_by_default() -> None:
    read = _names(False)
    assert {f.__name__ for f in m._READ_TOOLS} == read
    assert not read & {f.__name__ for f in m._WRITE_TOOLS}


def test_writes_registered_with_flag() -> None:
    assert _names(True) == {f.__name__ for f in m._READ_TOOLS + m._WRITE_TOOLS}


def test_no_checkout_tools_without_flag() -> None:
    # Reading purchases (list_purchases) is fine; without --allow-checkout nothing may buy, check out or pay.
    words = {w for n in _names(True) for w in n.split("_")}
    assert not words & {"buy", "checkout", "pay", "payment", "purchase", "bump"}


def test_session_tools_require_login(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("VINTED_COOKIES", raising=False)
    m._init(str(tmp_path / "none.json"), False)
    with pytest.raises(RuntimeError):
        m.list_inbox()
    status = m.session_status()
    assert status["logged_in"] is False and status["writes_enabled"] is False
    assert status["session_state"] == "missing"


@pytest.mark.parametrize("source", ["file", "env"])
@pytest.mark.parametrize(("token", "state", "logged_in"), [
    ("h.eyJleHAiOjk5OTk5OTk5OTl9.s", "anonymous", False),  # {"exp":9999999999}
    ("h.eyJzdWIiOiI0MiJ9.s", "signed_in", True),  # {"sub":"42"}
    ("opaque", "unknown", False),
])
def test_session_status_describes_account_identity(tmp_path, monkeypatch, source, token, state, logged_in) -> None:
    path = str(tmp_path / "session.json")
    monkeypatch.delenv("VINTED_COOKIES", raising=False)
    monkeypatch.setenv("VINTED_DOMAIN", "be")
    if source == "env":
        monkeypatch.setenv("VINTED_COOKIES", f"access_token_web={token}")
    else:
        config.save_session({"domain": "be", "cookies": {"access_token_web": token}}, path)
    m._init(path, False)

    status = m.session_status()
    assert status["session_state"] == state
    assert status["logged_in"] is logged_in
    assert status["domain"] == "be" and status["writes_enabled"] is False
    assert token not in str(status)


@pytest.mark.parametrize("body", [{"message": "Access denied.", "message_code": "FORBIDDEN"}, "<html>Challenge</html>"])
def test_search_reports_access_denied(fake, monkeypatch, body) -> None:
    fake.routes[("GET", "/svc-catalogue/items")] = Response(403, body)
    monkeypatch.setattr(m, "_client", Vinted(domain="be", transport=fake))

    with pytest.raises(ToolError, match=r"Vinted returned HTTP 403: Access denied\.") as error:
        asyncio.run(m.build_server(False).call_tool("search", {"text": "jean à pinces"}))

    assert "Don't retry" in str(error.value)
    assert "cookies" not in str(error.value)
    assert len(fake.calls) == 1


def test_update_draft_tool_forwards_measurements(client, fake, monkeypatch) -> None:
    fake.routes[("GET", "/api/v2/item_upload/items/77")] = Response(200, {"code": 0, "item": {
        "id": 77, "title": "polo", "description": "d", "catalog_id": 5492, "price": "22", "currency": "EUR",
        "photos": [{"id": 11}], "measurement_length": "60",
        "item_attributes": [{"code": "size", "ids": [209]}, {"code": "condition", "ids": [3]}],
    }})
    fake.routes[("PUT", "/api/v2/item_upload/drafts/77")] = Response(200, {"draft": {"id": 77}, "code": 0})
    monkeypatch.setattr(m, "_client", client)
    assert m.update_draft(77, measurement_width=45, size_id=210)["ok"]
    draft = fake.calls[-1]["json"]["draft"]
    assert draft["measurement_width"] == "45" and draft["measurement_length"] == "60"
    assert {"code": "size", "ids": [210]} in draft["item_attributes"]


def test_get_conversation_raw_by_default_compact_on_request(fake, monkeypatch) -> None:
    from tests.test_models_session import _conversation

    fake.routes[("GET", "/messaging/main/conversations/conv-1")] = Response(200, _conversation())
    monkeypatch.setattr(m, "_client", Vinted(domain="es", transport=fake))

    assert m.get_conversation("conv-1", raw=False)["messages"][1]["from"] == "unknown"
    m._client._me = {"id": 42}
    compact = m.get_conversation("conv-1", raw=False)
    assert compact["messages"][1]["from"] == "me"
    assert compact["ok"] is True and compact["transaction_id"] == "77"
    assert "img/" not in str(compact) and len(compact["messages"]) == 6

    raw = m.get_conversation("conv-1")
    assert raw == m.get_conversation("conv-1", raw=True)
    assert raw["ok"] is True and "img/avatar" in str(raw["data"])


def test_get_conversation_reports_errors_unchanged(fake, monkeypatch) -> None:
    fake.routes[("GET", "/messaging/main/conversations/gone")] = Response(404, {"message": "not found"})
    monkeypatch.setattr(m, "_client", Vinted(domain="es", transport=fake))

    out = m.get_conversation("gone", raw=False)
    assert out["ok"] is False and out["status"] == 404


def test_session_status_expired_vs_refreshable(tmp_path, monkeypatch) -> None:
    import base64
    import json
    import time

    def tok(sub: str, exp_in: int) -> str:
        body = base64.urlsafe_b64encode(json.dumps({"sub": sub, "exp": int(time.time()) + exp_in}).encode()).decode().rstrip("=")
        return f"h.{body}.s"

    monkeypatch.delenv("VINTED_COOKIES", raising=False)
    path = str(tmp_path / "session.json")

    # Expired access + expired refresh -> expired
    config.save_session({"domain": "es", "cookies": {
        "access_token_web": tok("42", -10), "refresh_token_web": tok("42", -5),
    }}, path)
    m._init(path, False)
    st = m.session_status()
    assert st["session_state"] == "expired" and st["logged_in"] is False

    # Expired access + unexpired refresh -> still signed_in (refreshable)
    config.save_session({"domain": "es", "cookies": {
        "access_token_web": tok("42", -10), "refresh_token_web": tok("42", 3600),
    }}, path)
    st = m.session_status()
    assert st["session_state"] == "signed_in" and st["logged_in"] is True
    assert st["access_token_expires_in_s"] < 0


@pytest.mark.parametrize(("resp", "expected"), [
    (Response(401, {"code": 100, "message_code": "invalid_authentication_token"}), r"HTTP 401:.*invalid_authentication_token"),
    (Response(429, {"message": "Too many requests"}), r"HTTP 429:.*Too many requests"),
    (Response(200, "<html>challenge</html>"), r"unexpected non-JSON response from search \(HTTP 200\)"),
])
def test_search_surfaces_real_error_instead_of_generic_tool_error(fake, monkeypatch, resp, expected) -> None:
    fake.routes[("GET", "/svc-catalogue/items")] = resp
    monkeypatch.setattr(m, "_client", Vinted(domain="de", transport=fake))

    with pytest.raises(ToolError, match=expected):
        asyncio.run(m.build_server(False).call_tool("search", {"text": "jacke"}))


def test_other_tools_surface_real_error_and_keep_checkout_schema(fake, monkeypatch) -> None:
    fake.routes[("GET", "/api/v2/item_upload/catalogs")] = Response(401, {"code": 100})
    monkeypatch.setattr(m, "_client", Vinted(domain="de", transport=fake))

    server = m.build_server(True, allow_checkout=True)
    with pytest.raises(ToolError, match=r"HTTP 401:.*vinted login"):
        asyncio.run(server.call_tool("list_categories", {}))

    names = {t.name for t in asyncio.run(server.list_tools())}
    assert "checkout_pay" in names and "search" in names


def test_listing_options_fills_color_options(client, fake, monkeypatch) -> None:
    fake.routes[("POST", "/api/v2/item_upload/attributes")] = Response(200, {"code": 0, "attributes": [
        {"code": "size", "configuration": {"title": "Größe", "required": True, "options": [{"id": 1433, "title": "47 mm"}]}},
        {"code": "color", "configuration": None},
    ]})
    fake.routes[("GET", "/catalogs/3035/package_sizes")] = Response(200, {"package_sizes": [{"id": 2, "title": "Mittel"}]})
    fake.routes[("GET", "/api/v2/item_upload/colors")] = Response(200, {"code": 0, "colors": [
        {"id": 1, "title": "Schwarz"}, {"id": 3, "title": "Grau"},
    ]})
    monkeypatch.setattr(m, "_client", client)
    opts = m.listing_options(3035)
    color_attr = next(a for a in opts["attributes"] if a["code"] == "color")
    assert color_attr["options"] == [{"id": 1, "title": "Schwarz"}, {"id": 3, "title": "Grau"}]
