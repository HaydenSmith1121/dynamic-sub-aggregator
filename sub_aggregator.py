#!/usr/bin/env python3
"""Dynamic subscription aggregator for 3X-UI and external subscriptions."""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable

try:
    import yaml
except Exception:  # pragma: no cover - deployment installs PyYAML
    yaml = None


SHARE_LINK_RE = re.compile(r"(?im)\b(vless|vmess|trojan|ss|hysteria2|tuic)://[^\s]+")


@dataclass
class UserInfo:
    upload: int = 0
    download: int = 0
    total: int = 0
    expire: int = 0

    @classmethod
    def parse(cls, value: str | None) -> "UserInfo":
        if not value:
            return cls()
        fields: dict[str, int] = {}
        for part in value.split(";"):
            if "=" not in part:
                continue
            key, raw = part.split("=", 1)
            key = key.strip().lower()
            raw = raw.strip()
            try:
                fields[key] = int(float(raw))
            except ValueError:
                continue
        return cls(
            upload=max(0, fields.get("upload", 0)),
            download=max(0, fields.get("download", 0)),
            total=max(0, fields.get("total", 0)),
            expire=normalize_timestamp(fields.get("expire", 0)),
        )

    @classmethod
    def from_config(cls, config: dict[str, Any] | None) -> "UserInfo":
        if not config:
            return cls()
        total = int(config.get("total", 0) or 0)
        if not total and config.get("total_gb") is not None:
            total = int(float(config["total_gb"]) * 1024 * 1024 * 1024)
        expire = config.get("expire", 0) or config.get("expire_at", 0)
        return cls(
            upload=int(config.get("upload", 0) or 0),
            download=int(config.get("download", 0) or 0),
            total=total,
            expire=normalize_timestamp(expire),
        )

    @classmethod
    def merge(cls, infos: Iterable["UserInfo"]) -> "UserInfo":
        items = [info for info in infos if info is not None]
        expires = [info.expire for info in items if info.expire > 0]
        return cls(
            upload=sum(max(0, info.upload) for info in items),
            download=sum(max(0, info.download) for info in items),
            total=sum(max(0, info.total) for info in items),
            expire=min(expires) if expires else 0,
        )

    def to_header(self) -> str:
        return f"upload={self.upload}; download={self.download}; total={self.total}; expire={self.expire}"


@dataclass
class FetchResult:
    body: str
    headers: dict[str, str] = field(default_factory=dict)

    def header(self, name: str) -> str | None:
        wanted = name.lower()
        for key, value in self.headers.items():
            if key.lower() == wanted:
                return value
        return None


@dataclass
class Response:
    status: int
    body: str
    headers: dict[str, str] = field(default_factory=dict)


class UrlFetcher:
    def fetch(self, url: str) -> FetchResult:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": "sub-aggregator/1.0",
                "Accept": "*/*",
            },
        )
        with urllib.request.urlopen(request, timeout=20) as resp:
            charset = resp.headers.get_content_charset() or "utf-8"
            body = resp.read().decode(charset, errors="replace")
            return FetchResult(body=body, headers=dict(resp.headers.items()))


class StaticFetcher:
    def __init__(self, results: dict[str, FetchResult]):
        self.results = results

    def fetch(self, url: str) -> FetchResult:
        if url not in self.results:
            raise KeyError(url)
        return self.results[url]


def normalize_timestamp(value: Any) -> int:
    if value in (None, "", 0, "0"):
        return 0
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return 0
        if re.fullmatch(r"\d+(\.\d+)?", value):
            number = int(float(value))
        else:
            try:
                parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
                return int(parsed.timestamp())
            except ValueError:
                try:
                    parsed_date = dt.datetime.strptime(value, "%Y-%m-%d")
                    parsed_date = parsed_date.replace(hour=23, minute=59, second=59)
                    return int(parsed_date.timestamp())
                except ValueError:
                    return 0
    else:
        number = int(value)
    if number > 10_000_000_000:
        number //= 1000
    return max(0, number)


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "select 1 from sqlite_master where type='table' and name=?",
        (table,),
    ).fetchone()
    return row is not None


def table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"pragma table_info({quote_ident(table)})")]


