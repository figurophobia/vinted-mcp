"""Photos given as public HTTPS URLs, downloaded safely for upload to Vinted.

The MCP
server's ``photo_urls`` arguments end up here: each URL is fetched into a private
temporary folder, checked for an image signature, handed to the existing upload code
as a local path, and deleted when the tool call ends.

The server often runs next to other services on a private network, so a URL
must never reach anything but the public internet (SSRF):

* ``https`` only, no user name or password in the URL, port 443 only;
* host names without a dot and internal suffixes (``.local``, ``.internal``...)
  are refused before any lookup;
* the host is resolved once and refused if ANY address is not a public unicast
  address (private, loopback, link-local incl. 169.254.169.254, CGNAT,
  unique-local, multicast, reserved, documentation, IPv4-mapped/6to4/Teredo/
  NAT64 forms...);
* the connection goes to the vetted address itself (no second lookup, so DNS
  rebinding cannot swap it), with SNI and Host set to the host name and normal
  certificate verification;
* at most 3 redirects, each hop checked with the same rules;
* 10 s to connect, 30 s in total per URL, at most 20 MB per image and 20 URLs
  per call; the body is streamed with a hard cap;
* only JPEG, PNG, WebP and HEIC/HEIF files are accepted, by their magic bytes.

Only the standard library is used (plus certifi's CA bundle, which curl_cffi
already depends on): the Vinted HTTP session and its cookies are never used for
these downloads.
"""
from __future__ import annotations

import contextlib
import http.client
import ipaddress
import mimetypes
import os
import shutil
import socket
import ssl
import tempfile
import time
from collections.abc import Callable, Iterator
from urllib.parse import quote, urljoin, urlsplit

MAX_URLS = 20
MAX_BYTES = 20 * 1024 * 1024
MAX_REDIRECTS = 3
CONNECT_TIMEOUT = 10.0
TOTAL_TIMEOUT = 30.0
_CHUNK = 64 * 1024
_REDIRECTS = (301, 302, 303, 307, 308)

# The upload code picks the multipart content type from the file extension;
# make sure the extensions used here are known on every Python/OS.
for _ctype, _ext in (("image/webp", ".webp"), ("image/heic", ".heic"), ("image/heif", ".heif")):
    mimetypes.add_type(_ctype, _ext)


class PhotoURLError(ValueError):
    """A photo URL was refused or could not be downloaded. The message is safe to show to the agent."""


# --- address rules ---------------------------------------------------------------

_BLOCKED_V4 = [ipaddress.IPv4Network(n) for n in (
    "0.0.0.0/8",  # "this network"
    "10.0.0.0/8",  # RFC 1918
    "100.64.0.0/10",  # CGNAT (RFC 6598), also Tailscale
    "127.0.0.0/8",  # loopback
    "169.254.0.0/16",  # link-local, incl. cloud metadata 169.254.169.254
    "172.16.0.0/12",  # RFC 1918 (Docker's default bridge networks)
    "192.0.0.0/24",  # IETF protocol assignments
    "192.0.2.0/24",  # TEST-NET-1
    "192.88.99.0/24",  # 6to4 relay anycast
    "192.168.0.0/16",  # RFC 1918
    "198.18.0.0/15",  # benchmarking
    "198.51.100.0/24",  # TEST-NET-2
    "203.0.113.0/24",  # TEST-NET-3
    "224.0.0.0/4",  # multicast
    "240.0.0.0/4",  # reserved, incl. broadcast
)]
_BLOCKED_V6 = [ipaddress.IPv6Network(n) for n in (
    "::/8",  # unspecified, loopback, IPv4-compatible and other reserved
    "64:ff9b::/96",  # NAT64
    "64:ff9b:1::/48",  # local-use NAT64
    "100::/64",  # discard-only
    "2001::/23",  # IETF protocol assignments, incl. Teredo 2001::/32
    "2001:db8::/32",  # documentation
    "2002::/16",  # 6to4
    "3fff::/20",  # documentation
    "5f00::/16",  # SRv6 SIDs
    "fc00::/7",  # unique local
    "fe80::/10",  # link-local
    "fec0::/10",  # site-local (deprecated)
    "ff00::/8",  # multicast
)]

#: Names that only exist on private networks (Docker's embedded DNS, mDNS, home routers).
_BLOCKED_SUFFIXES = (
    ".local", ".localhost", ".internal", ".intranet", ".lan", ".home", ".home.arpa", ".corp", ".private",
    ".localdomain", ".arpa",
)


