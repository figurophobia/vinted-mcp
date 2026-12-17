"""photo_urls: URL rules, the pinned HTTPS download and the photo_paths gate."""
from __future__ import annotations

import asyncio
import datetime
import http.server
import os
import socketserver
import ssl
import threading
import time
from collections.abc import Iterator
from typing import ClassVar

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from mcp.server.mcpserver.exceptions import ToolError

from vinted_mcp import mcp_server as m
from vinted_mcp import photo_urls as pu
from vinted_mcp.client import Vinted
from vinted_mcp.http import Response

JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01" + b"\x00" * 200
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 200
HEIC = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00" + b"\x00" * 200


# --- address rules -------------------------------------------------------------------

@pytest.mark.parametrize("addr", [
    "127.0.0.1", "127.8.8.8", "10.1.2.3", "172.17.0.2", "172.31.255.255", "192.168.1.109", "169.254.169.254",
    "100.64.0.1", "100.100.100.100", "0.0.0.0", "224.0.0.1", "239.255.255.250", "240.0.0.1", "255.255.255.255",
    "192.0.2.1", "198.18.0.1", "198.51.100.7", "203.0.113.9", "192.0.0.8",
    "::", "::1", "fc00::1", "fd12:3456::1", "fe80::1", "fe80::1%eth0", "fec0::1", "ff02::1", "2001:db8::1",
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254", "::ffff:192.168.1.1", "::127.0.0.1",
    "64:ff9b::a00:1", "64:ff9b::808:808", "2002:a00:1::1", "2002:808:808::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2",
    "not-an-ip",
])
def test_non_public_addresses_refused(addr: str) -> None:
    assert pu.address_allowed(addr) is False


@pytest.mark.parametrize("addr", ["8.8.8.8", "1.1.1.1", "151.101.1.69", "2606:4700:4700::1111", "::ffff:8.8.8.8"])
def test_public_addresses_allowed(addr: str) -> None:
    assert pu.address_allowed(addr) is True


@pytest.mark.parametrize("url", [
    "http://example.com/a.jpg",
    "ftp://example.com/a.jpg",
    "file:///data/session.json",
    "/data/session.json",
    "data:image/jpeg;base64,/9j/",
    "https://user:pw@example.com/a.jpg",
    "https://user@example.com/a.jpg",
    "https://example.com:8443/a.jpg",
    "https://example.com:80/a.jpg",
    "https://example.com:0/a.jpg",
    "https://localhost/a.jpg",
    "https://vinted-mcp/a.jpg",
    "https://executor:8000/a.jpg",
    "https://nas.local/a.jpg",
    "https://host.docker.internal/a.jpg",
    "https://router.lan/a.jpg",
    "https://1.0.0.127.in-addr.arpa/a.jpg",
    "https://exa mple.com/a.jpg",
    "https://example.com\\@evil.com/a.jpg",
    "https://example.com/a\n.jpg",
    "https://",
    "",
])
def test_bad_urls_refused(url: str) -> None:
    with pytest.raises(pu.PhotoURLError):
        pu.parse_url(url)


def test_good_url_parsed() -> None:
    assert pu.parse_url("https://Photos.Example.com/a/b.jpg?sig=1#frag") == ("photos.example.com", 443, "/a/b.jpg?sig=1")
    assert pu.parse_url("https://example.com:443") == ("example.com", 443, "/")


def test_resolution_refuses_if_any_address_is_private() -> None:
    assert pu.resolve_public("cdn.example.com", resolve=lambda h, p: ["8.8.8.8", "1.1.1.1"]) == ["8.8.8.8", "1.1.1.1"]
    with pytest.raises(pu.PhotoURLError, match="non-public"):
        pu.resolve_public("cdn.example.com", resolve=lambda h, p: ["8.8.8.8", "10.0.0.5"])
    with pytest.raises(pu.PhotoURLError, match="non-public"):
        pu.resolve_public("cdn.example.com", resolve=lambda h, p: ["::ffff:127.0.0.1"])
    with pytest.raises(pu.PhotoURLError, match="cannot resolve"):
        pu.resolve_public("cdn.example.com", resolve=lambda h, p: [])

    def boom(h: str, p: int) -> list[str]:
        raise OSError("nxdomain")

    with pytest.raises(pu.PhotoURLError, match="cannot resolve"):
        pu.resolve_public("cdn.example.com", resolve=boom)


