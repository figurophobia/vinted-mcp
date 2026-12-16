"""Synthetic, offline conversation parsing regressions."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from vinted_mcp import mcp_server
from vinted_mcp.http import Response
from vinted_mcp.models import offer_events


def offer(entity_type, **entity):
    return {"data": {"entity_type": entity_type, "entity": entity}}


def status(monkeypatch, conversation):
    monkeypatch.setattr(mcp_server, "_require_session", lambda: None)
    monkeypatch.setattr(mcp_server, "_client", SimpleNamespace(
        conversation=lambda conversation_id: Response(200, conversation)))
    return mcp_server.get_offer_status("conversation-example")


@pytest.mark.parametrize("side,buyer_direction,seller_direction", [
    ("seller", "incoming", "outgoing"),
    ("buyer", "outgoing", "incoming"),
    (None, "unknown", "unknown"),
    ("unrecognized", "unknown", "unknown"),
])
def test_offer_direction_is_relative_to_current_side(
    monkeypatch, side, buyer_direction, seller_direction,
):
    conversation = {"data": {"current_user_side": side}, "messages": [
        offer("offer_request_message", status=20),
        offer("offer_message"),
    ]}
    original = deepcopy(conversation)
    events = offer_events(conversation)
    assert [event["direction"] for event in events] == [buyer_direction, seller_direction]
    assert all("by_user_id" not in event for event in events)
    assert events[0]["status"] == "accepted"
    assert status(monkeypatch, conversation)["events"] == events
    assert conversation == original


@pytest.mark.parametrize("current", [False, None, True])
def test_only_current_pending_buyer_offer_is_actionable(monkeypatch, current):
    conversation = {"data": {"current_user_side": "seller"}, "messages": [
        offer("offer_request_message", offer_request_id="offer-example", status=10, current=current),
        offer("offer_message", current=True),
    ]}
    original = deepcopy(conversation)
    result = status(monkeypatch, conversation)
    expected = result["events"][0] if current is True else None
    assert result["pending_buyer_offer"] == expected
    assert result["latest"]["kind"] == "seller_offer"
    assert len(result["events"]) == 2
    assert conversation == original


@pytest.mark.parametrize("transaction", [None, "transaction-example"])
def test_order_identifiers_remain_distinct(monkeypatch, transaction):
    conversation = {"conversation_type": "order", "data": {
        "order_id": "order-example", "escrow_order_id": "escrow-example",
        "transaction_id": transaction,
    }}
    original = deepcopy(conversation)
    result = status(monkeypatch, conversation)
    assert result["conversation_type"] == "order"
    assert result["order_id"] == "order-example"
    assert result["escrow_order_id"] == "escrow-example"
    assert result["transaction_id"] == transaction
    assert conversation == original


def test_order_events_expose_only_minimal_system_status(monkeypatch):
    conversation = {"conversation_type": "order", "data": {}, "messages": [
        {"id": "message-sold", "message_type": "legacy_status", "data": {
            "created_at_ts": "2000-01-01T00:00:00Z", "event_type": "success",
            "entity_type": "status_message", "entity": {
                "title": "<b>Sold</b>", "subtitle": "<p>Additional details</p>",
                "template": "example", "actions": [{"example": "omit"}],
                "email": "example@example.invalid", "qr_code": "example",
                "label": "example", "photos": ["example"], "attachments": ["example"],
            }}},
        {"id": "message-pack", "message_type": "legacy_action", "data": {
            "created_at_ts": "2000-01-02T00:00:00Z", "event_type": "label_success",
            "entity_type": "action_message", "entity": {
                "title": "Pack &amp; send (before example deadline)",
                "actions": [{"example": "omit"}],
            }}},
        {"message_type": "text", "data": {"entity_type": "status_message",
                                              "entity": {"title": "Not a system event"}}},
        {"message_type": "legacy_status", "data": {"entity_type": "future_message",
                                                       "entity": {"title": "Opaque"}}},
        offer("offer_request_message", status=20, current=True),
    ]}
    original = deepcopy(conversation)
    result = status(monkeypatch, conversation)
    assert result["order_events"] == [
        {"message_id": "message-sold", "created_at": "2000-01-01T00:00:00Z",
         "event_type": "success", "title": "Sold"},
        {"message_id": "message-pack", "created_at": "2000-01-02T00:00:00Z",
         "event_type": "label_success", "title": "Pack & send (before example deadline)"},
    ]
    assert len(result["events"]) == 1
    assert result["events"][0]["status"] == "accepted"
    assert conversation == original


def test_unknown_order_payloads_do_not_expose_nested_data(monkeypatch):
    conversation = {"conversation_type": "order", "messages": [
        {"id": "message-example", "message_type": "legacy_status", "data": {
            "entity_type": "status_message", "event_type": "future_status",
            "entity": {"title": "Example status"},
        }},
        {"id": {"email": "example@example.invalid"}, "message_type": "legacy_action", "data": {
            "entity_type": "action_message", "event_type": {"actions": ["example"]},
            "created_at_ts": {"attachments": ["example"]}, "entity": {"title": {"label": "example"}},
        }},
    ]}
    original = deepcopy(conversation)
    assert status(monkeypatch, conversation)["order_events"] == [
        {"message_id": "message-example", "event_type": "future_status", "title": "Example status"},
        {},
    ]
    assert conversation == original
    conversation["conversation_type"] = "inquiry"
    assert status(monkeypatch, conversation)["order_events"] == []
