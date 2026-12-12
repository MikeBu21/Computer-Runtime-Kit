#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Leitet localhost:8080 auf das Dashboard an Port 5000 weiter.

Das Dashboard selbst bleibt auf 5000, weil Startskripte und Dienste dort
warten. Port 8080 hatte bisher keinen Dienst, deshalb kam im Browser
„connection refused“.
"""
from __future__ import annotations

import socket
import threading

LISTEN = ("127.0.0.1", 8080)
TARGET = ("127.0.0.1", 5000)


def _pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for sock in (src, dst):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _handle(client: socket.socket) -> None:
    try:
        upstream = socket.create_connection(TARGET, timeout=10)
    except OSError:
        client.close()
        return
    left = threading.Thread(target=_pipe, args=(client, upstream), daemon=True)
    right = threading.Thread(target=_pipe, args=(upstream, client), daemon=True)
    left.start()
    right.start()
    left.join()
    right.join()
    client.close()
    upstream.close()


def main() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(LISTEN)
    server.listen(64)
    while True:
        client, _addr = server.accept()
        threading.Thread(target=_handle, args=(client,), daemon=True).start()


if __name__ == "__main__":
    main()