def quote_ident(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def first_existing(columns: Iterable[str], candidates: Iterable[str]) -> str | None:
    lower_map = {column.lower(): column for column in columns}
    for candidate in candidates:
        found = lower_map.get(candidate.lower())
        if found:
            return found
    return None


def read_xui_userinfo(db_path: str, client_emails: list[str]) -> UserInfo:
    if not db_path or not client_emails or not Path(db_path).exists():
        return UserInfo()
    emails = {email for email in client_emails if email}
    if not emails:
        return UserInfo()

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        traffic_by_email = read_client_traffic_table(conn, emails)
        limits_by_email = read_inbound_client_limits(conn, emails)
    finally:
        conn.close()

    infos = []
    for email in emails:
        traffic = traffic_by_email.get(email, UserInfo())
        limits = limits_by_email.get(email, UserInfo())
        infos.append(
            UserInfo(
                upload=traffic.upload,
                download=traffic.download,
                total=traffic.total or limits.total,
                expire=traffic.expire or limits.expire,
            )
        )
    return UserInfo.merge(infos)


def read_client_traffic_table(conn: sqlite3.Connection, emails: set[str]) -> dict[str, UserInfo]:
    if not table_exists(conn, "client_traffics"):
        return {}
    columns = table_columns(conn, "client_traffics")
    email_col = first_existing(columns, ["email"])
    if not email_col:
        return {}
    up_col = first_existing(columns, ["up", "upload"])
    down_col = first_existing(columns, ["down", "download"])
    total_col = first_existing(columns, ["total", "total_gb", "totalGB"])
    expiry_col = first_existing(columns, ["expiry_time", "expiryTime", "expire", "expiry"])
    selected = [email_col]
    for column in [up_col, down_col, total_col, expiry_col]:
        if column and column not in selected:
            selected.append(column)
    sql = f"select {', '.join(quote_ident(c) for c in selected)} from client_traffics"
    result: dict[str, UserInfo] = {}
    for row in conn.execute(sql):
        email = str(row[email_col] or "")
        if email not in emails:
            continue
        current = result.get(email, UserInfo())
        result[email] = UserInfo(
            upload=current.upload + int(row[up_col] or 0) if up_col else current.upload,
            download=current.download + int(row[down_col] or 0) if down_col else current.download,
            total=int(row[total_col] or current.total or 0) if total_col else current.total,
            expire=normalize_timestamp(row[expiry_col]) if expiry_col and row[expiry_col] else current.expire,
        )
    return result


def read_inbound_client_limits(conn: sqlite3.Connection, emails: set[str]) -> dict[str, UserInfo]:
    if not table_exists(conn, "inbounds"):
        return {}
    columns = table_columns(conn, "inbounds")
    json_columns = [column for column in columns if column.lower() in {"settings", "client_stats"}]
    if not json_columns:
        return {}
    selected = ", ".join(quote_ident(column) for column in json_columns)
    result: dict[str, UserInfo] = {}
    for row in conn.execute(f"select {selected} from inbounds"):
        for column in json_columns:
            raw = row[column]
            if not raw:
                continue
            try:
                payload = json.loads(raw)
            except Exception:
                continue
            for client in iter_clients_from_payload(payload):
                email = str(client.get("email") or "")
                if email not in emails:
                    continue
                result[email] = UserInfo(
                    total=int(client.get("totalGB") or client.get("total") or 0),
                    expire=normalize_timestamp(client.get("expiryTime") or client.get("expiry_time") or 0),
                )
    return result


def iter_clients_from_payload(payload: Any) -> Iterable[dict[str, Any]]:
    if isinstance(payload, dict):
        clients = payload.get("clients")
        if isinstance(clients, list):
            for client in clients:
                if isinstance(client, dict):
                    yield client
        for value in payload.values():
            if isinstance(value, (dict, list)):
                yield from iter_clients_from_payload(value)
    elif isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                yield from iter_clients_from_payload(item)


def maybe_decode_base64(text: str) -> str:
    compact = "".join(text.strip().split())
    if not compact or re.search(r"://|proxies\s*:", text, re.I):
        return text
    try:
        padded = compact + "=" * (-len(compact) % 4)
        decoded = base64.b64decode(padded, validate=False).decode("utf-8", errors="replace")
    except Exception:
        return text
    if re.search(r"://|proxies\s*:", decoded, re.I):
        return decoded
    return text


def extract_share_links(text: str) -> list[str]:
    decoded = maybe_decode_base64(text)
    return [match.group(0).strip() for match in SHARE_LINK_RE.finditer(decoded)]


def extract_clash_proxies(text: str) -> list[dict[str, Any]]:
    decoded = maybe_decode_base64(text)
    if yaml is None or "proxies" not in decoded:
        return []
    try:
        payload = yaml.safe_load(decoded)
    except Exception:
        return []
    if not isinstance(payload, dict) or not isinstance(payload.get("proxies"), list):
        return []
    return [proxy for proxy in payload["proxies"] if isinstance(proxy, dict) and proxy.get("name")]


def vless_to_clash_proxy(link: str) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(link)
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    name = urllib.parse.unquote(parsed.fragment) or parsed.hostname or "vless"
    network = first_query(query, ["type", "network"]) or "tcp"
    security = (first_query(query, ["security"]) or "").lower()
    proxy: dict[str, Any] = {
        "name": name,
        "type": "vless",
        "server": parsed.hostname or "",
        "port": parsed.port or 443,
        "uuid": urllib.parse.unquote(parsed.username or ""),
        "network": network,
        "udp": True,
    }
    if security and security != "none":
        proxy["tls"] = security in {"tls", "reality"}
    sni = first_query(query, ["sni", "servername", "serverName"])
    if sni:
        proxy["servername"] = sni
    flow = first_query(query, ["flow"])
    if flow:
        proxy["flow"] = flow
    fingerprint = first_query(query, ["fp", "fingerprint", "client-fingerprint"])
    if fingerprint:
        proxy["client-fingerprint"] = fingerprint
    if truthy(first_query(query, ["allowInsecure", "skip-cert-verify"])):
        proxy["skip-cert-verify"] = True
    if security == "reality":
        reality_opts = {}
        public_key = first_query(query, ["pbk", "public-key", "publicKey"])
        short_id = first_query(query, ["sid", "short-id", "shortId"])
        if public_key:
            reality_opts["public-key"] = public_key
        if short_id:
            reality_opts["short-id"] = short_id
        if reality_opts:
            proxy["reality-opts"] = reality_opts
    if network == "ws":
        host = first_query(query, ["host"])
        path = first_query(query, ["path"]) or "/"
        ws_opts: dict[str, Any] = {"path": urllib.parse.unquote(path)}
        if host:
            ws_opts["headers"] = {"Host": host}
        proxy["ws-opts"] = ws_opts
    elif network == "grpc":
        service_name = first_query(query, ["serviceName", "service_name", "grpc-service-name"])
        if service_name:
            proxy["grpc-opts"] = {"grpc-service-name": service_name}
    return compact_dict(proxy)


def trojan_to_clash_proxy(link: str) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(link)
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    name = urllib.parse.unquote(parsed.fragment) or parsed.hostname or "trojan"
    network = first_query(query, ["type", "network"]) or "tcp"
    proxy: dict[str, Any] = {
        "name": name,
        "type": "trojan",
        "server": parsed.hostname or "",
        "port": parsed.port or 443,
        "password": urllib.parse.unquote(parsed.username or ""),
        "network": network,
        "udp": True,
        "sni": first_query(query, ["sni", "peer"]) or parsed.hostname,
    }
    if network == "ws":
        host = first_query(query, ["host"])
        path = first_query(query, ["path"]) or "/"
        ws_opts: dict[str, Any] = {"path": urllib.parse.unquote(path)}
        if host:
            ws_opts["headers"] = {"Host": host}
        proxy["ws-opts"] = ws_opts
    return compact_dict(proxy)


def vmess_to_clash_proxy(link: str) -> dict[str, Any] | None:
    raw = link.removeprefix("vmess://")
    try:
        payload = json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", errors="replace"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    proxy: dict[str, Any] = {
        "name": payload.get("ps") or payload.get("add") or "vmess",
        "type": "vmess",
        "server": payload.get("add") or "",
        "port": int(payload.get("port") or 443),
        "uuid": payload.get("id") or "",
        "alterId": int(payload.get("aid") or 0),
        "cipher": "auto",
        "network": payload.get("net") or "tcp",
        "tls": payload.get("tls") == "tls",
        "udp": True,
    }
    if payload.get("sni"):
        proxy["servername"] = payload["sni"]
    if proxy["network"] == "ws":
        ws_opts: dict[str, Any] = {"path": payload.get("path") or "/"}
        if payload.get("host"):
            ws_opts["headers"] = {"Host": payload["host"]}
        proxy["ws-opts"] = ws_opts
    return compact_dict(proxy)