def address_allowed(addr: str | ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True only for a globally routable unicast address."""
    try:
        ip = ipaddress.ip_address(addr) if isinstance(addr, str) else addr
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.scope_id:
            return False
        if ip.ipv4_mapped is not None:  # ::ffff:a.b.c.d is that IPv4 address
            return address_allowed(ip.ipv4_mapped)
        if any(ip in n for n in _BLOCKED_V6):
            return False
    elif any(ip in n for n in _BLOCKED_V4):
        return False
    return bool(ip.is_global and not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                                      or ip.is_reserved or ip.is_unspecified))


def _check_hostname(host: str) -> str:
    """Lower-cased ASCII host name, or PhotoURLError for names that can only be internal."""
    host = host.strip().rstrip(".").lower()
    if not host:
        raise PhotoURLError("the URL has no host")
    try:
        ipaddress.ip_address(host)
        return host  # an IP literal; checked like a resolved address
    except ValueError:
        pass
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        raise PhotoURLError("the host name is not valid") from None
    if "." not in host or host == "localhost" or host.endswith(_BLOCKED_SUFFIXES):
        raise PhotoURLError(f"host {host!r} is not a public internet host name")
    return host


def _default_resolve(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    out: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        ip = sockaddr[0]
        if len(sockaddr) >= 4 and sockaddr[3]:  # IPv6 scope id
            ip = f"{ip}%{sockaddr[3]}"
        if ip not in out:
            out.append(ip)
    return out


Resolver = Callable[[str, int], list[str]]


def resolve_public(host: str, port: int = 443, resolve: Resolver | None = None) -> list[str]:
    """Every address of ``host``; PhotoURLError if there is none or ANY is not public."""
    try:
        ipaddress.ip_address(host)
        addrs = [host]
    except ValueError:
        try:
            addrs = (resolve or _default_resolve)(host, port)
        except (OSError, UnicodeError):
            raise PhotoURLError(f"cannot resolve host {host!r}") from None
    if not addrs:
        raise PhotoURLError(f"cannot resolve host {host!r}")
    if not all(address_allowed(a) for a in addrs):
        raise PhotoURLError(f"host {host!r} resolves to a non-public address")
    return addrs


def parse_url(url: str) -> tuple[str, int, str]:
    """``(host, port, path_and_query)`` of an allowed photo URL, or PhotoURLError."""
    if not isinstance(url, str) or not url.strip():
        raise PhotoURLError("empty URL")
    url = url.strip()
    if len(url) > 4096:
        raise PhotoURLError("URL too long")
    if any(ord(c) < 0x21 or c == "\x7f" or c == "\\" for c in url):
        raise PhotoURLError("URL contains spaces, control characters or backslashes")
    try:
        p = urlsplit(url)
        port = p.port
    except ValueError:
        raise PhotoURLError("URL is not valid") from None
    if p.scheme.lower() != "https":
        raise PhotoURLError("only https:// URLs are accepted")
    if p.username is not None or p.password is not None or "@" in p.netloc:
        raise PhotoURLError("URLs with a user name or password are not accepted")
    if port not in (None, 443):
        raise PhotoURLError("only the default HTTPS port (443) is accepted")
    if not p.hostname:
        raise PhotoURLError("the URL has no host")
    host = _check_hostname(p.hostname)
    path = p.path or "/"
    if p.query:
        path += "?" + p.query
    return host, 443, quote(path, safe="/%?&=;+,:@!$()*'~-._")


# --- image types -------------------------------------------------------------------

_HEIF_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1", b"heif"}


def sniff_image(head: bytes) -> str | None:
    """File extension for JPEG, PNG, WebP or HEIC/HEIF bytes, else None."""
    if head[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[4:8] == b"ftyp" and head[8:12] in _HEIF_BRANDS:
        return ".heic"
    return None


# --- download ------------------------------------------------------------------------

def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi

        ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:  # pragma: no cover - certifi comes with curl_cffi
        ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to an already vetted IP address, with SNI, Host and certificate checks for ``host``."""

    def __init__(self, host: str, ip: str, *, context: ssl.SSLContext, connect_timeout: float, port: int = 443):
        super().__init__(host, port, timeout=connect_timeout, context=context)
        self._pinned_ip = ip

    def connect(self) -> None:
        sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise PhotoURLError(f"download took longer than {TOTAL_TIMEOUT:.0f} s")
    return left


def _fetch_once(host: str, port: int, path: str, deadline: float, *, resolve: Resolver | None,
                context: ssl.SSLContext) -> tuple[int, str | None, bytes]:
    """One GET to a vetted address. Returns (status, location, body); the body only for 200."""
    addrs = resolve_public(host, port, resolve)
    last_err: Exception | None = None
    for ip in addrs:
        conn = _PinnedHTTPSConnection(host, ip, context=context, port=port,
                                      connect_timeout=min(CONNECT_TIMEOUT, _remaining(deadline)))
        try:
            try:
                conn.connect()
            except (OSError, ssl.SSLError) as e:
                last_err = e
                conn.close()
                continue
            sock = conn.sock  # http.client drops conn.sock once the response owns it ("Connection: close")
            sock.settimeout(_remaining(deadline))
            conn.putrequest("GET", path, skip_accept_encoding=True)
            conn.putheader("User-Agent", "vinted-mcp-photo-fetch/1")
            conn.putheader("Accept", "image/jpeg, image/png, image/webp, image/heic, image/heif;q=0.9, */*;q=0.1")
            conn.putheader("Accept-Encoding", "identity")
            conn.putheader("Connection", "close")
            conn.endheaders()
            resp = conn.getresponse()
            if resp.status in _REDIRECTS:
                return resp.status, resp.getheader("Location"), b""
            if resp.status != 200:
                return resp.status, None, b""
            clen = resp.getheader("Content-Length")
            if clen and clen.strip().isdigit() and int(clen) > MAX_BYTES:
                raise PhotoURLError(f"image is larger than {MAX_BYTES // (1024 * 1024)} MB")
            enc = (resp.getheader("Content-Encoding") or "identity").strip().lower()
            if enc not in ("", "identity"):
                raise PhotoURLError(f"the server sent a {enc}-encoded body; only plain images are accepted")
            buf = bytearray()
            sniffed = False
            while not resp.isclosed():  # http.client closes the socket itself once the body is complete
                sock.settimeout(_remaining(deadline))
                chunk = resp.read1(_CHUNK)  # at most one socket read, so a trickling server hits the deadline
                if not chunk:
                    break
                buf += chunk
                if not sniffed and len(buf) >= 32:  # stop early on anything that is not an image
                    if sniff_image(bytes(buf[:32])) is None:
                        raise PhotoURLError("not a JPEG, PNG, WebP or HEIC image")
                    sniffed = True
                if len(buf) > MAX_BYTES:
                    raise PhotoURLError(f"image is larger than {MAX_BYTES // (1024 * 1024)} MB")
            if clen and clen.isascii() and clen.isdigit() and len(buf) != int(clen):
                raise PhotoURLError("incomplete image download")
            return 200, None, bytes(buf)
        except PhotoURLError:
            raise
        except (OSError, ssl.SSLError, http.client.HTTPException) as e:
            if time.monotonic() >= deadline or isinstance(e, socket.timeout):
                raise PhotoURLError(f"download took longer than {TOTAL_TIMEOUT:.0f} s") from None
            raise PhotoURLError(f"download failed ({type(e).__name__})") from None
        finally:
            conn.close()
    if isinstance(last_err, ssl.SSLError):
        raise PhotoURLError(f"TLS connection to {host!r} failed (certificate or handshake: {last_err.reason})")
    if isinstance(last_err, (socket.timeout, TimeoutError)):
        raise PhotoURLError(f"could not connect to {host!r} within {CONNECT_TIMEOUT:.0f} s")
    raise PhotoURLError(f"could not connect to {host!r}")


def download_image(url: str, *, resolve: Resolver | None = None,
                   context: ssl.SSLContext | None = None) -> tuple[bytes, str]:
    """Download one photo URL under every rule above. Returns ``(bytes, extension)``."""
    ctx = context or _ssl_context()
    deadline = time.monotonic() + TOTAL_TIMEOUT
    current = url
    for _hop in range(MAX_REDIRECTS + 1):
        host, port, path = parse_url(current)
        status, location, body = _fetch_once(host, port, path, deadline, resolve=resolve, context=ctx)
        if status in _REDIRECTS:
            if not location:
                raise PhotoURLError(f"redirect ({status}) without a Location header")
            base_host = f"[{host}]" if ":" in host else host
            current = urljoin(f"https://{base_host}{path}", location.strip())
            continue
        if status != 200:
            raise PhotoURLError(f"the server answered HTTP {status}")
        ext = sniff_image(body[:32])
        if ext is None:
            raise PhotoURLError("not a JPEG, PNG, WebP or HEIC image")
        return body, ext
    raise PhotoURLError(f"more than {MAX_REDIRECTS} redirects")


def fetch_photos(urls: list[str], dest_dir: str, *, resolve: Resolver | None = None,
                 context: ssl.SSLContext | None = None) -> list[str]:
    """Download every URL (in order) into ``dest_dir``; all or nothing. Returns the file paths."""
    if not isinstance(urls, list) or not urls:
        raise PhotoURLError("photo_urls must be a non-empty list of URLs")
    if len(urls) > MAX_URLS:
        raise PhotoURLError(f"at most {MAX_URLS} photo URLs per call")
    ctx = context or _ssl_context()
    paths: list[str] = []
    for n, url in enumerate(urls, 1):
        try:
            body, ext = download_image(url, resolve=resolve, context=ctx)
        except PhotoURLError as e:
            raise PhotoURLError(f"photo_urls[{n - 1}]: {e}") from None
        path = os.path.join(dest_dir, f"photo-{n:02d}{ext}")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(body)
        paths.append(path)
    return paths


@contextlib.contextmanager
def photo_tempdir() -> Iterator[str]:
    """A private (0700) temporary folder, removed with its files on exit."""
    d = tempfile.mkdtemp(prefix="vinted-photo-urls-")
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)
