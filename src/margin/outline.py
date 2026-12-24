"""A small client for Outline's RPC-style API (POST /api/<method>, JSON in and out).

Only what margin needs: collections, documents, comments and webhook subscriptions. Standard library
only. Errors raise OutlineError with the HTTP status and Outline's own error code, so a caller can
tell "the text to patch was not found" (404) from "not allowed" (403) from "the server is down".
"""
from __future__ import annotations

import http.client
import io
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


class OutlineError(Exception):
    def __init__(self, method: str, status: int, code: str, message: str):
        super().__init__(f"{method}: {status} {code} {message}")
        self.method, self.status, self.code, self.message = method, status, code, message


class NoAnswer(Exception):
    """A request was sent and no answer came back, so whether Outline carried it out is not known. It is a class
    of its own because an OSError is also what a file that cannot be read raises."""

    def __init__(self, cause: BaseException):
        super().__init__(str(cause) or type(cause).__name__)


#: what a call raises when Outline could not be reached. Every other fault of a request is an OutlineError, which
#: Outline itself answered
UNREACHABLE = (urllib.error.URLError, NoAnswer)


def unreachable(e: BaseException) -> str:
    """One clause on such a failure, with what is known of the last request."""
    if isinstance(e, NoAnswer):
        return f"Outline did not answer ({e}), so whether it carried out the last request is not known"
    return f"Outline could not be reached ({getattr(e, 'reason', e)}), so the last request was not sent"


def pin_host(host: str, ip: str) -> None:
    """Resolve `host` to `ip` for this process. TLS still checks the certificate against `host`.

    Needed on a machine that serves Outline over Tailscale but cannot resolve its own MagicDNS name.
    """
    real = socket.getaddrinfo

    def gai(h, *a, **k):
        return real(ip if h == host else h, *a, **k)

    socket.getaddrinfo = gai


#: what a proxy answers while Outline itself is down or restarting: worth waiting for, not a fault
GATEWAY = (502, 503, 504)
#: how the methods end that only read, so sending one twice changes nothing
READS = (".info", ".list")


