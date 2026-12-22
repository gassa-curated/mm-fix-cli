"""The TLS bridge on its own, against a TLS 1.3 server that, like the gateway, waits for the client to speak.

A TLS 1.3 server sends NewSessionTicket records right after the handshake. They make the socket readable
but carry no application data, so the bridge must not block reading them while QuickFIX's Logon waits on
the local side.
"""

import socket
import ssl
import threading
import time

from curated_fix.tls_bridge import TlsBridge

from fake_gateway import self_signed


class EchoAfterFirstMessage(threading.Thread):
    """TLS 1.3 server: sends its session tickets, reads what the client sends, echoes it back."""

    def __init__(self, cert, key):
        super().__init__(daemon=True)
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        self.ctx.num_tickets = 2
        self.ctx.load_cert_chain(cert, key)
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.received = b""

    def run(self):
        raw, _ = self.listener.accept()
        with self.ctx.wrap_socket(raw, server_side=True) as s:
            s.settimeout(5)
            try:
                data = s.recv(1024)
            except (OSError, ssl.SSLError):
                return
            self.received = data
            s.sendall(data)


def test_the_client_speaks_first_after_the_session_tickets_arrived(tmp_path):
    cert, key = self_signed(tmp_path)
    server = EchoAfterFirstMessage(cert, key)
    server.start()
    bridge = TlsBridge("127.0.0.1", server.port, ca_file=cert)
    bridge.start()
    try:
        with socket.create_connection(("127.0.0.1", bridge.local_port), timeout=5) as local:
            # QuickFIX connects, then writes its Logon a moment later: by then the tickets are in.
            time.sleep(0.5)
            local.sendall(b"8=FIX.4.4\x019=5\x0135=A\x0110=000\x01")
            local.settimeout(3)
            echoed = local.recv(1024)
        assert server.received == b"8=FIX.4.4\x019=5\x0135=A\x0110=000\x01"
        assert echoed == server.received
    finally:
        bridge.stop()
