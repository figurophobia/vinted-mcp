"""Compact, JSON-friendly views of Vinted payloads."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from html import unescape
from typing import Any, Optional


@dataclass
class Item:
    """A listing as returned by search, wardrobes and favourites."""

    id: int
    title: str
    price: Optional[str] = None
    currency: Optional[str] = None
    total_price: Optional[str] = None
    brand: Optional[str] = None
    condition: Optional[str] = None
    size: Optional[str] = None
    url: Optional[str] = None
    photo: Optional[str] = None
    seller_id: Optional[int] = None
    seller_login: Optional[str] = None
    favourite_count: Optional[int] = None
    view_count: Optional[int] = None
    status: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = asdict(self)
        return {k: v for k, v in d.items() if v not in (None, {}, "")}


def _money(m: Any) -> tuple[Optional[str], Optional[str]]:
    if isinstance(m, dict):
        return m.get("amount"), m.get("currency_code")
    if m is None:
        return None, None
    return str(m), None


def _photo_url(it: dict) -> Optional[str]:
    p = it.get("photo") or (it.get("photos") or [None])[0]
    if not isinstance(p, dict):
        return None
    return p.get("url") or p.get("full_size_url")


def item_from_api(it: dict, web_base: str = "") -> Item:
    """Map a catalogue / wardrobe / favourites item dict to :class:`Item`."""
    price, cur = _money(it.get("price"))
    if cur is None:
        cur = it.get("currency")
    total, _ = _money(it.get("total_item_price"))
    box = it.get("item_box") or {}
    user = it.get("user") or {}
    url = it.get("url") or it.get("path")
    if url and url.startswith("/"):
        url = web_base + url
    status_flags = {
        k: it[k]
        for k in ("is_reserved", "is_hidden", "is_closed", "is_draft", "is_processing", "item_closing_action",
                  "item_alert_type")
        if it.get(k) not in (None, False)
    }
    cond = it.get("status")
    if not isinstance(cond, str):
        cond = None
    second = box.get("second_line") or ""
    size = it.get("size_title") or it.get("size")
    if not cond and second:
        # "M · Muy bueno" or just "Muy bueno"
        parts = [p.strip() for p in second.split("·")]
        cond = parts[-1]
        if len(parts) > 1 and not size:
            size = parts[0]
    return Item(
        id=int(it.get("id") or it.get("item_id")),
        title=it.get("title") or "",
        price=price,
        currency=cur,
        total_price=total,
        # In search results item_box.first_line is the brand; in wardrobes it is a "N views" counter.
        brand=it.get("brand_title") or (it.get("brand") if isinstance(it.get("brand"), str) else None)
        or (box.get("first_line") if it.get("content_source") == "search" else None),
        condition=cond,
        size=size if isinstance(size, str) else None,
        url=url,
        photo=_photo_url(it),
        seller_id=user.get("id"),
        seller_login=user.get("login"),
        favourite_count=it.get("favourite_count"),
        view_count=it.get("view_count"),
        status=status_flags,
    )


# --- item page (RSC payload) ------------------------------------------------

_PUSH = re.compile(r"self\.__next_f\.push\(\[1,(\".*?\")\]\)</script>", re.S)


def rsc_payload(html: str) -> str:
    """Concatenate the Next.js flight chunks embedded in a page."""
    out = []
    for m in _PUSH.finditer(html):
        try:
            out.append(json.loads(m.group(1)))
        except ValueError:
            continue
    return "".join(out)


def extract_plugins(html: str) -> list[dict]:
    """Return the item page's ``plugins`` list (summary, attributes, description, seller...)."""
    rsc = rsc_payload(html)
    dec = json.JSONDecoder()
    best: list[dict] = []
    for m in re.finditer(r'\{"plugins":\s*\[', rsc):
        i = m.start()
        try:
            obj, _ = dec.raw_decode(rsc, i)
        except ValueError:
            continue
        plugins = obj.get("plugins") or []
        if len(plugins) > len(best):
            best = plugins
    return best


