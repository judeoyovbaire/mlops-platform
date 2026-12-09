import socket
import ssl
import sys
import time

for host in sys.argv[1:]:
    t = time.time()
    try:
        ips = sorted(
            {a[4][0] for a in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)}
        )
    except Exception as e:
        print(f"{host}: DNS {type(e).__name__}")
        continue
    try:
        s = socket.create_connection((ips[0], 443), timeout=5)
        ss = ssl.create_default_context().wrap_socket(s, server_hostname=host)
        ss.settimeout(5)
        ss.sendall(b"GET / HTTP/1.1\r\nHost: " + host.encode() + b"\r\nConnection: close\r\n\r\n")
        line = ss.recv(64).split(b"\r\n")[0].decode()
        print(f"{host} ({ips[0]}): REACHED, {line} [{time.time() - t:.1f}s]")
    except Exception as e:
        print(f"{host} ({ips[0]}): NOT REACHED, {type(e).__name__} [{time.time() - t:.1f}s]")
