"""Offline TCP/SOCKS/HTTP simulations: no public endpoints contacted."""
import importlib.util
import socket
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("proxy_atlas", Path(__file__).with_name("proxy_atlas.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def recv_until(conn, token=b"\r\n\r\n"):
    data = bytearray()
    while token not in data:
        part = conn.recv(4096)
        if not part:
            break
        data.extend(part)
    return bytes(data)


GOOD_REPLY = (b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n"
              b"Content-Length: 41\r\n\r\n<html><title>Example Domain</title></html>")


class ProxyCheckerTests(unittest.TestCase):
    def run_fake(self, proto, reply=GOOD_REPLY):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]
            errors = []
            def serve():
                try:
                    with listener.accept()[0] as conn:
                        conn.settimeout(2)
                        if proto == "socks5":
                            self.assertEqual(m.recv_exact(conn, 3, time.monotonic() + 2), b"\x05\x01\x00")
                            conn.sendall(b"\x05\x00")
                            req = conn.recv(255)
                            self.assertTrue(req.startswith(b"\x05\x01\x00\x03"))
                            conn.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x50")
                        elif proto == "socks4":
                            req = conn.recv(255)
                            self.assertTrue(req.startswith(b"\x04\x01\x00\x50"))
                            conn.sendall(b"\x00\x5a" + b"\x00" * 6)
                        req = recv_until(conn)
                        if proto == "https":
                            self.assertIn(b"CONNECT example.com:443", req)
                        else:
                            self.assertIn(b"GET ", req)
                        conn.sendall(reply)
                except Exception as e:
                    errors.append(e)
            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            status, latency = m.check_proxy({"ip": "127.0.0.1", "port": port, "protocol": proto}, timeout=2)
            worker.join(timeout=3)
            if errors:
                raise errors[0]
            return status, latency

    def test_http_verified_body(self):
        status, latency = self.run_fake("http")
        self.assertEqual(status, "Online")
        self.assertIsInstance(latency, int)

    def test_http_fake_200_rejected(self):
        self.assertEqual(self.run_fake("http", b"HTTP/1.1 200 OK\r\n\r\nNot the test page")[0],
                         "Offline")

    def test_http_403_rejected(self):
        self.assertEqual(self.run_fake("http", b"HTTP/1.1 403 Forbidden\r\n\r\nExample Domain")[0],
                         "Offline")

    def test_https_connect_without_tls_rejected(self):
        self.assertEqual(self.run_fake("https")[0], "Offline")

    def test_socks4_http_forwarding(self):
        self.assertEqual(self.run_fake("socks4")[0], "Online")

    def test_socks5_http_forwarding(self):
        self.assertEqual(self.run_fake("socks5")[0], "Online")

    def test_two_checks_required(self):
        row = {"ip": "8.8.8.8", "port": 1080, "protocol": "socks5"}
        with patch.object(m, "check_proxy", side_effect=[("Online", 200), ("Offline", None)]) as mock_check:
            self.assertEqual(m.verify_proxy(row), ("Offline", None))
            self.assertEqual(mock_check.call_count, 2)
        with patch.object(m, "check_proxy", side_effect=[("Online", 300), ("Online", 1250)]):
            self.assertEqual(m.verify_proxy(row), ("Online", 1250))


if __name__ == "__main__":
    unittest.main()

# Additional TLS integration tests run only when OpenSSL is available; all traffic
# stays on 127.0.0.1 and the proxy never contacts the Internet.
class HttpsTunnelTests(unittest.TestCase):
    def test_tls_end_to_end_verifies_hostname_and_body(self):
        import shutil, subprocess, tempfile, ssl
        if not shutil.which('openssl'):
            self.skipTest('openssl not installed (optional test fixture)')
        with tempfile.TemporaryDirectory() as folder:
            cert, key = Path(folder)/'testcert.pem', Path(folder)/'testkey.pem'
            subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes',
                            '-days','1','-keyout',str(key),'-out',str(cert),
                            '-subj','/CN=example.com','-addext','subjectAltName=DNS:example.com'],
                           check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            with socket.socket() as listener:
                listener.bind(('127.0.0.1',0));listener.listen(1)
                port=listener.getsockname()[1]
                errors=[]
                def serve():
                    try:
                        with listener.accept()[0] as conn:
                            conn.settimeout(3)
                            self.assertIn(b'CONNECT example.com:443',recv_until(conn))
                            conn.sendall(b'HTTP/1.1 200 Connection established\r\n\r\n')
                            context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                            context.load_cert_chain(str(cert),str(key))
                            with context.wrap_socket(conn,server_side=True) as secured:
                                self.assertIn(b'GET / HTTP/1.1',recv_until(secured))
                                secured.sendall(GOOD_REPLY)
                    except Exception as exc:
                        errors.append(exc)
                thread=threading.Thread(target=serve,daemon=True)
                thread.start()
                orig=ssl.create_default_context
                with patch.object(m.ssl,'create_default_context',side_effect=lambda: orig(cafile=str(cert))):
                    status,latency=m.check_proxy({'protocol':'https','ip':'127.0.0.1','port':port},timeout=3)
                thread.join(4)
                self.assertFalse(errors,errors)
                self.assertEqual(status,'Online')
                self.assertIsInstance(latency,int)