def extract_ld_json(html: str) -> dict:
    m = re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    if not m:
        return {}
    try:
        d = json.loads(m.group(1))
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def item_details_from_page(html: str, item_id: int) -> dict:
    """Flatten an item page into a details dict (title, price, attributes, seller...)."""
    plugins = extract_plugins(html)
    ld = extract_ld_json(html)
    out: dict[str, Any] = {"id": item_id}
    offers = ld.get("offers") or {}
    if ld:
        out.update({
            "title": ld.get("name"),
            "description": ld.get("description"),
            "price": str(offers.get("price")) if offers.get("price") is not None else None,
            "currency": offers.get("priceCurrency"),
            "availability": offers.get("availability"),
            "url": offers.get("url"),
            "brand": (ld.get("brand") or {}).get("name"),
            "category": ld.get("category"),
        })
    attrs: dict[str, Any] = {}
    for p in plugins:
        name = p.get("name")
        data = p.get("data") or {}
        if name == "attributes":
            for a in data.get("attributes") or []:
                d = a.get("data") or {}
                attrs[a.get("code") or d.get("title")] = d.get("value")
        elif name == "description":
            out["description"] = data.get("description") or out.get("description")
            if data.get("translated_description"):
                out["translated_description"] = data["translated_description"]
        elif name == "user_info_header":
            out["seller"] = {
                k: data.get(k)
                for k in ("name", "feedback_count", "feedback_reputation", "business", "badges", "last_seen", "location")
                if data.get(k) not in (None, [], "")
            }
            if data.get("seller_id") is not None and "seller_id" not in out:
                out["seller_id"] = data["seller_id"]
        elif name in ("ask_seller", "buy", "make_offer", "bump"):
            for k in ("can_buy", "instant_buy", "is_hidden", "is_reserved", "is_closed", "seller_id", "reservation", "offer_price"):
                if k in data and k not in out:
                    out[k] = data[k]
            if data.get("photos") and "photos" not in out:
                out["photos"] = [
                    ph.get("url") or ph.get("full_size_url") or next(
                        (t.get("url") for t in ph.get("thumbnails") or [] if t.get("url")), None)
                    for ph in data["photos"]
                ]
        elif name == "high_demand_signal_info" and data.get("title"):
            out["signal"] = data["title"]
        elif name == "summary":
            out["summary"] = [
                " ".join(str(e.get("value", "")) for e in line.get("elements", []) if e.get("value"))
                for line in data.get("lines") or []
            ]
    if attrs:
        out["attributes"] = attrs
    out["plugins_seen"] = [p.get("name") for p in plugins]
    return {k: v for k, v in out.items() if v not in (None, "", [], {})}


# --- offers -----------------------------------------------------------------

#: ``offer_request`` status codes seen in conversations.
OFFER_STATUS = {10: "pending", 20: "accepted", 30: "rejected", 40: "expired", 50: "canceled"}


def offer_events(conversation: dict) -> list[dict]:
    """Offer history of a conversation: buyer requests and seller offers, oldest first.

    ``kind`` is ``"buyer_offer"`` (an ``offer_request``; the seller answers it
    with ``respond_offer``) or ``"seller_offer"`` (a price the seller proposed;
    for the buyer, accepting it means checking out, which is done by hand).
    ``direction`` is relative to ``data.current_user_side`` (buyer/seller),
    or ``unknown`` when that side is unavailable. No sender identity is inferred.
    An accepted offer is not payment confirmation.
    """
    events: list[dict] = []
    side = (conversation.get("data") or {}).get("current_user_side")
    for m in conversation.get("messages") or []:
        data = m.get("data") or {}
        ent = data.get("entity") or {}
        etype = data.get("entity_type")
        if etype not in ("offer_request_message", "offer_message"):
            continue
        price = ent.get("price") or {}
        initiator = "buyer" if etype == "offer_request_message" else "seller"
        ev = {
            "direction": ("outgoing" if side == initiator else "incoming")
            if side in ("buyer", "seller") else "unknown",
            "kind": "buyer_offer" if etype == "offer_request_message" else "seller_offer",
            "id": ent.get("offer_request_id") or data.get("id"),
            "price": price.get("amount"),
            "currency": price.get("currency_code") or ent.get("currency"),
            "original_price": (ent.get("original_price") or {}).get("amount"),
            "by_user_id": ent.get("user_id"),
            "current": ent.get("current"),
            "created_at": data.get("created_at_ts"),
            "transaction_id": ent.get("transaction_id"),
        }
        if etype == "offer_request_message":
            ev["status"] = OFFER_STATUS.get(ent.get("status"), ent.get("status"))
            ev["status_title"] = ent.get("status_title")
        events.append({k: v for k, v in ev.items() if v is not None})
    return events


_TAG = re.compile(r"<br\s*/?>|<[^>]+>")
MESSAGE_TEXT_LIMIT = 2000


def _plain(text: Any) -> Optional[str]:
    """Visible text of a Vinted label: ``<br/>`` becomes a newline, other tags are dropped."""
    if not isinstance(text, str) or not text:
        return None
    out = _TAG.sub(lambda m: "\n" if m.group(0).lower().startswith("<br") else "", text).strip()
    return out or None


