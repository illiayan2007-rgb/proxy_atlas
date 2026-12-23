import importlib.util
import json
import unittest

spec = importlib.util.spec_from_file_location("proxy_atlas", __file__.replace("test_proxy_atlas.py", "proxy_atlas.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class ParserTests(unittest.TestCase):
    def test_proxyscrape_metadata(self):
        row = m.record_from_json({"protocol": "http", "ip": "8.8.8.8", "port": 8080,
                                  "country_code": "US", "city": "Mountain View",
                                  "ssl": True, "latency_ms": 152.3}, "ProxyScrape")
        self.assertEqual((row["protocol"], row["country"], row["latency"]), ("https", "US", 152))
        self.assertEqual(m.url_for(row), "http://8.8.8.8:8080")

    def test_proxifly_metadata(self):
        row = m.record_from_json({"protocol": "socks5", "ip": "1.1.1.1", "port": 1080,
                                  "geolocation": {"country": "AU", "city": "Sydney"}}, "Proxifly")
        self.assertEqual((row["country"], row["city"]), ("AU", "Sydney"))
        self.assertIn("australia", m.searchable(row))

    def test_plain_list_and_invalid_lines(self):
        payload = b"8.8.8.8:80\n127.0.0.1:8080\nlocalhost:9999\n1.1.1.1:1080\n"
        rows = m.parse_payload(payload, "txt", "socks5", "Test")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["protocol"], "socks5")

    def test_json_payload(self):
        payload = json.dumps([{"protocol": "socks4", "ip": "8.8.4.4", "port": 1080}]).encode()
        self.assertEqual(len(m.parse_payload(payload, "json", "auto", "Test")), 1)

    def test_ipv6_url(self):
        row = m.make_record("http", "2606:4700:4700::1111", 8888)
        self.assertEqual(m.url_for(row), "http://[2606:4700:4700::1111]:8888")

    def test_dedup_and_country_enrichment(self):
        rows = {}
        a = m.make_record("socks5", "8.8.8.8", 1080, source="A")
        b = m.make_record("socks5", "8.8.8.8", 1080, country="US", source="B")
        m.merge_records(rows, a)
        m.merge_records(rows, b)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[a["key"]]["country"], "US")
        self.assertEqual(rows[a["key"]]["sources"], ["A", "B"])

    def test_reject_non_public_endpoints(self):
        for host in ("127.0.0.1", "10.0.0.1", "192.168.1.1", "localhost", "0.0.0.0"):
            self.assertIsNone(m.make_record("http", host, 8080))
        self.assertIsNone(m.make_record("http", "8.8.8.8", 99999))


if __name__ == "__main__":
    unittest.main()
