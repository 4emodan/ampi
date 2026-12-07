"""A fake Telegram Bot API: real HTTPS on 127.0.0.1, in a thread of the test process.

Serves /bot<token>/<method> (JSON, form or multipart bodies) and /file/bot<token>/<path>. Per bot token it keeps a queue
of updates and a log of every call. The server presents a leaf certificate signed by a throwaway CA (see make_cert); a
process under test trusts the CA through SSL_CERT_FILE=<fake.ca_file> and reaches the fake at fake.url (the bridge's
`telegram_api` setting).

    tls = make_cert(directory)                        # Tls(ca, cert, key)
    fake = TelegramFake(tls.cert, tls.key, tls.ca).start()
    fake.push_private(TOKEN, 111, "hello")            # an update for getUpdates
    fake.fail_429("sendMessage", retry_after=1)       # the next sendMessage answers 429
    call = fake.wait_call("sendMessage", token=TOKEN) # blocks until the bridge calls it
    fake.stop()
"""

from __future__ import annotations

import json
import shutil
import ssl
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, NamedTuple
from urllib.parse import parse_qsl, unquote, urlsplit


class Tls(NamedTuple):
    """What make_cert wrote: the CA certificate (the trust anchor: SSL_CERT_FILE), the leaf certificate the server presents,
    and the leaf's private key."""

    ca: Path
    cert: Path
    key: Path


def make_cert(directory: Path) -> Tls:
    """A two-level chain for 127.0.0.1 and localhost: a CA (CA:TRUE; its certificate is what SSL_CERT_FILE names) and a leaf
    signed by it (CA:FALSE, serverAuth, the SANs) that the server presents. One self-signed certificate that is both CA and
    server would pass Python's ssl but not rustls-webpki, which refuses a CA certificate as the end entity
    (CaUsedAsEndEntity); a real server's certificate is never one. Needs openssl."""
    if shutil.which("openssl") is None:
        raise RuntimeError("openssl is needed to make the fake Telegram API's certificate")
    ca, ca_key = directory / "fake-telegram-ca.crt", directory / "fake-telegram-ca.key"
    cert, key, csr = directory / "fake-telegram.crt", directory / "fake-telegram.key", directory / "fake-telegram.csr"
    # (explicit configs, so the system's openssl.cnf adds nothing twice)
    ca_conf, leaf_conf = directory / "fake-telegram-ca.cnf", directory / "fake-telegram.cnf"
    ca_conf.write_text("[req]\ndistinguished_name = dn\nprompt = no\nx509_extensions = ext\n[dn]\nCN = Ampi contract test CA\n[ext]\n"
                       "basicConstraints = critical, CA:TRUE, pathlen:0\nkeyUsage = critical, keyCertSign, cRLSign\n"
                       "subjectKeyIdentifier = hash\n")
    leaf_conf.write_text("[req]\ndistinguished_name = dn\nprompt = no\n[dn]\nCN = localhost\n[ext]\n"
                         "basicConstraints = critical, CA:FALSE\nkeyUsage = critical, digitalSignature\n"
                         "extendedKeyUsage = serverAuth\nsubjectAltName = IP:127.0.0.1, DNS:localhost\n"
                         "subjectKeyIdentifier = hash\nauthorityKeyIdentifier = keyid\n")
    ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
    run = lambda *argv: subprocess.run(["openssl", *argv], check=True, capture_output=True)  # noqa: E731
    run("req", "-x509", *ec, "-days", "2", "-config", str(ca_conf), "-keyout", str(ca_key), "-out", str(ca))
    run("req", "-new", *ec, "-config", str(leaf_conf), "-keyout", str(key), "-out", str(csr))
    run("x509", "-req", "-in", str(csr), "-CA", str(ca), "-CAkey", str(ca_key), "-CAcreateserial", "-days", "2",
        "-extfile", str(leaf_conf), "-extensions", "ext", "-out", str(cert))
    return Tls(ca, cert, key)

@dataclass
class Call:
    """One request the fake received."""

    n: int
    token: str
    method: str
    params: dict[str, Any]  # JSON bodies as sent; form and multipart fields as strings (see param())
    files: dict[str, tuple[str, bytes]] = field(default_factory=dict)  # multipart file parts: field -> (filename, bytes)
    status: int = 200  # what the fake answered (a scripted fault shows here)
    result: Any = None  # what the fake answered as "result" (None for a fault)
    at: float = field(default_factory=time.monotonic)

    def param(self, name: str, default: Any = None) -> Any:
        """A parameter with JSON-looking strings (multipart sends dicts and lists as JSON text) decoded."""
        v = self.params.get(name, default)
        if isinstance(v, str) and v[:1] in "[{":
            try:
                return json.loads(v)
            except ValueError:
                pass
        return v