def conversation_from_api(conv: dict, my_id: int | str | None = None) -> dict:
    """Compact view of ``GET /messaging/main/conversations/{id}``.

    Keeps what an agent reads and acts on: who wrote each message (``me``,
    ``them``, ``unknown`` or ``vinted`` for system notices), the text, offers with their ids
    and status, and sale/shipping/cancellation notices. Drops photo
    thumbnails, avatars and item photo sets, which are most of the payload.
    ``entity_id`` is the id ``delete_message`` expects; ``offer_request_id``
    and ``transaction_id`` are the ids ``respond_offer`` and ``send_offer`` use.
    """
    data = conv.get("data") or {}
    others = {}
    for u in conv.get("opposite_users") or []:
        d = u.get("data") or {}
        if d.get("id") is not None:
            others[str(d["id"])] = {k: v for k, v in {
                "id": d.get("id"),
                "login": d.get("login_name"),
                "location": d.get("location_description"),
                "last_logged_in_at": d.get("last_logged_in_at"),
            }.items() if v is not None}

    messages = []
    for m in conv.get("messages") or []:
        md = m.get("data") or {}
        ent = md.get("entity") or {}
        etype = md.get("entity_type")
        sender = m.get("sender_id")
        if sender is None:
            sender = ent.get("user_id")
        who = "unknown"
        if sender in (0, "0") or (sender is None and etype in ("status_message", "action_message")):
            who = "vinted"
        elif sender is not None and str(sender) in others:
            who = "them"
        elif my_id is not None and str(sender) == str(my_id):
            who = "me"
        msg: dict[str, Any] = {"at": md.get("created_at_ts") or m.get("created_at"), "from": who}
        if etype == "message":
            body = ent.get("body")
            msg.update(kind="message", entity_id=ent.get("id"),
                       text=body if isinstance(body, str) else None)
            if ent.get("photos"):
                msg["photos"] = len(ent["photos"])
        elif etype in ("offer_request_message", "offer_message"):
            price, currency = _money(ent.get("price"))
            msg.update(
                kind="buyer_offer" if etype == "offer_request_message" else "seller_offer",
                price=price, currency=currency or ent.get("currency"),
                original_price=_money(ent.get("original_price"))[0],
                current=ent.get("current"), transaction_id=ent.get("transaction_id"),
            )
            if etype == "offer_request_message":
                msg.update(offer_request_id=ent.get("offer_request_id"),
                           status=OFFER_STATUS.get(ent.get("status"), ent.get("status")))
            else:
                msg["offer_id"] = md.get("id")
        else:
            values = ent.get("interpolation_values")
            title = values.get("title") if isinstance(values, dict) else None
            reason = title.get("reason") if isinstance(title, dict) else None
            msg.update(
                kind="notice", event=md.get("event_group"), event_type=md.get("event_type"),
                title=_plain(ent.get("title")), text=_plain(ent.get("notification") or ent.get("subtitle")),
                reason=reason if isinstance(reason, str) else None,
            )
        for key in ("text", "title", "reason"):
            if msg.get(key) and len(msg[key]) > MESSAGE_TEXT_LIMIT:
                msg[key] = msg[key][:MESSAGE_TEXT_LIMIT]
                msg["truncated"] = True
        messages.append({k: v for k, v in msg.items() if v not in (None, "")})

    items = [
        {k: v for k, v in {"id": i.get("inventory_item_id") or i.get("id"), "title": i.get("title"),
                           "deleted": i.get("is_deleted") or None}.items() if v is not None}
        for i in data.get("items") or []
    ]
    out = {
        "id": conv.get("id"),
        "type": conv.get("conversation_type"),
        "my_side": data.get("current_user_side"),
        "transaction_id": data.get("transaction_id"),
        "order_id": data.get("order_id"),
        "items": items or None,
        "total_price": _money(data.get("total_price"))[0],
        "currency": _money(data.get("total_price"))[1],
        "with": list(others.values()),
        "allow_reply": conv.get("allow_reply"),
        "is_deletable": conv.get("is_deletable"),
        "messages": messages,
        "pagination": conv.get("pagination"),
    }
    return {k: v for k, v in out.items() if v is not None}
def pending_buyer_offer(events: list[dict]) -> Optional[dict]:
    """Only an explicitly current buyer offer can be acted on."""
    return next((e for e in reversed(events)
                 if e["kind"] == "buyer_offer" and e.get("status") == "pending"
                 and e.get("current") is True), None)


def order_events(conversation: dict) -> list[dict]:
    """Minimal legacy order notices in message order; titles remain untrusted text.

    Deliberately exclude subtitles, actions, contact and shipping artifacts.
    Event types are returned verbatim, not interpreted as payment confirmation.
    """
    events: list[dict] = []
    if conversation.get("conversation_type") != "order":
        return events
    entity_types = {"legacy_status": "status_message", "legacy_action": "action_message"}
    for message in conversation.get("messages") or []:
        data = message.get("data") or {}
        expected = entity_types.get(message.get("message_type"))
        if expected is None or data.get("entity_type") != expected:
            continue
        entity = data.get("entity") or {}
        title = entity.get("title")
        event = {
            "message_id": message.get("id"),
            "created_at": data.get("created_at_ts"),
            "event_type": data.get("event_type"),
            "title": re.sub(r"<[^>]*>", "", unescape(title)).strip()
            if isinstance(title, str) else None,
        }
        events.append({key: value for key, value in event.items() if type(value) in (str, int, float)})
    return events
