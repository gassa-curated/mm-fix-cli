"""A local TCP-to-TLS bridge for QuickFIX builds without TLS.

The PyPI ``quickfix`` package is built without OpenSSL, so its initiator can
only open plain TCP. The gateway takes TLS 1.2+ only (spec 3.1). The bridge
listens on 127.0.0.1 (an ephemeral port); QuickFIX connects there, and for
each such connection the bridge opens a TLS connection to the gateway and
copies bytes both ways. QuickFIX's reconnects become new bridge connections.

The gateway's certificate is verified with Python's ``ssl`` module: the chain
against ``ca_file`` (the gateway's own certificate when it is self-signed, or
the CA that issued it; the system's trust store when not given) and the host
name against the certificate's names.
"""

from __future__ import annotations

import hashlib
import select
import socket
import ssl
import struct
import threading
from pathlib import Path
from typing import Callable, Optional


def tls_context(ca_file: Optional[Path]) -> ssl.SSLContext:
    """TLS 1.2+ client context that trusts ``ca_file`` (PEM), or the system store."""
    ctx = ssl.create_default_context(cafile=str(ca_file) if ca_file else None)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


class TlsBridge(threading.Thread):
    """127.0.0.1:<port> (plain, for QuickFIX) <-> TLS to ``host:port``. One connection at a time."""

    def __init__(self, host: str, port: int, ca_file: Optional[Path] = None, server_name: Optional[str] = None,
                 on_event: Optional[Callable[[str], None]] = None, connect_timeout: float = 10.0):
        super().__init__(daemon=True, name=f"tls-bridge-{host}:{port}")
        self.host, self.port = host, port
        self.server_name = server_name or host
        self.ctx = tls_context(ca_file)
        self.connect_timeout = connect_timeout
        self.on_event = on_event or (lambda line: None)
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.local_port = self.listener.getsockname()[1]
        self._stopped = threading.Event()
        self._pair = None
        self.last_error: Optional[str] = None
        self.source_address: Optional[str] = None

    # -------------------------------------------------------------- thread
    def run(self) -> None:
        self.listener.settimeout(0.5)  # closing a socket does not wake accept() everywhere
        while not self._stopped.is_set():
            try:
                local, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            local.settimeout(None)
            local.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            remote = self._open()
            if remote is None:
                local.close()
                continue
            self._pair = (local, remote)
            try:
                self._pump(local, remote)
            finally:
                self._pair = None

    def _open(self):
        try:
            raw = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
            # FIX messages are small: send each at once (no Nagle delay), as QuickFIX does.
            raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as e:
            self._fail(f"cannot connect to {self.host}:{self.port}: {e}")
            return None
        try:
            remote = self.ctx.wrap_socket(raw, server_hostname=self.server_name)
        except ssl.SSLCertVerificationError as e:
            raw.close()
            self._fail(f"TLS: the gateway's certificate does not verify ({e.verify_message}); "
                       f"check ca_file / server_name")
            return None
        except (OSError, ssl.SSLError) as e:
            raw.close()
            self._fail(f"TLS handshake with {self.host}:{self.port} failed: {e}")
            return None
        remote.settimeout(None)
        self.last_error = None
        self.source_address = remote.getsockname()[0]
        cert = remote.getpeercert(binary_form=True) or b""
        fingerprint = hashlib.sha256(cert).hexdigest()
        self.on_event(f"TLS {remote.version()} {remote.cipher()[0]} to {self.host}:{self.port} "
                      f"from {self.source_address}; certificate sha256 {fingerprint[:16]}...")
        return remote

    def _fail(self, why: str) -> None:
        self.last_error = why
        self.on_event(why)

    @staticmethod
    def _read_tls(remote: ssl.SSLSocket) -> Optional[bytes]:
        """Application data from the gateway; None when the readable record carried none.

        A readable TLS socket does not mean application data: with TLS 1.3 the server sends
        NewSessionTicket records right after the handshake. A blocking read would take them and then
        wait for data the gateway only sends after our Logon, which QuickFIX has meanwhile handed to
        the bridge on the local side. So the read does not block; writes still do.
        """
        remote.setblocking(False)
        try:
            return remote.recv(65536)
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
            return None
        finally:
            remote.setblocking(True)

    def _pump(self, local: socket.socket, remote: ssl.SSLSocket) -> None:
        socks = [local, remote]
        why = ""
        try:
            while not self._stopped.is_set():
                # Bytes already decrypted inside the SSL object do not show up in select().
                readable = [remote] if remote.pending() else select.select(socks, [], [], 1.0)[0]
                for s in readable:
                    data = self._read_tls(remote) if s is remote else s.recv(65536)
                    if data is None:
                        continue
                    if not data:
                        why = "closed by the gateway" if s is remote else "closed by QuickFIX"
                        return
                    (local if s is remote else remote).sendall(data)
        except (OSError, ssl.SSLError) as e:
            why = "dropped (TCP reset, no Logout)" if self._pair is None else f"error: {e}"
        finally:
            for s in socks:
                try:
                    s.close()
                except OSError:
                    pass
            if why == "closed by the gateway":
                self.last_error = "the gateway closed the connection"
            self.on_event(f"connection to {self.host}:{self.port} {why or 'ended'}")

    # -------------------------------------------------------------- control
    def drop(self) -> None:
        """Abort the current connection (TCP reset, no Logout), e.g. to try CancelOnDisconnect."""
        pair, self._pair = self._pair, None  # None: the pump reports the drop, not a socket error
        if not pair:
            return
        for s in pair:
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                s.close()
            except OSError:
                pass

    def stop(self) -> None:
        self._stopped.set()
        self.drop()
        try:
            self.listener.close()
        except OSError:
            pass
