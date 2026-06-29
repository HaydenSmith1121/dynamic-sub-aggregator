import base64
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sub_aggregator as agg


class UserInfoTests(unittest.TestCase):
    def test_parse_and_render_userinfo_header(self):
        info = agg.UserInfo.parse("upload=10; download=20; total=100; expire=1798646400")

        self.assertEqual(info.upload, 10)
        self.assertEqual(info.download, 20)
        self.assertEqual(info.total, 100)
        self.assertEqual(info.expire, 1798646400)
        self.assertEqual(
            info.to_header(),
            "upload=10; download=20; total=100; expire=1798646400",
        )

    def test_merge_userinfo_sums_traffic_and_uses_earliest_expiry(self):
        merged = agg.UserInfo.merge(
            [
                agg.UserInfo(upload=10, download=20, total=100, expire=200),
                agg.UserInfo(upload=1, download=2, total=50, expire=100),
            ]
        )

        self.assertEqual(merged.upload, 11)
        self.assertEqual(merged.download, 22)
        self.assertEqual(merged.total, 150)
        self.assertEqual(merged.expire, 100)


class XuiDatabaseTests(unittest.TestCase):
    def test_reads_client_traffic_from_3x_ui_style_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "x-ui.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                "create table client_traffics (email text, up integer, down integer, total integer, expiry_time integer)"
            )
            conn.execute(
                "insert into client_traffics values (?, ?, ?, ?, ?)",
                ("demo@example", 1024, 2048, 10240, 1798646400000),
            )
            conn.commit()
            conn.close()

            info = agg.read_xui_userinfo(str(db_path), ["demo@example"])

        self.assertEqual(info.upload, 1024)
        self.assertEqual(info.download, 2048)
        self.assertEqual(info.total, 10240)
        self.assertEqual(info.expire, 1798646400)

    def test_reads_total_and_expiry_from_inbound_client_json_when_traffic_table_lacks_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "x-ui.db"
            settings = {
                "clients": [
                    {
                        "email": "json-client",
                        "totalGB": 5368709120,
                        "expiryTime": 1798646400000,
                    }
                ]
            }
            conn = sqlite3.connect(db_path)
            conn.execute("create table client_traffics (email text, up integer, down integer)")
            conn.execute("insert into client_traffics values (?, ?, ?)", ("json-client", 5, 7))
            conn.execute("create table inbounds (settings text)")
            conn.execute("insert into inbounds values (?)", (json.dumps(settings),))
            conn.commit()
            conn.close()

            info = agg.read_xui_userinfo(str(db_path), ["json-client"])

        self.assertEqual(info.upload, 5)
        self.assertEqual(info.download, 7)
        self.assertEqual(info.total, 5368709120)
        self.assertEqual(info.expire, 1798646400)


class SubscriptionParsingTests(unittest.TestCase):
    def test_extracts_links_from_plain_and_base64_subscription(self):
        links = "vless://uuid@example.com:443?security=tls&type=ws&host=example.com&path=%2Fws#HK-01\n"
        encoded = base64.b64encode(links.encode()).decode()

        self.assertEqual(agg.extract_share_links(links), [links.strip()])
        self.assertEqual(agg.extract_share_links(encoded), [links.strip()])

    def test_converts_vless_share_link_to_clash_proxy(self):
        link = "vless://11111111-1111-1111-1111-111111111111@example.com:443?security=tls&type=ws&host=cdn.example.com&path=%2Fws&flow=xtls-rprx-vision&sni=example.com#HK-01"

        proxy = agg.vless_to_clash_proxy(link)

        self.assertEqual(proxy["name"], "HK-01")
        self.assertEqual(proxy["type"], "vless")
        self.assertEqual(proxy["server"], "example.com")
        self.assertEqual(proxy["port"], 443)
        self.assertEqual(proxy["uuid"], "11111111-1111-1111-1111-111111111111")
        self.assertEqual(proxy["network"], "ws")
        self.assertTrue(proxy["tls"])
        self.assertEqual(proxy["servername"], "example.com")
        self.assertEqual(proxy["flow"], "xtls-rprx-vision")
        self.assertEqual(proxy["ws-opts"]["path"], "/ws")
        self.assertEqual(proxy["ws-opts"]["headers"]["Host"], "cdn.example.com")


class AggregatorTests(unittest.TestCase):
    def test_builds_profile_response_with_local_and_source_userinfo(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "x-ui.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                "create table client_traffics (email text, up integer, down integer, total integer, expiry_time integer)"
            )
            conn.execute("insert into client_traffics values (?, ?, ?, ?, ?)", ("local", 100, 200, 1000, 2000))
            conn.commit()
            conn.close()

            source_link = "vless://22222222-2222-2222-2222-222222222222/node.example:443?security=tls&type=tcp&sni=node.example#US-01"
            fetcher = agg.StaticFetcher(
                {
                    "https://source.test/sub": agg.FetchResult(
                        body=source_link,
                        headers={
                            "subscription-userinfo": "upload=1; download=2; total=50; expire=1000"
                        },
                    )
                }
            )
            config = {
                "profiles": {
                    "token123": {
                        "name": "Demo",
                        "xui": {"db_path": str(db_path), "client_emails": ["local"]},
                        "sources": [{"url": "https://source.test/sub"}],
                    }
                }
            }

            response = agg.build_profile_response(config, "token123", "clash", fetcher)

        self.assertEqual(response.status, 200)
        self.assertIn("Subscription-Userinfo", response.headers)
        self.assertEqual(
            response.headers["Subscription-Userinfo"],
            "upload=101; download=202; total=1050; expire=1000",
        )
        self.assertIn("US-01", response.body)
        self.assertIn("Proxy", response.body)

    def test_rejects_unknown_profile_token(self):
        response = agg.build_profile_response({"profiles": {}}, "missing", "clash", agg.StaticFetcher({}))

        self.assertEqual(response.status, 404)

    def test_clash_response_falls_back_when_pyyaml_is_missing(self):
        original_yaml = agg.yaml
        try:
            agg.yaml = None
            response = agg.build_profile_response(
                {
                    "profiles": {
                        "token": {
                            "links": [
                                "vless://33333333-3333-3333-3333-333333333333/example.com:443?security=tls&type=tcp&sni=example.com#US"
                            ]
                        }
                    }
                },
                "token",
                "clash",
                agg.StaticFetcher({}),
            )
        finally:
            agg.yaml = original_yaml

        self.assertEqual(response.status, 200)
        payload = json.loads(response.body)
        self.assertEqual(payload["proxies"][0]["name"], "US")
        self.assertEqual(payload["proxy-groups"][0]["name"], "Proxy")


if __name__ == "__main__":
    unittest.main()