@dataclass
class _Fault:
    method: str
    kind: str  # 429 | 400 | 500 | drop
    times: int
    detail: Any = None  # retry_after seconds, or the 400 description
    token: str | None = None
    when: Callable[[Call], bool] | None = None


class _Bot:
    def __init__(self, token: str):
        self.token = token
        self.updates: list[dict] = []
        self.next_update = 100
        self.next_message = 1000
        self.next_thread = 5000


class TelegramFake:
    def __init__(self, cert_file: Path, key_file: Path, ca_file: Path | None = None):
        """`cert_file`/`key_file`: what the server presents. `ca_file`: what a client trusts (SSL_CERT_FILE); the certificate
        itself when it is its own anchor."""
        self.cert_file, self.key_file = Path(cert_file), Path(key_file)
        self.ca_file = Path(ca_file) if ca_file is not None else self.cert_file
        self.cv = threading.Condition()
        self.bots: dict[str, _Bot] = {}
        self.log: list[Call] = []
        self.faults: list[_Fault] = []
        self.files: dict[str, tuple[str, bytes]] = {}  # file_id -> (file_path, content)
        self.closing = False
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # --- lifecycle ------------------------------------------------------------------------------------------

    def start(self) -> "TelegramFake":
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.cert_file, self.key_file)
        fake = self

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            request_queue_size = 64

            def get_request(self):
                sock, addr = super().get_request()
                return ctx.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), addr

            def handle_error(self, request, client_address):
                if not isinstance(sys.exc_info()[1], (OSError, ssl.SSLError)):  # (a client that hangs up is not news)
                    super().handle_error(request, client_address)

        class Handler(_Handler):
            owner = fake

        self._server = Server(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, name="fake-telegram", daemon=True)
        self._thread.start()
        return self

    @property
    def url(self) -> str:
        assert self._server is not None, "start() first"
        return f"https://127.0.0.1:{self._server.server_address[1]}"

    def stop(self) -> None:
        with self.cv:
            self.closing = True
            self.cv.notify_all()  # wakes the long polls
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(5)

    # --- what a test sets up --------------------------------------------------------------------------------

    def bot(self, token: str) -> _Bot:
        with self.cv:
            return self.bots.setdefault(token, _Bot(token))

    def push_update(self, token: str, update: dict) -> dict:
        """Queues an update (without update_id: the fake numbers them). Wakes a waiting getUpdates."""
        with self.cv:
            bot = self.bot(token)
            update = {"update_id": bot.next_update, **update}
            bot.next_update += 1
            bot.updates.append(update)
            self.cv.notify_all()
            return update

    def _message(self, token: str, chat: dict, sender: dict, text: str | None, thread_id: int | None, extra: dict) -> dict:
        with self.cv:
            bot = self.bot(token)
            bot.next_message += 1
            message_id = bot.next_message
        msg: dict[str, Any] = {"message_id": message_id, "date": int(time.time()), "chat": chat, "from": sender}
        if text is not None:
            msg["text"] = text
        if thread_id:
            msg["message_thread_id"] = thread_id
            msg["is_topic_message"] = True
        msg.update(extra)
        return msg

    @staticmethod
    def _user(user_id: int) -> dict:
        return {"id": user_id, "is_bot": False, "first_name": "Owner", "language_code": "en"}

    def push_private(self, token: str, user_id: int, text: str | None = None, **extra: Any) -> dict:
        """The owner writes in the private chat with the bot (chat id = user id). Extra keys (photo, document, caption,
        reply_to_message, forward_origin ...) go into the message."""
        chat = {"id": user_id, "type": "private", "first_name": "Owner"}
        return self.push_update(token, {"message": self._message(token, chat, self._user(user_id), text, None, extra)})

    def push_topic(self, token: str, user_id: int, thread_id: int, text: str | None = None, **extra: Any) -> dict:
        """A message in a topic of the private chat (message_thread_id set)."""
        chat = {"id": user_id, "type": "private", "first_name": "Owner"}
        return self.push_update(token, {"message": self._message(token, chat, self._user(user_id), text, thread_id, extra)})

    def push_group(self, token: str, chat_id: int, user_id: int, text: str | None = None, thread_id: int | None = None,
                   title: str = "Group", **extra: Any) -> dict:
        """A message in a group (chat_id negative, like Telegram's)."""
        chat = {"id": chat_id, "type": "supergroup", "title": title}
        return self.push_update(token, {"message": self._message(token, chat, self._user(user_id), text, thread_id, extra)})

    def push_callback(self, token: str, user_id: int, message_id: int, data: str, chat_id: int | None = None,
                      thread_id: int | None = None) -> dict:
        """A tap on an inline button of message `message_id` (in the user's private chat unless chat_id is given)."""
        cid = user_id if chat_id is None else chat_id
        chat = {"id": cid, "type": "private" if cid > 0 else "supergroup"}
        msg = self._message(token, chat, {"id": int(token.split(":")[0]) if token.split(":")[0].isdigit() else 1,
                                          "is_bot": True, "first_name": "Fake", "username": "fake_bot"}, None, thread_id, {})
        msg["message_id"] = message_id
        with self.cv:
            n = self.bot(token).next_update
        return self.push_update(token, {"callback_query": {"id": f"cb{n}", "from": self._user(user_id), "message": msg,
                                                           "chat_instance": "fake", "data": data}})

    def add_file(self, file_id: str, file_path: str, content: bytes) -> None:
        """A file getFile can name and /file/bot<token>/<file_path> serves (any token)."""
        with self.cv:
            self.files[file_id] = (file_path, content)

    def fail(self, method: str, kind: str, times: int = 1, detail: Any = None, token: str | None = None,
             when: Callable[[Call], bool] | None = None) -> None:
        """The next `times` calls of `method` (matching `token` and `when(call)`, if given) fail as `kind`."""
        with self.cv:
            self.faults.append(_Fault(method, kind, times, detail, token, when))

    def fail_429(self, method: str, retry_after: int = 1, times: int = 1, **kw: Any) -> None:
        self.fail(method, "429", times, retry_after, **kw)

    def fail_400(self, method: str, description: str = "Bad Request: can't parse entities", times: int = 1, **kw: Any) -> None:
        self.fail(method, "400", times, description, **kw)

    def fail_500(self, method: str, times: int = 1, **kw: Any) -> None:
        self.fail(method, "500", times, **kw)

    def drop_connection(self, method: str, times: int = 1, **kw: Any) -> None:
        self.fail(method, "drop", times, **kw)

    def clear_faults(self) -> None:
        with self.cv:
            self.faults.clear()

    # --- what a test reads ----------------------------------------------------------------------------------

    def calls(self, method: str | None = None, token: str | None = None) -> list[Call]:
        with self.cv:
            return [c for c in self.log if (method is None or c.method == method) and (token is None or c.token == token)]

    def wait_call(self, method: str, token: str | None = None, where: Callable[[Call], bool] | None = None,
                  nth: int = 1, timeout: float = 10.0) -> Call:
        """Blocks until the nth matching call has arrived; returns it. Raises AssertionError on the deadline."""
        deadline = time.monotonic() + timeout

        def found() -> Call | None:
            hits = [c for c in self.log if c.method == method and (token is None or c.token == token)
                    and (where is None or where(c))]
            return hits[nth - 1] if len(hits) >= nth else None

        with self.cv:
            while (hit := found()) is None:
                left = deadline - time.monotonic()
                if left <= 0:
                    seen = [c.method for c in self.log if c.method != "getUpdates"]
                    raise AssertionError(f"the fake Telegram API never got call {nth} of {method} (saw {seen})")
                self.cv.wait(left)
            return hit

    def pending(self, token: str) -> list[dict]:
        """Updates the bot has not confirmed yet (a later getUpdates offset removes them)."""
        with self.cv:
            return list(self.bot(token).updates)

    # --- answering ------------------------------------------------------------------------------------------

    def _take_fault(self, call: Call) -> _Fault | None:
        with self.cv:
            for f in self.faults:
                if f.method == call.method and f.times > 0 and f.token in (None, call.token) \
                        and (f.when is None or f.when(call)):
                    f.times -= 1
                    return f
        return None

    def _answer(self, call: Call) -> Any:
        """The result of a method, or raises _Error for a refusal."""
        bot = self.bot(call.token)
        p, m = call.params, call.method
        if m == "getMe":
            first = call.token.split(":")[0]
            return {"id": int(first) if first.isdigit() else 1, "is_bot": True, "first_name": "Fake", "username": "fake_bot",
                    "can_join_groups": True, "has_topics_enabled": True}
        if m == "getUpdates":
            return self._updates(bot, p)
        if m in ("setMyCommands", "answerCallbackQuery", "sendChatAction", "setMessageReaction", "deleteMessage"):
            return True
        if m in ("sendMessage", "sendPhoto", "sendDocument", "editMessageText"):
            chat_id = int(p.get("chat_id", 0) or 0)
            chat = {"id": chat_id, "type": "private" if chat_id > 0 else "supergroup"}
            me = {"id": 1, "is_bot": True, "first_name": "Fake", "username": "fake_bot"}
            thread = int(p["message_thread_id"]) if p.get("message_thread_id") else None
            extra: dict[str, Any] = {}
            if m == "sendMessage" or m == "editMessageText":
                extra["text"] = p.get("text", "")
            else:
                extra["caption"] = p.get("caption", "")
            msg = self._message(call.token, chat, me, None, thread, extra)
            if m == "editMessageText":
                msg["message_id"] = int(p.get("message_id", msg["message_id"]))
            if p.get("reply_markup"):
                msg["reply_markup"] = call.param("reply_markup")
            return msg
        if m == "createForumTopic":
            with self.cv:
                bot.next_thread += 1
                return {"message_thread_id": bot.next_thread, "name": p.get("name", ""), "icon_color": 7322096}
        if m == "getFile":
            with self.cv:
                known = self.files.get(str(p.get("file_id")))
            if known is None:
                raise _Error(400, "Bad Request: wrong file_id or the file is temporarily unavailable")
            return {"file_id": p["file_id"], "file_unique_id": "u" + str(p["file_id"]), "file_size": len(known[1]),
                    "file_path": known[0]}
        raise _Error(404, "Not Found")

    def _updates(self, bot: _Bot, p: dict) -> list[dict]:
        timeout = float(p.get("timeout") or 0)
        deadline = time.monotonic() + timeout
        with self.cv:
            offset = p.get("offset")
            if offset is not None:  # everything below the offset is confirmed and gone
                bot.updates = [u for u in bot.updates if u["update_id"] >= int(offset)]
            while not bot.updates and not self.closing:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.cv.wait(left)
            return list(bot.updates[: int(p.get("limit") or 100)])