def share_link_to_clash_proxy(link: str) -> dict[str, Any] | None:
    if link.startswith("vless://"):
        return vless_to_clash_proxy(link)
    if link.startswith("trojan://"):
        return trojan_to_clash_proxy(link)
    if link.startswith("vmess://"):
        return vmess_to_clash_proxy(link)
    return None


def first_query(query: dict[str, list[str]], keys: Iterable[str]) -> str | None:
    lower_map = {key.lower(): values for key, values in query.items()}
    for key in keys:
        values = lower_map.get(key.lower())
        if values:
            return values[0]
    return None


def truthy(value: str | None) -> bool:
    return str(value or "").lower() in {"1", "true", "yes"}


def compact_dict(value: dict[str, Any]) -> dict[str, Any]:
    return {key: item for key, item in value.items() if item not in (None, "", [], {})}


def build_profile_response(
    config: dict[str, Any],
    token: str,
    output_format: str,
    fetcher: UrlFetcher | StaticFetcher,
) -> Response:
    profile = (config.get("profiles") or {}).get(token)
    if not isinstance(profile, dict):
        return Response(404, "profile not found\n", {"Content-Type": "text/plain; charset=utf-8"})

    build = collect_profile(profile, fetcher)
    userinfo = UserInfo.merge(build["userinfo"])
    headers = {
        "Subscription-Userinfo": userinfo.to_header(),
        "Profile-Update-Interval": str(profile.get("update_interval", config.get("default_update_interval", 12))),
        "Cache-Control": "no-store",
    }
    if output_format == "clash":
        headers["Content-Type"] = "text/yaml; charset=utf-8"
        body = render_clash(build["proxies"], profile)
    elif output_format == "base64":
        headers["Content-Type"] = "text/plain; charset=utf-8"
        joined = "\n".join(build["links"]) + "\n"
        body = base64.b64encode(joined.encode()).decode() + "\n"
    elif output_format == "raw":
        headers["Content-Type"] = "text/plain; charset=utf-8"
        body = "\n".join(build["links"]) + "\n"
    else:
        return Response(404, "unknown format\n", {"Content-Type": "text/plain; charset=utf-8"})
    return Response(200, body, headers)