class Outline:
    #: a kept connection is used again only this soon after its last answer. A server closes an idle
    #: connection after a few seconds of its own choosing, so one that sat longer is opened afresh rather
    #: than found closed in the middle of a request.
    REUSE_SECONDS = 2.0

    def __init__(self, url: str, api_key: str, timeout: float = 30.0, public_url: str | None = None):
        self.url = url.rstrip("/")
        #: the address Outline calls itself by, when the calls go to it by another one (api_url)
        self.public_url = (public_url or url).rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self._me: dict | None = None
        self._local = threading.local()     # one kept connection for each thread that calls
        self.requests = 0                   # how many requests were sent, and on how many
        self.connections = 0                # connections, so a pass can say what it cost

    # ---- the connection: kept open across the calls of a pass, so each call does not pay for a new
    # TLS handshake (a tenth of a busy serve loop's time went to handshakes before this)
    def _connection(self, u) -> tuple[http.client.HTTPConnection, bool]:
        conn = getattr(self._local, "conn", None)
        if conn is not None and time.monotonic() - getattr(self._local, "last", 0.0) <= self.REUSE_SECONDS:
            return conn, True
        self._drop()
        cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        conn = cls(u.hostname, u.port, timeout=self.timeout)
        self._local.conn = conn
        self.connections += 1
        return conn, False

    def _drop(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
        self._local.conn = None

    def _open(self, req: urllib.request.Request):
        """Send `req` on this thread's kept connection, and answer as urlopen does: a readable answer, an
        HTTPError for a status of 400 or more, a URLError when the request could not be sent, a NoAnswer
        when it was sent and nothing came back. A kept
        connection the server had already closed is retried once on a new one. Nothing else is retried
        here, so a request the server may have acted on is never sent twice by this layer."""
        u = urllib.parse.urlsplit(req.full_url)
        path = u.path + (f"?{u.query}" if u.query else "")
        headers = dict(req.header_items())
        for attempt in (0, 1):
            conn, reused = self._connection(u)
            try:
                conn.request(req.get_method(), path, req.data, headers)
            except (http.client.HTTPException, OSError) as e:
                self._drop()
                if reused and attempt == 0:
                    continue
                raise urllib.error.URLError(e) from e
            try:
                r = conn.getresponse()
                body = r.read()
            except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError) as e:
                self._drop()
                if reused and attempt == 0:
                    continue        # closed by the server while it sat idle: the request was not read
                raise NoAnswer(e) from e
            except (http.client.HTTPException, OSError) as e:      # a read that timed out, mostly
                self._drop()
                raise NoAnswer(e) from e
            except BaseException:
                self._drop()
                raise
            self.requests += 1
            self._local.last = time.monotonic()
            if r.will_close:
                self._drop()
            if r.status >= 400:
                raise urllib.error.HTTPError(req.full_url, r.status, r.reason, r.headers, io.BytesIO(body))
            return io.BytesIO(body)
        raise AssertionError("unreachable")

    def call(self, method: str, body: dict | None = None, retries: int = 3,
             headers: dict | None = None) -> dict:
        data = json.dumps(body or {}).encode()
        req = urllib.request.Request(
            f"{self.url}/api/{method}", data,
            {"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}",
             **(headers or {})})
        for attempt in range(retries + 1):
            try:
                with self._open(req) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                raw = e.read().decode(errors="replace")
                try:
                    j = json.loads(raw)
                except ValueError:
                    j = {}
                if e.code == 429 and attempt < retries:
                    time.sleep(float(e.headers.get("Retry-After") or 2 ** attempt))
                    continue
                if e.code in GATEWAY and attempt < retries:
                    time.sleep(2 ** attempt)
                    continue
                raise OutlineError(method, e.code, j.get("error", ""), j.get("message", raw[:200]))
            except UNREACHABLE as e:
                # one that was sent may have been carried out, so only a read is sent again
                if attempt < retries and (not isinstance(e, NoAnswer) or method.endswith(READS)):
                    time.sleep(2 ** attempt)
                    continue
                raise
        raise AssertionError("unreachable")

    def data(self, method: str, body: dict | None = None):
        return self.call(method, body).get("data")

    def structure(self, doc_id: str) -> dict | None:
        """A document as Outline's editor holds it (ProseMirror JSON), comment marks included.
        API version 3 returns it in place of the markdown; the markdown has no comment marks."""
        got = self.call("documents.info", {"id": doc_id}, headers={"x-api-version": "3"})
        doc = (got.get("data") or {})
        return (doc.get("document") or doc).get("data")

    def paged(self, method: str, body: dict | None = None, limit: int = 100):
        """Every row of a paginated list method."""
        offset = 0
        while True:
            page = self.data(method, {**(body or {}), "limit": limit, "offset": offset}) or []
            yield from page
            if len(page) < limit:
                return
            offset += limit

    def wait_ready(self, timeout: float = 600.0, every: float = 10.0, log=None) -> dict:
        """Who the key belongs to, once Outline answers: a server that is down or restarting (a
        gateway error, or no connection) is waited for until `timeout` seconds, then raised. Any
        other error (a bad key, say) is raised at once."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                return self.me()
            except (OutlineError, *UNREACHABLE) as e:
                if isinstance(e, OutlineError) and e.status not in GATEWAY:
                    raise
                if time.monotonic() >= deadline:
                    raise
                if log:
                    log(f"waiting for Outline: {e}")
                time.sleep(every)

    # ---- who am I
    def me(self) -> dict:
        if self._me is None:
            self._me = self.data("auth.info")["user"]
        return self._me

    # ---- collections
    def collection_by_name(self, name: str) -> dict | None:
        for c in self.paged("collections.list"):
            if c["name"] == name:
                return c
        return None

    def ensure_collection(self, name: str, description: str = "") -> dict:
        return self.collection_by_name(name) or self.data(
            "collections.create", {"name": name, "description": description,
                                   "permission": "read_write", "sharing": False})

    # ---- documents
    def create_document(self, collection_id: str, title: str, text: str,
                        parent_id: str | None = None) -> dict:
        body = {"collectionId": collection_id, "title": title, "text": text, "publish": True}
        if parent_id:
            body["parentDocumentId"] = parent_id
        return self.data("documents.create", body)

    def document(self, doc_id: str) -> dict:
        return self.data("documents.info", {"id": doc_id})

    def patch(self, doc_id: str, find: str, text: str) -> dict:
        """Replace the first occurrence of `find` (markdown) with `text`. Keeps comments elsewhere."""
        return self.data("documents.update",
                         {"id": doc_id, "editMode": "patch", "findText": find, "text": text})

    def append(self, doc_id: str, text: str) -> dict:
        """Add `text` after the last block. Touches no existing block, so every comment stays."""
        return self.data("documents.update", {"id": doc_id, "editMode": "append", "text": text})

    def replace(self, doc_id: str, text: str) -> dict:
        """Replace the whole body. Removes every comment anchor, so only for docs margin owns
        outright (the scratch document), never for a document someone may have commented on."""
        return self.data("documents.update", {"id": doc_id, "editMode": "replace", "text": text})

    def revisions(self, doc_id: str) -> list[dict]:
        """Every saved revision of a document, each with `createdBy`."""
        return list(self.paged("revisions.list", {"documentId": doc_id}))

    def set_title(self, doc_id: str, title: str) -> dict:
        return self.data("documents.update", {"id": doc_id, "title": title})

    # ---- attachments
    def upload(self, name: str, content_type: str, data: bytes, document_id: str, retries: int = 3) -> str:
        """Upload a file as an attachment of `document_id` and return the address a document uses
        for it (`/api/attachments.redirect?id=...`).

        Outline answers attachments.create with where to send the bytes: its own files.create when
        it stores files itself, or a storage service's pre-signed address. The API key goes only to
        Outline's own address, never to a storage service."""
        import uuid
        d = self.data("attachments.create", {"name": name, "contentType": content_type,
                                             "size": len(data), "documentId": document_id,
                                             "preset": "documentAttachment"})
        up = d["uploadUrl"]
        for base in (self.url, self.public_url):    # its own files.create, by whichever address it says
            if up.startswith(base + "/"):
                up = up[len(base):]
                break
        own = up.startswith("/")
        if own:
            up = self.url + up
        b = "----margin" + uuid.uuid4().hex
        parts = [f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                 for k, v in (d.get("form") or {}).items()]
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                     f"Content-Type: {content_type}\r\n\r\n".encode() + data + b"\r\n")
        parts.append(f"--{b}--\r\n".encode())
        headers = {"Content-Type": f"multipart/form-data; boundary={b}"}
        if own:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(up, b"".join(parts), headers)
        for attempt in range(retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=max(self.timeout, 120)) as r:
                    r.read()
                break
            except urllib.error.HTTPError as e:
                raise OutlineError("upload", e.code, "", e.read().decode(errors="replace")[:200])
            except urllib.error.URLError:           # not sent, so it is sent again, as call does
                if attempt == retries:
                    raise
                time.sleep(2 ** attempt)
            except (http.client.HTTPException, OSError) as e:
                raise NoAnswer(e) from e
        return d["attachment"]["url"]

    def documents(self, collection_id: str | None = None, limit: int = 10):
        """The documents of a collection, or of every collection the key can read when none is named, the most
        recently updated first. Each comes with its text, so the pages are small and a caller stops reading
        once it reaches what it saw before."""
        body = {"sort": "updatedAt", "direction": "DESC"}
        if collection_id:
            body["collectionId"] = collection_id
        return self.paged("documents.list", body, limit=limit)

    # ---- comments
    def comments(self, collection_id: str | None = None, document_id: str | None = None):
        body: dict = {"includeAnchorText": True, "sort": "createdAt", "direction": "DESC"}
        if collection_id:
            body["collectionId"] = collection_id
        if document_id:
            body["documentId"] = document_id
        return self.paged("comments.list", body)

    def comment(self, comment_id: str) -> dict:
        return self.data("comments.info", {"id": comment_id, "includeAnchorText": True})

    def reply(self, document_id: str, parent_id: str | None, text: str,
              anchor: str | None = None) -> dict:
        body: dict = {"documentId": document_id, "text": text}
        if parent_id:
            body["parentCommentId"] = parent_id
        if anchor:
            body["anchorText"] = anchor
        return self.data("comments.create", body)

    def comment_with_id(self, comment_id: str, document_id: str, text: str, parent_id: str | None = None,
                        anchor: dict | None = None) -> dict:
        """A comment under an id that was chosen before Outline knew it. `anchor` holds anchorText, anchorPrefix and
        anchorSuffix. Outline refuses one it does not find, with 400 or 404, and then keeps no comment."""
        body = {"id": comment_id, "documentId": document_id, "text": text, **(anchor or {})}
        if parent_id:
            body["parentCommentId"] = parent_id
        return self.data("comments.create", body)

    def resolve(self, comment_id: str) -> dict:
        return self.data("comments.resolve", {"id": comment_id})

    def unresolve(self, comment_id: str) -> dict:
        return self.data("comments.unresolve", {"id": comment_id})

    # ---- webhooks
    def webhooks(self) -> list[dict]:
        return list(self.paged("webhookSubscriptions.list"))

    def ensure_webhook(self, name: str, url: str, secret: str, events: list[str]) -> dict:
        """Create the subscription, or repair it. Outline switches a subscription off after
        repeated failed deliveries, and an update switches it back on."""
        for w in self.webhooks():
            if w.get("url") == url:
                if w.get("enabled") is False or sorted(w.get("events") or []) != sorted(events):
                    w = self.data("webhookSubscriptions.update",
                                  {"id": w["id"], "name": name, "url": url, "secret": secret,
                                   "events": events})
                return w
        return self.data("webhookSubscriptions.create",
                         {"name": name, "url": url, "secret": secret, "events": events})


def doc_url(base: str, doc: dict) -> str:
    return f"{base.rstrip('/')}{doc.get('url') or '/doc/' + doc['id']}"


def comment_text(data: dict | None) -> str:
    """Plain text of a ProseMirror comment body. Mentions render as @Label."""
    out: list[str] = []

    def walk(node: dict) -> None:
        t = node.get("type")
        if t == "text":
            out.append(node.get("text", ""))
        elif t == "mention":
            out.append("@" + (node.get("attrs", {}).get("label") or ""))
        elif t == "hard_break":
            out.append("\n")
        for child in node.get("content", []) or []:
            walk(child)
        if t in ("paragraph", "heading", "list_item", "blockquote"):
            out.append("\n")

    walk(data or {})
    return "".join(out).strip()


def mentions(data: dict | None) -> set[str]:
    """User ids mentioned in a ProseMirror comment body."""
    found: set[str] = set()

    def walk(node: dict) -> None:
        if node.get("type") == "mention":
            a = node.get("attrs", {})
            if a.get("type", "user") == "user" and a.get("modelId"):
                found.add(a["modelId"])
        for child in node.get("content", []) or []:
            walk(child)

    walk(data or {})
    return found


def quote(s: str) -> str:
    return urllib.parse.quote(s, safe="")