def test_ip_literals_checked_without_dns() -> None:
    def never(h: str, p: int) -> list[str]:
        raise AssertionError("no lookup for an IP literal")

    for host in ("127.0.0.1", "169.254.169.254", "::1", "10.0.0.1"):
        with pytest.raises(pu.PhotoURLError, match="non-public"):
            pu.resolve_public(host, resolve=never)
    for url in ("https://127.0.0.1/a.jpg", "https://[::1]/a.jpg", "https://169.254.169.254/latest/meta-data/",
                "https://[::ffff:7f00:1]/a.jpg", "https://0x7f.1/a.jpg", "https://2130706433/a.jpg"):
        with pytest.raises(pu.PhotoURLError):
            pu.download_image(url, resolve=lambda h, p: ["127.0.0.1"])


@pytest.mark.parametrize(("data", "ext"), [(JPEG, ".jpg"), (PNG, ".png"), (WEBP, ".webp"), (HEIC, ".heic"),
                                           (b"<html>hello</html>" + b" " * 40, None), (b"GIF89a" + b"\x00" * 40, None),
                                           (b"%PDF-1.7" + b"\x00" * 40, None), (b"", None)])
def test_sniff_image(data: bytes, ext) -> None:
    assert pu.sniff_image(data[:32]) == ext


# --- a local HTTPS server ----------------------------------------------------------------