def collect_profile(profile: dict[str, Any], fetcher: UrlFetcher | StaticFetcher) -> dict[str, Any]:
    links: list[str] = []
    proxies: list[dict[str, Any]] = []
    infos: list[UserInfo] = []

    manual_info = UserInfo.from_config(profile.get("manual_userinfo"))
    if manual_info.total or manual_info.expire or manual_info.upload or manual_info.download:
        infos.append(manual_info)

    xui = profile.get("xui") or {}
    if isinstance(xui, dict):
        info = read_xui_userinfo(str(xui.get("db_path") or ""), list(xui.get("client_emails") or []))
        if info.total or info.expire or info.upload or info.download:
            infos.append(info)

    for link in profile.get("links") or []:
        if isinstance(link, str) and "://" in link:
            links.append(link.strip())

    for source in profile.get("sources") or []:
        source_body = ""
        include_userinfo = True
        if isinstance(source, str):
            source = {"url": source}
        if not isinstance(source, dict):
            continue
        include_userinfo = bool(source.get("include_userinfo", True))
        try:
            if source.get("url"):
                fetched = fetcher.fetch(str(source["url"]))
                source_body = fetched.body
                if include_userinfo:
                    header_info = UserInfo.parse(fetched.header("Subscription-Userinfo"))
                    if header_info.total or header_info.expire or header_info.upload or header_info.download:
                        infos.append(header_info)
            elif source.get("file"):
                source_body = Path(source["file"]).read_text(encoding="utf-8")
        except Exception as exc:
            sys.stderr.write(f"source failed: {source!r}: {exc}\n")
            continue
        links.extend(extract_share_links(source_body))
        proxies.extend(extract_clash_proxies(source_body))

    for link in links:
        proxy = share_link_to_clash_proxy(link)
        if proxy:
            proxies.append(proxy)

    return {
        "links": dedupe_strings(links),
        "proxies": dedupe_proxies(proxies),
        "userinfo": infos,
    }


