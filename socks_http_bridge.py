#!/usr/bin/env python3
"""Tiny HTTP-proxy -> SOCKS5 bridge (stdlib only).

Why: ARTEX profile proxies must be http/https URLs (its save API rejects
socks5), while tor speaks SOCKS5. OP bridged tor through privoxy for the
same reason (opencode/Bun); Debian's privoxy proved unreliable under a
normal home dir (privilege drop + config access), so this replaces it:
listens as an HTTP proxy, tunnels CONNECT and plain HTTP through a
SOCKS5 upstream (the local tor).

  python3 socks_http_bridge.py [--listen 127.0.0.1:8118] [--socks 127.0.0.1:9050]
"""

import argparse
import socket
import threading


def socks_connect(up_host, up_port, dst_host, dst_port, timeout=30):
    s = socket.create_connection((up_host, up_port), timeout=timeout)
    s.sendall(b"\x05\x01\x00")  # VER, NMETHODS, NOAUTH
    resp = _recv_exact(s, 2)
    if resp[1] != 0x00:
        raise OSError("socks upstream refused no-auth")
    host_b = dst_host.encode()
    req = b"\x05\x01\x00\x03" + bytes([len(host_b)]) + host_b + dst_port.to_bytes(2, "big")
    s.sendall(req)
    head = _recv_exact(s, 4)  # VER REP RSV ATYP
    if head[1] != 0x00:
        raise OSError(f"socks connect failed status={head[1]}")
    atyp = head[3]
    if atyp == 0x01:
        _recv_exact(s, 6)
    elif atyp == 0x03:
        ln = _recv_exact(s, 1)[0]
        _recv_exact(s, ln + 2)
    elif atyp == 0x04:
        _recv_exact(s, 18)
    return s


def _recv_exact(s, n):
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise OSError("upstream closed early")
        buf += chunk
    return buf


def pump(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def read_headers(conn, limit=65536):
    buf = b""
    while b"\r\n\r\n" not in buf and len(buf) < limit:
        chunk = conn.recv(4096)
        if not chunk:
            break
        buf += chunk
    head, _, rest = buf.partition(b"\r\n\r\n")
    return head.decode("iso-8859-1", "replace"), rest


def handle(conn, socks_host, socks_port):
    try:
        head, rest = read_headers(conn)
        if not head:
            return
        lines = head.split("\r\n")
        method, target, _ver = lines[0].split(" ", 2)
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if method.upper() == "CONNECT":
            host, _, port_s = target.rpartition(":")
            upstream = socks_connect(socks_host, socks_port, host, int(port_s or 443))
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if rest:
                upstream.sendall(rest)
            t = threading.Thread(target=pump, args=(conn, upstream), daemon=True)
            t.start()
            pump(upstream, conn)
            return
        # Plain HTTP proxy request: absolute URI -> origin form.
        from urllib.parse import urlsplit
        u = urlsplit(target)
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        upstream = socks_connect(socks_host, socks_port, u.hostname, u.port or 80)
        req_lines = [f"{method} {path} HTTP/1.1"]
        for line in lines[1:]:
            if line.lower().startswith(("proxy-connection", "proxy-authorization")):
                continue
            req_lines.append(line)
        upstream.sendall(("\r\n".join(req_lines) + "\r\n\r\n").encode("iso-8859-1"))
        if rest:
            upstream.sendall(rest)
        # Forward any remaining request body (Content-Length only; chunked
        # request bodies from our clients are not expected).
        remaining = int(headers.get("content-length", "0") or 0) - len(rest)
        # rest already consumed part of the body as read; send the remainder.
        try:
            while remaining > 0:
                chunk = conn.recv(min(65536, remaining))
                if not chunk:
                    break
                upstream.sendall(chunk)
                remaining -= len(chunk)
        except OSError:
            pass
        pump(upstream, conn)
    except Exception:  # noqa: BLE001 - one bad client must not kill the bridge
        try:
            conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
        except OSError:
            pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def forward_main(spec):
    """Raw TCP forward: spec is LISTEN=TARGET, e.g. 0.0.0.0:40001=127.0.0.1:18118.

    Used when ARTEX runs in Docker: the container reaches the host-listen
    bridge/WARP proxy through host.docker.internal:<forward-port>.
    """
    listen_s, _, target_s = spec.partition("=")
    lh, _, lp = listen_s.rpartition(":")
    th, _, tp = target_s.rpartition(":")
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((lh or "0.0.0.0", int(lp)))
    srv.listen(50)
    print(f"tcp-forward {listen_s} -> {target_s}", flush=True)

    def handle(client):
        try:
            upstream = socket.create_connection((th, int(tp)), timeout=30)
        except OSError:
            client.close()
            return
        threading.Thread(target=pump, args=(client, upstream), daemon=True).start()
        pump(upstream, client)

    while True:
        conn, _ = srv.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--listen", default="127.0.0.1:8118")
    ap.add_argument("--socks", default="127.0.0.1:9050")
    ap.add_argument("--forward", help="raw TCP forward LISTEN=TARGET (overrides --listen/--socks)")
    args = ap.parse_args()
    if args.forward:
        forward_main(args.forward)
        return
    lh, _, lp = args.listen.rpartition(":")
    sh, _, sp = args.socks.rpartition(":")
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((lh or "127.0.0.1", int(lp)))
    srv.listen(50)
    print(f"http-proxy bridge {args.listen} -> socks {args.socks}", flush=True)
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=handle, args=(conn, sh, int(sp)), daemon=True).start()


if __name__ == "__main__":
    main()
