"""A plain-HTTP server on 127.0.0.1 that answers as each test says.

The transport tests need a socket: what they prove - a deadline that holds while
a body trickles in, a kept connection, a stale one replaced - happens in the
socket, where a fake transport cannot reach. Nothing leaves the machine.
"""

from __future__ import annotations

import socket
import threading
import time
from typing import Callable, List, Optional

Respond = Callable[["Exchange"], None]


class Exchange:
    """One request on one connection, and the socket to answer on."""

    def __init__(self, sock: socket.socket, connection: int, number: int, head: bytes, body: bytes) -> None:
        self.sock = sock
        self.connection = connection
        self.number = number
        self.head = head
        self.body = body

    def send(self, status: int = 200, body: bytes = b"{}", headers: Optional[List[str]] = None) -> None:
        lines = ["HTTP/1.1 {0} X".format(status), "Content-Length: {0}".format(len(body))] + (headers or [])
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)

    def trickle(self, body: bytes, delay: float) -> None:
        self.sock.sendall("HTTP/1.1 200 X\r\nContent-Length: {0}\r\n\r\n".format(len(body)).encode())
        for i in range(len(body)):
            self.sock.sendall(body[i:i + 1])
            time.sleep(delay)


class Loopback:
    """Serves until closed. ``respond`` answers each request; returning without
    sending anything leaves the client waiting. ``close_after`` closes each
    connection after that many answers, without saying so in a header."""

    def __init__(self, respond: Respond, close_after: Optional[int] = None) -> None:
        self.respond = respond
        self.close_after = close_after
        self.connections = 0
        self.requests = 0
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.url = "http://127.0.0.1:{0}".format(self.port)
        self.open = True
        threading.Thread(target=self._serve, daemon=True).start()

    def __enter__(self) -> "Loopback":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.open = False
        self.sock.close()

    def _serve(self) -> None:
        while self.open:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._connection, args=(conn, self.connections), daemon=True).start()

    def _connection(self, conn: socket.socket, number: int) -> None:
        buffered = b""
        answered = 0
        with conn:
            try:
                while True:
                    while b"\r\n\r\n" not in buffered:
                        chunk = conn.recv(65536)
                        if not chunk:
                            return
                        buffered += chunk
                    head, _, buffered = buffered.partition(b"\r\n\r\n")
                    length = 0
                    for line in head.split(b"\r\n")[1:]:
                        name, _, value = line.partition(b":")
                        if name.strip().lower() == b"content-length":
                            length = int(value.strip())
                    while len(buffered) < length:
                        chunk = conn.recv(65536)
                        if not chunk:
                            return
                        buffered += chunk
                    body, buffered = buffered[:length], buffered[length:]
                    self.requests += 1
                    self.respond(Exchange(conn, number, self.requests, head, body))
                    answered += 1
                    if self.close_after is not None and answered >= self.close_after:
                        return
            except OSError:
                return


def free_port() -> int:
    """A port nothing listens on: connecting is refused at once."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port