def dedupe_strings(values: Iterable[str]) -> list[str]:
    result = []
    seen = set()
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def dedupe_proxies(proxies: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    used_names: dict[str, int] = {}
    seen_payloads = set()
    for proxy in proxies:
        payload_key = json.dumps(proxy, sort_keys=True, ensure_ascii=False)
        if payload_key in seen_payloads:
            continue
        seen_payloads.add(payload_key)
        proxy = dict(proxy)
        base_name = str(proxy.get("name") or proxy.get("server") or "node")
        count = used_names.get(base_name, 0)
        used_names[base_name] = count + 1
        if count:
            proxy["name"] = f"{base_name}-{count + 1}"
        else:
            proxy["name"] = base_name
        result.append(proxy)
    return result


def render_clash(proxies: list[dict[str, Any]], profile: dict[str, Any]) -> str:
    group_name = str(profile.get("group_name") or "Proxy")
    proxy_names = [str(proxy["name"]) for proxy in proxies]
    group_proxies = proxy_names + ["DIRECT"]
    payload = {
        "mixed-port": int(profile.get("mixed_port", 7890)),
        "allow-lan": bool(profile.get("allow_lan", False)),
        "mode": profile.get("mode", "rule"),
        "log-level": profile.get("log_level", "info"),
        "proxies": proxies,
        "proxy-groups": [
            {
                "name": group_name,
                "type": profile.get("group_type", "select"),
                "proxies": group_proxies,
            }
        ],
        "rules": profile.get("rules") or [f"MATCH,{group_name}"],
    }
    if yaml is None:
        return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    return yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)


def load_config(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


class AggregatorHandler(BaseHTTPRequestHandler):
    config_path = "/etc/sub-aggregator/config.json"
    fetcher: UrlFetcher | StaticFetcher = UrlFetcher()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/")
        if path == "/health":
            self.write_response(Response(200, "ok\n", {"Content-Type": "text/plain; charset=utf-8"}))
            return
        match = re.fullmatch(r"/(clash|base64|raw)/([^/]+)", path)
        if not match:
            self.write_response(Response(404, "not found\n", {"Content-Type": "text/plain; charset=utf-8"}))
            return
        output_format, token = match.groups()
        try:
            config = load_config(self.config_path)
            response = build_profile_response(config, token, output_format, self.fetcher)
        except Exception as exc:
            sys.stderr.write(f"request failed: {exc}\n{traceback.format_exc()}\n")
            response = Response(500, "internal server error\n", {"Content-Type": "text/plain; charset=utf-8"})
        self.write_response(response)

    def write_response(self, response: Response) -> None:
        body = response.body.encode("utf-8")
        self.send_response(response.status)
        for key, value in response.headers.items():
            self.send_header(key, str(value))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))


def run_server(config_path: str, host: str, port: int) -> None:
    AggregatorHandler.config_path = config_path
    server = ThreadingHTTPServer((host, port), AggregatorHandler)
    sys.stderr.write(f"sub-aggregator listening on {host}:{port}\n")
    server.serve_forever()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dynamic 3X-UI subscription aggregator")
    parser.add_argument("--config", default=os.environ.get("SUB_AGG_CONFIG", "/etc/sub-aggregator/config.json"))
    parser.add_argument("--host", default=os.environ.get("SUB_AGG_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("SUB_AGG_PORT", "25888")))
    parser.add_argument("--check", action="store_true", help="load config and exit")
    args = parser.parse_args(argv)
    if args.check:
        config = load_config(args.config)
        print(json.dumps({"profiles": list((config.get("profiles") or {}).keys())}, ensure_ascii=False))
        return 0
    run_server(args.config, args.host, args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