def _make_certs(tmp: str) -> tuple[str, str, str]:
    """A CA and a leaf for photos.test / redirect.test (not other.test). Returns ca, cert, key paths."""
    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test CA")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
          .not_valid_after(now + datetime.timedelta(days=2))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                       data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                       crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "photos.test")]))
            .issuer_name(ca_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("photos.test"), x509.DNSName("redirect.test")]),
                           critical=False)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    paths = [os.path.join(tmp, n) for n in ("ca.pem", "cert.pem", "key.pem")]
    with open(paths[0], "wb") as f:
        f.write(ca.public_bytes(serialization.Encoding.PEM))
    with open(paths[1], "wb") as f:
        f.write(leaf.public_bytes(serialization.Encoding.PEM))
    with open(paths[2], "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    return paths[0], paths[1], paths[2]


class _Handler(http.server.BaseHTTPRequestHandler):
    seen: ClassVar[list[tuple[str, str]]] = []

    def log_message(self, *a) -> None:
        pass

    def _send(self, status: int, body: bytes = b"", headers: dict | None = None, length: bool = True) -> None:
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        if length:
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        port = self.server.server_address[1]
        type(self).seen.append((self.headers.get("Host"), self.path))
        p = self.path
        if p == "/ok.jpg":
            self._send(200, JPEG, {"Content-Type": "image/jpeg"})
        elif p == "/ok.png":
            self._send(200, PNG, {"Content-Type": "text/plain"})  # the type header is ignored, bytes decide
        elif p == "/page.html":
            self._send(200, b"<!doctype html><html><body>not an image</body></html>", {"Content-Type": "image/jpeg"})
        elif p == "/partial":
            self._send(200, JPEG, {"Content-Length": str(len(JPEG) + 10)}, length=False)
        elif p == "/big-declared":
            self._send(200, JPEG, {"Content-Length": str(pu.MAX_BYTES + 1)}, length=False)
        elif p == "/big-stream":  # no Content-Length: read until close, cut off at the cap
            self._send(200, JPEG + b"\x00" * (pu.MAX_BYTES + 10), length=False)
        elif p == "/gzip":
            self._send(200, JPEG, {"Content-Encoding": "gzip"})
        elif p == "/slow":
            self.send_response(200)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(JPEG[:40])
            self.wfile.flush()
            for _ in range(40):
                time.sleep(0.1)
                try:
                    self.wfile.write(b"\x00")
                    self.wfile.flush()
                except OSError:
                    return
        elif p == "/missing":
            self._send(404, b"nope")
        elif p == "/to-ok":
            self._send(302, headers={"Location": "/ok.jpg"})
        elif p == "/to-other-host":
            self._send(301, headers={"Location": "https://redirect.test/ok.jpg"})
        elif p == "/to-port":
            self._send(301, headers={"Location": f"https://redirect.test:{port}/ok.jpg"})
        elif p == "/to-private":
            self._send(302, headers={"Location": "https://internal.example.com/ok.jpg"})
        elif p == "/to-metadata":
            self._send(307, headers={"Location": "https://169.254.169.254/latest/meta-data/"})
        elif p == "/to-http":
            self._send(302, headers={"Location": "http://photos.test/ok.jpg"})
        elif p == "/to-file":
            self._send(302, headers={"Location": "file:///data/session.json"})
        elif p.startswith("/hop/"):
            n = int(p.rsplit("/", 1)[1])
            self._send(302, headers={"Location": f"/hop/{n + 1}" if n < 10 else "/ok.jpg"})
        elif p == "/no-location":
            self._send(302)
        else:
            self._send(404)


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


@pytest.fixture(scope="module")
def https_server(tmp_path_factory) -> Iterator[dict]:
    tmp = str(tmp_path_factory.mktemp("tls"))
    ca, cert, key = _make_certs(tmp)
    srv = _Server(("127.0.0.1", 0), _Handler)
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(cert, key)
    srv.socket = sctx.wrap_socket(srv.socket, server_side=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    cctx = ssl.create_default_context(cafile=ca)
    yield {"port": srv.server_address[1], "ctx": cctx}
    srv.shutdown()


@pytest.fixture
def local(https_server, monkeypatch) -> dict:
    """Route *.test (and internal.example.com) to the local server, allowing loopback only for this test."""
    port = https_server["port"]
    lookups: list[str] = []

    def resolve(host: str, p: int) -> list[str]:
        lookups.append(host)
        if host in ("photos.test", "redirect.test", "other.test"):
            return ["127.0.0.1"]
        if host == "internal.example.com":
            return ["10.0.0.7"]
        raise OSError("unknown host")

    real = pu.address_allowed
    monkeypatch.setattr(pu, "address_allowed", lambda a: str(a) == "127.0.0.1" or real(a))
    # The server listens on a random port; the client always uses 443, so pin connections to the test port.
    orig_init = pu._PinnedHTTPSConnection.__init__

    def init(self, host, ip, *, context, connect_timeout, port=443):
        orig_init(self, host, ip, context=context, connect_timeout=connect_timeout, port=https_server["port"])

    monkeypatch.setattr(pu._PinnedHTTPSConnection, "__init__", init)
    monkeypatch.setattr(pu, "_default_resolve", resolve)
    monkeypatch.setattr(pu, "_ssl_context", lambda: https_server["ctx"])
    _Handler.seen.clear()
    return {"port": port, "lookups": lookups, "ctx": https_server["ctx"]}


def _get(path: str, host: str = "photos.test") -> tuple[bytes, str]:
    return pu.download_image(f"https://{host}{path}")


def test_download_jpeg_and_png(local) -> None:
    assert _get("/ok.jpg") == (JPEG, ".jpg")
    assert _get("/ok.png") == (PNG, ".png")
    # Host header carries the name (SNI too: the certificate only covers the names), never the IP.
    assert all(h.startswith("photos.test") for h, _ in _Handler.seen)


def test_certificate_is_verified_for_the_hostname(local) -> None:
    with pytest.raises(pu.PhotoURLError, match="TLS"):
        _get("/ok.jpg", host="other.test")  # same IP, certificate is not for this name


def test_untrusted_certificate_refused(local, monkeypatch) -> None:
    monkeypatch.setattr(pu, "_ssl_context", lambda: ssl.create_default_context())  # system CAs: test CA unknown
    with pytest.raises(pu.PhotoURLError, match="TLS"):
        _get("/ok.jpg")


def test_dns_is_resolved_once_per_hop(local, monkeypatch) -> None:
    # A rebinding resolver: public-looking first, private afterwards. Only the first answer is ever used.
    answers = iter([["127.0.0.1"], ["10.0.0.1"], ["10.0.0.1"]])
    calls: list[str] = []

    def rebinding(host: str, p: int) -> list[str]:
        calls.append(host)
        return next(answers)

    monkeypatch.setattr(pu, "_default_resolve", rebinding)
    assert _get("/ok.jpg") == (JPEG, ".jpg")
    assert calls == ["photos.test"]


def test_non_image_refused(local) -> None:
    with pytest.raises(pu.PhotoURLError, match="not a JPEG"):
        _get("/page.html")


def test_oversize_refused(local, monkeypatch) -> None:
    monkeypatch.setattr(pu, "MAX_BYTES", 1000)
    with pytest.raises(pu.PhotoURLError, match="larger than"):
        _get("/big-declared")
    with pytest.raises(pu.PhotoURLError, match="larger than"):
        _get("/big-stream")


def test_compressed_body_refused(local) -> None:
    with pytest.raises(pu.PhotoURLError, match="encoded"):
        _get("/gzip")


def test_total_timeout(local, monkeypatch) -> None:
    monkeypatch.setattr(pu, "TOTAL_TIMEOUT", 1.0)
    t0 = time.monotonic()
    with pytest.raises(pu.PhotoURLError, match="longer than"):
        _get("/slow")
    assert time.monotonic() - t0 < 3


def test_http_error_status(local) -> None:
    with pytest.raises(pu.PhotoURLError, match="HTTP 404"):
        _get("/missing")


def test_redirects_followed_and_rechecked(local) -> None:
    assert _get("/to-ok") == (JPEG, ".jpg")
    assert _get("/to-other-host") == (JPEG, ".jpg")
    assert "redirect.test" in local["lookups"]
    with pytest.raises(pu.PhotoURLError, match="non-public"):
        _get("/to-private")  # internal.example.com -> 10.0.0.7
    with pytest.raises(pu.PhotoURLError, match="non-public"):
        _get("/to-metadata")
    with pytest.raises(pu.PhotoURLError, match="only https"):
        _get("/to-http")
    with pytest.raises(pu.PhotoURLError, match="only https"):
        _get("/to-file")
    with pytest.raises(pu.PhotoURLError, match="port"):
        _get("/to-port")
    with pytest.raises(pu.PhotoURLError, match="without a Location"):
        _get("/no-location")


def test_redirect_limit(local) -> None:
    assert _get("/hop/8") == (JPEG, ".jpg")  # 3 redirects: 8 -> 9 -> 10 -> ok.jpg
    with pytest.raises(pu.PhotoURLError, match="more than 3 redirects"):
        _get("/hop/7")


def test_fetch_photos_all_or_nothing(local, tmp_path) -> None:
    paths = pu.fetch_photos(["https://photos.test/ok.jpg", "https://photos.test/ok.png"], str(tmp_path))
    assert [os.path.basename(p) for p in paths] == ["photo-01.jpg", "photo-02.png"]
    with open(paths[0], "rb") as f:
        assert f.read() == JPEG
    if os.name == "posix":
        assert oct(os.stat(paths[0]).st_mode & 0o777) == "0o600"
    (tmp_path / "x").mkdir()
    with pytest.raises(pu.PhotoURLError, match=r"photo_urls\[1\]"):
        pu.fetch_photos(["https://photos.test/ok.jpg", "https://internal.example.com/x.jpg"], str(tmp_path / "x"))
    with pytest.raises(pu.PhotoURLError, match="at most 20"):
        pu.fetch_photos(["https://photos.test/ok.jpg"] * 21, str(tmp_path))
    with pytest.raises(pu.PhotoURLError):
        pu.fetch_photos([], str(tmp_path))


def test_tempdir_is_private_and_removed() -> None:
    with pu.photo_tempdir() as d:
        if os.name == "posix":
            assert oct(os.stat(d).st_mode & 0o777) == "0o700"
    assert not os.path.exists(d)


# --- MCP tools -------------------------------------------------------------------------

PHOTO_TOOLS = ["send_message", "publish_item", "edit_item", "update_draft", "listing_from_photos"]


def test_tools_list_shows_photo_urls() -> None:
    tools = {t.name: t for t in asyncio.run(m.build_server(True).list_tools())}
    for name in PHOTO_TOOLS:
        props = tools[name].input_schema["properties"]
        assert "photo_urls" in props, name
        assert "photo_urls" in tools[name].description and "VINTED_ALLOW_PHOTO_PATHS" in tools[name].description
    assert "photo_url" in tools["update_profile"].input_schema["properties"]
    assert "listing_from_photos" in tools and "photo_paths" not in tools["listing_from_photos"].input_schema.get(
        "required", [])


@pytest.fixture
def mcp_client(client, fake, monkeypatch) -> Vinted:
    monkeypatch.setattr(m, "_client", client)
    monkeypatch.delenv("VINTED_ALLOW_PHOTO_PATHS", raising=False)
    return client


_SECRET = "/data/session.json"
_PATH_CALLS = [
    ("send_message", {"conversation_id": "c1", "text": "hi", "photo_paths": [_SECRET]}),
    ("send_message", {"item": "123", "text": "hi", "photo_paths": [_SECRET]}),
    ("publish_item", {"title": "t", "description": "d", "price": 5, "catalog_id": 1, "condition": "good",
                      "photo_paths": [_SECRET]}),
    ("edit_item", {"item": "123", "photo_paths": [_SECRET]}),
    ("update_draft", {"draft_id": 5, "photo_paths": [_SECRET]}),
    ("listing_from_photos", {"photo_paths": [_SECRET]}),
    ("relist_item", {"item": "123", "photo_paths": [_SECRET], "dry_run": False}),
    ("relist_item", {"item": "123", "photo_paths": [_SECRET]}),
    ("update_profile", {"photo_path": _SECRET}),
]


@pytest.mark.parametrize(("tool", "args"), _PATH_CALLS)
def test_photo_paths_refused_when_disabled(mcp_client, fake, tool, args, monkeypatch) -> None:
    monkeypatch.setenv("VINTED_ALLOW_PHOTO_PATHS", "0")
    with pytest.raises(ToolError, match="disabled on this server"):
        asyncio.run(m.build_server(True).call_tool(tool, args))
    assert fake.calls == []  # nothing reached Vinted


@pytest.mark.parametrize("value", ["0", "", "false", "no"])
def test_photo_paths_switch_off_values(mcp_client, fake, monkeypatch, value) -> None:
    monkeypatch.setenv("VINTED_ALLOW_PHOTO_PATHS", value)
    with pytest.raises(ToolError, match="disabled on this server"):
        m.send_message(conversation_id="c1", text="hi", photo_paths=[_SECRET])


def test_photo_paths_allowed_by_default(mcp_client, fake, monkeypatch, tmp_path) -> None:
    f = tmp_path / "a.jpg"
    f.write_bytes(JPEG)
    uploaded: list[str] = []
    monkeypatch.setattr(Vinted, "_upload_photo_of_type",
                        lambda self, path, t: uploaded.append(path) or Response(200, {"temp_uuid": "u1"}))
    fake.routes[("POST", "/messaging/main/conversations/c1/replies")] = Response(200, {"code": 0})
    assert m.send_message(conversation_id="c1", text="hi", photo_paths=[str(f)])["ok"]
    assert uploaded == [str(f)]


@pytest.mark.parametrize("url", ["https://127.0.0.1/a.jpg", "https://localhost/a.jpg", "http://example.com/a.jpg",
                                 "https://169.254.169.254/latest/meta-data/", "https://vinted-mcp/x.jpg",
                                 "file:///data/session.json"])
def test_private_urls_refused_by_tools(mcp_client, fake, url) -> None:
    with pytest.raises(ToolError, match="photo_urls refused, nothing was uploaded"):
        asyncio.run(m.build_server(True).call_tool("send_message", {"conversation_id": "c1", "text": "hi",
                                                                    "photo_urls": [url]}))
    with pytest.raises(ToolError, match="photo_url refused"):
        m.update_profile(photo_url=url)
    assert fake.calls == []


def test_publish_with_photo_urls_end_to_end(mcp_client, fake, local, monkeypatch) -> None:
    seen: list[tuple[str, bytes]] = []

    def upload(self, path: str, temp_uuid: str) -> Response:
        with open(path, "rb") as f:
            seen.append((path, f.read()))
        return Response(200, {"id": 100 + len(seen)})

    monkeypatch.setattr(Vinted, "upload_photo", upload)
    fake.routes[("POST", "/api/v2/item_upload/items")] = Response(200, {"code": 0, "item": {"id": 9}})
    out = m.publish_item(title="t", description="d", price=5, catalog_id=1, condition="good",
                         photo_urls=["https://photos.test/ok.png", "https://photos.test/to-ok"])
    assert out["ok"]
    assert [b for _, b in seen] == [PNG, JPEG]  # order kept
    assert [os.path.splitext(p)[1] for p, _ in seen] == [".png", ".jpg"]
    assert all(not os.path.exists(p) for p, _ in seen)  # temp files deleted after the call
    assert not os.path.exists(os.path.dirname(seen[0][0]))
    item = fake.calls[-1]["json"]["item"]
    assert [p["id"] for p in item["assigned_photos"]] == [101, 102]


def test_send_message_with_photo_urls(mcp_client, fake, local, monkeypatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(Vinted, "_upload_photo_of_type",
                        lambda self, path, t: seen.append(t) or Response(200, {"temp_uuid": f"u{len(seen)}"}))
    fake.routes[("POST", "/messaging/main/conversations/c1/replies")] = Response(200, {"code": 0})
    assert m.send_message(conversation_id="c1", text="", photo_urls=["https://photos.test/ok.jpg"])["ok"]
    assert seen == ["user_msg"]
    assert fake.calls[-1]["json"]["photo_temp_uuids"] == ["u1"]


def test_publish_refuses_photo_ids_with_urls(mcp_client, fake) -> None:
    with pytest.raises(ToolError, match="not both"):
        m.publish_item(title="t", description="d", price=5, catalog_id=1, condition="good", photo_ids=[1],
                       upload_session_id="s", photo_urls=["https://photos.test/ok.jpg"])
    assert fake.calls == []


def test_listing_from_photos_needs_photos(mcp_client, fake) -> None:
    with pytest.raises(ToolError, match="photo_urls"):
        m.listing_from_photos()


def test_incomplete_image_stops_batch_before_upload(mcp_client, fake, local):
    with pytest.raises(ToolError, match="incomplete image"):
        m.send_message(conversation_id="c1", text="Hello",
                       photo_urls=["https://photos.test/ok.jpg", "https://photos.test/partial"])
    assert fake.calls == []


def test_photo_sources_are_exclusive(mcp_client, fake):
    with pytest.raises(ToolError, match="not both"):
        m.edit_item("123", photo_paths=["one.jpg"], photo_urls=["https://photos.test/ok.png"])
    assert fake.calls == []


def test_url_preserves_encoded_query_and_quotes_unicode():
    assert pu.parse_url("https://photos.test/mañana.jpg?v=1%2F2&size=2")[2] == "/ma%C3%B1ana.jpg?v=1%2F2&size=2"


@pytest.mark.parametrize("method,tool,ref", [
    ("edit_item", m.edit_item, "123"),
    ("update_draft", m.update_draft, 123),
])
def test_url_replaces_photos_and_cleans_up_after_error(mcp_client, monkeypatch, local, method, tool, ref):
    seen = []

    def upload(self, item, **fields):
        path, = fields["photo_paths"]
        assert os.path.isfile(path)
        seen.append(path)
        return Response(422, {"message": "invalid"})

    monkeypatch.setattr(Vinted, method, upload)
    assert not tool(ref, photo_urls=["https://photos.test/ok.jpg"])["ok"]
    assert seen and not os.path.exists(seen[0])