class _Error(Exception):
    def __init__(self, code: int, description: str):
        super().__init__(description)
        self.code, self.description = code, description


def _parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
    msg = BytesParser().parsebytes(b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body)
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in msg.get_payload() if msg.is_multipart() else []:
        name = part.get_param("name", header="content-disposition")
        payload = part.get_payload(decode=True) or b""
        if part.get_filename() is not None:
            files[name] = (part.get_filename(), payload)
        else:
            fields[name] = payload.decode("utf-8", "replace")
    return fields, files


class _Handler(BaseHTTPRequestHandler):
    owner: TelegramFake
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        self.request.settimeout(60)
        self.request.do_handshake()
        super().setup()

    def log_message(self, *args: Any) -> None:
        pass

    def _send(self, status: int, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload).encode())

    def do_GET(self) -> None:
        self._handle()

    def do_POST(self) -> None:
        self._handle()

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        parts = urlsplit(self.path)
        segments = [unquote(s) for s in parts.path.split("/")[1:]]
        if len(segments) >= 3 and segments[0] == "file" and segments[1].startswith("bot"):
            self._download("/".join(segments[2:]))
            return
        if len(segments) != 2 or not segments[0].startswith("bot"):
            self._json(404, {"ok": False, "error_code": 404, "description": "Not Found"})
            return
        token, method = segments[0][3:], segments[1]
        ctype = self.headers.get("Content-Type", "")
        params: dict[str, Any] = dict(parse_qsl(parts.query))
        files: dict[str, tuple[str, bytes]] = {}
        try:
            if ctype.startswith("application/json") and body:
                params.update(json.loads(body))
            elif ctype.startswith("multipart/form-data"):
                fields, files = _parse_multipart(ctype, body)
                params.update(fields)
            elif body:
                params.update(parse_qsl(body.decode("utf-8", "replace")))
        except ValueError:
            self._json(400, {"ok": False, "error_code": 400, "description": "Bad Request: invalid body"})
            return
        owner = self.owner
        with owner.cv:
            call = Call(len(owner.log) + 1, token, method, params, files)
            owner.log.append(call)
            owner.cv.notify_all()
        fault = owner._take_fault(call)
        if fault is not None and fault.kind == "drop":
            call.status = 0
            self.close_connection = True
            self.connection.close()
            return
        try:
            if fault is not None:
                raise _Error({"429": 429, "400": 400, "500": 500}[fault.kind], "")
            result = owner._answer(call)
            call.result = result
            payload: dict[str, Any] = {"ok": True, "result": result}
            status = 200
        except _Error as e:
            status = e.code
            payload = {"ok": False, "error_code": e.code, "description": e.description}
            if fault is not None and fault.kind == "429":
                payload["description"] = f"Too Many Requests: retry after {fault.detail}"
                payload["parameters"] = {"retry_after": fault.detail}
            elif fault is not None and fault.kind == "400":
                payload["description"] = fault.detail
            elif fault is not None:
                payload["description"] = "Internal Server Error"
        call.status = status
        with owner.cv:
            owner.cv.notify_all()
        self._json(status, payload)

    def _download(self, file_path: str) -> None:
        with self.owner.cv:
            hit = next((c for p, c in self.owner.files.values() if p == file_path), None)
        if hit is None:
            self._json(404, {"ok": False, "error_code": 404, "description": "Not Found"})
        else:
            self._send(200, hit, "application/octet-stream")
