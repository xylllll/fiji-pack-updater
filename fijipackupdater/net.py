"""网络层：带超时的 DNS、阿里/腾讯 DoH 兜底、HTTP(S) 请求与镜像探测。

设计目标（针对中国大陆访问 imagej.net 的场景）：
- 系统 DNS 在高并发时容易整体超时，因此解析失败会自动走 DoH（阿里 223.5.5.5 等）；
- DoH 返回 IP 后仍然用正确的 SNI 建立 TLS，从而通过 HTTPS 证书校验；
- 支持 HTTPS_PROXY（Clash 等本地代理），代理失败时回退直连。
"""

from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Optional

from . import __version__, config

log = logging.getLogger(__name__)

USER_AGENT = f"FijiPackUpdater/{__version__} (Windows; +{config.APP_URL})"
DNS_TTL = 30 * 60
SSL_CONTEXT: Optional[ssl.SSLContext] = None
_SSL_LOCK = threading.Lock()

_dns_memory: dict[str, tuple[float, list[str]]] = {}
_dns_lock = threading.Lock()
_dns_loaded = False
_doh_lock = threading.Lock()
_doh_block_until = 0.0


class NetworkError(Exception):
    """网络层可读错误。"""


# --------------------------------------------------------------------------
# 代理
# --------------------------------------------------------------------------

@dataclass
class ProxyConfig:
    host: str
    port: int
    auth_header: Optional[str] = None


_proxy_lock = threading.Lock()
_proxy_cache: object = False  # False = 尚未解析；None = 无代理


def get_proxy() -> Optional[ProxyConfig]:
    global _proxy_cache
    with _proxy_lock:
        if _proxy_cache is not False:
            return _proxy_cache  # type: ignore[return-value]
    value = None
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"):
        raw = os.environ.get(name)
        if raw:
            value = raw.strip()
            break
    result: Optional[ProxyConfig] = None
    if value:
        try:
            parsed = urllib.parse.urlparse(value if "://" in value else "http://" + value)
            if parsed.scheme.lower() in ("http", "https") and parsed.hostname:
                auth = None
                if parsed.username:
                    token = f"{urllib.parse.unquote(parsed.username)}:{urllib.parse.unquote(parsed.password or '')}"
                    auth = "Basic " + base64.b64encode(token.encode("utf-8")).decode("ascii")
                result = ProxyConfig(parsed.hostname, parsed.port or 8080, auth)
            else:
                log.warning("暂不支持该代理协议：%s（将尝试直连）", parsed.scheme)
        except ValueError:
            log.warning("代理地址无法解析：%s", value)
    with _proxy_lock:
        _proxy_cache = result
    return result


def bypass_proxy(host: str) -> bool:
    raw = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    if not raw:
        return False
    host = host.lower()
    for item in raw.split(","):
        item = item.strip().lower()
        if not item:
            continue
        if item == "*":
            return True
        if item.startswith("."):
            if host.endswith(item) or host == item[1:]:
                return True
        elif host == item or host.endswith("." + item):
            return True
    return False


def _proxy_for(host: str) -> Optional[ProxyConfig]:
    if host in ("localhost", "127.0.0.1", "::1") or bypass_proxy(host):
        return None
    return get_proxy()


# --------------------------------------------------------------------------
# TLS / 连接
# --------------------------------------------------------------------------

def ssl_context() -> ssl.SSLContext:
    global SSL_CONTEXT
    with _SSL_LOCK:
        if SSL_CONTEXT is None:
            SSL_CONTEXT = ssl.create_default_context()
        return SSL_CONTEXT


def _connect_via_proxy(proxy: ProxyConfig, host: str, port: int, timeout: float) -> socket.socket:
    last_error: Optional[Exception] = None
    addresses: list[str] = []
    try:
        addresses = [proxy.host]
        sock = socket.create_connection((proxy.host, proxy.port), timeout=timeout)
    except OSError as exc:
        last_error = exc
        try:
            addresses = resolve(proxy.host, timeout=min(timeout, 8), allow_doh=True)
        except Exception as dns_exc:
            raise NetworkError(f"无法连接代理 {proxy.host}:{proxy.port}：{dns_exc}") from exc
        sock = None
        for ip in addresses:
            try:
                sock = socket.create_connection((ip, proxy.port), timeout=timeout)
                break
            except OSError as exc2:
                last_error = exc2
        if sock is None:
            raise NetworkError(f"无法连接代理 {proxy.host}:{proxy.port}：{last_error}") from last_error

    try:
        lines = [f"CONNECT {host}:{port} HTTP/1.1", f"Host: {host}:{port}", "Proxy-Connection: keep-alive"]
        if proxy.auth_header:
            lines.append(f"Proxy-Authorization: {proxy.auth_header}")
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
        buf = b""
        sock.settimeout(timeout)
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise NetworkError("代理在 CONNECT 阶段关闭了连接")
            buf += chunk
            if len(buf) > 65536:
                raise NetworkError("代理响应异常（头部过长）")
        first = buf.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        if " 200 " not in first and not first.endswith(" 200"):
            raise NetworkError(f"代理拒绝 CONNECT：{first}")
        return sock
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


class ResolvedHTTPSConnection(http.client.HTTPSConnection):
    """直接连接指定 IP，但仍用主机名做 SNI 与证书校验。"""

    def __init__(self, host: str, ip: Optional[str], port: int = 443, timeout: float = 30,
                 context: Optional[ssl.SSLContext] = None, proxy: Optional[ProxyConfig] = None):
        super().__init__(host, port, timeout=timeout, context=context)
        self._ip = ip
        self._proxy = proxy

    def connect(self) -> None:
        if self._proxy is not None:
            sock = _connect_via_proxy(self._proxy, self.host, self.port, self.timeout or 30)
        else:
            if not self._ip:
                raise NetworkError(f"没有可用于 {self.host} 的 IP 地址")
            sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class ResolvedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, ip: Optional[str], port: int = 80, timeout: float = 30):
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self) -> None:
        if not self._ip:
            raise NetworkError(f"没有可用于 {self.host} 的 IP 地址")
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


# --------------------------------------------------------------------------
# DNS 与 DoH
# --------------------------------------------------------------------------

def _dns_file() -> Path:
    return config.cache_dir() / "dns.json"


def _load_dns_cache() -> None:
    global _dns_loaded
    if _dns_loaded:
        return
    _dns_loaded = True
    try:
        raw = json.loads(_dns_file().read_text(encoding="utf-8"))
        for host, item in raw.items():
            if isinstance(item, dict):
                ips = item.get("ips") or []
                ts = float(item.get("ts") or 0)
                if ips:
                    # 过期 IP 也保留，DNS 完全失效时可作为最后手段
                    _dns_memory[host] = (ts, list(ips))
    except Exception:
        pass


def _save_dns_cache() -> None:
    try:
        config.cache_dir().mkdir(parents=True, exist_ok=True)
        data = {host: {"ips": ips, "ts": ts} for host, (ts, ips) in _dns_memory.items()}
        tmp = _dns_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, _dns_file())
    except OSError:
        pass


def _system_resolve(host: str, timeout: float) -> list[str]:
    """socket.getaddrinfo 没有超时参数，用守护线程包一层。"""
    result: dict = {}

    def work() -> None:
        try:
            infos = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
            result["ips"] = list(dict.fromkeys(info[4][0] for info in infos))
        except Exception as exc:  # noqa: BLE001
            result["error"] = exc

    thread = threading.Thread(target=work, name=f"dns-{host}", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise TimeoutError("系统 DNS 超时")
    if "error" in result:
        raise result["error"]
    return result.get("ips", [])


DOH_ENDPOINTS = [
    # (SNI 主机名, 直连 IP, 路径前缀)
    ("dns.alidns.com", "223.5.5.5", "/resolve"),
    ("dns.alidns.com", "223.6.6.6", "/resolve"),
    ("doh.pub", "119.29.29.29", "/dns-query"),
    ("doh.pub", "1.12.12.12", "/dns-query"),
    ("dns.google", "8.8.8.8", "/resolve"),
    ("cloudflare-dns.com", "1.1.1.1", "/dns-query"),
]


def _doh_query(host: str, timeout: float = 8) -> list[str]:
    global _doh_block_until
    now = time.time()
    if now < _doh_block_until:
        raise NetworkError("DoH 最近失败，暂时跳过")
    name = urllib.parse.quote(host, safe="")
    last_error: Optional[Exception] = None
    for sni_host, ip, path in DOH_ENDPOINTS:
        conn = ResolvedHTTPSConnection(sni_host, ip, 443, timeout=timeout, context=ssl_context())
        try:
            conn.request("GET", f"{path}?name={name}&type=A", headers={
                "Host": sni_host,
                "User-Agent": USER_AGENT,
                "Accept": "application/dns-json",
                "Connection": "close",
            })
            resp = conn.getresponse()
            body = resp.read(65536)
            if resp.status != 200:
                raise NetworkError(f"HTTP {resp.status}")
            data = json.loads(body.decode("utf-8", "replace"))
            answers = data.get("Answer") or []
            ips = []
            for answer in answers:
                if int(answer.get("type", 0)) == 1:
                    value = str(answer.get("data", "")).strip()
                    if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", value):
                        ips.append(value)
            if ips:
                _doh_block_until = 0.0
                log.info("DoH（%s）解析 %s -> %s", sni_host, host, ", ".join(ips))
                return list(dict.fromkeys(ips))
            last_error = NetworkError(f"{sni_host} 无 A 记录")
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        finally:
            try:
                conn.close()
            except Exception:
                pass
    _doh_block_until = time.time() + 60
    raise NetworkError(f"DoH 解析 {host} 失败：{last_error}")


def resolve(host: str, timeout: float = 6, allow_doh: bool = True,
            prefer_doh: bool = False) -> list[str]:
    """解析主机名；系统 DNS 失败或 prefer_doh 时使用 DoH。"""
    try:
        ipaddress.ip_address(host)
        return [host]
    except ValueError:
        pass
    _load_dns_cache()
    now = time.time()
    with _dns_lock:
        cached = _dns_memory.get(host)
    if cached and now - cached[0] < DNS_TTL and not prefer_doh:
        return list(cached[1])
    stale_ips = list(cached[1]) if cached else []

    ips: list[str] = []
    error: Optional[Exception] = None
    if not prefer_doh:
        try:
            ips = _system_resolve(host, timeout)
        except Exception as exc:  # noqa: BLE001
            error = exc
    if not ips and allow_doh:
        try:
            with _doh_lock:
                ips = _doh_query(host, timeout=min(max(timeout, 4), 6))
        except Exception as exc:  # noqa: BLE001
            error = exc
    if not ips and stale_ips:
        log.warning("DNS 解析 %s 失败，改用上次缓存的 IP：%s", host, ", ".join(stale_ips))
        return stale_ips
    if not ips:
        raise NetworkError(f"无法解析 {host}（系统 DNS 与 DoH 均失败）：{error}")

    with _dns_lock:
        _dns_memory[host] = (now, list(ips))
    _save_dns_cache()
    return list(ips)


# --------------------------------------------------------------------------
# HTTP 客户端
# --------------------------------------------------------------------------

@dataclass
class MirrorMeta:
    base: str
    url: str
    size: Optional[int] = None
    last_modified: Optional[datetime] = None
    etag: Optional[str] = None
    accept_ranges: bool = False
    sha512: Optional[str] = None
    checksum_error: Optional[str] = None
    error: Optional[str] = None
    status: Optional[int] = None

    @property
    def ok(self) -> bool:
        return self.error is None and bool(self.size)


@dataclass
class ProbeResult:
    base: str
    ok: bool = False
    bps: float = 0.0
    bytes_read: int = 0
    elapsed: float = 0.0
    latency: Optional[float] = None
    status: Optional[int] = None
    error: Optional[str] = None


class HttpClient:
    def __init__(self, timeout: float = 25):
        self.timeout = timeout

    def open(self, url: str, method: str = "GET", headers: Optional[dict] = None,
             timeout: Optional[float] = None, max_redirects: int = 6):
        """返回 (connection, response, final_url)，调用方负责关闭 connection。"""
        current = url
        for _ in range(max_redirects + 1):
            parsed = urllib.parse.urlparse(current)
            scheme = parsed.scheme.lower()
            if scheme not in ("https", "http"):
                raise NetworkError(f"不支持的协议：{scheme}")
            host = parsed.hostname
            if not host:
                raise NetworkError(f"无效地址：{current}")
            port = parsed.port or (443 if scheme == "https" else 80)
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query

            req_headers = {
                "User-Agent": USER_AGENT,
                "Accept": "*/*",
                "Accept-Encoding": "identity",
                "Connection": "close",
            }
            if headers:
                req_headers.update(headers)

            proxy = _proxy_for(host) if scheme == "https" else None
            ips: list[Optional[str]] = [None] if proxy else list(resolve(host, timeout=min(timeout or 20, 10)))
            last_error: Optional[Exception] = None
            while True:
                for ip in ips:
                    conn: Optional[http.client.HTTPConnection] = None
                    try:
                        if scheme == "https":
                            conn = ResolvedHTTPSConnection(host, ip, port, timeout=timeout or self.timeout,
                                                           context=ssl_context(), proxy=proxy)
                        else:
                            conn = ResolvedHTTPConnection(host, ip, port, timeout=timeout or self.timeout)
                        conn.request(method, path, headers=req_headers)
                        resp = conn.getresponse()
                        if resp.status in (301, 302, 303, 307, 308):
                            location = resp.getheader("Location")
                            try:
                                resp.read(65536)
                            except Exception:
                                pass
                            conn.close()
                            if not location:
                                raise NetworkError(f"重定向缺少 Location：{current}")
                            current = urllib.parse.urljoin(current, location)
                            break
                        return conn, resp, current
                    except Exception as exc:  # noqa: BLE001
                        last_error = exc
                        if conn is not None:
                            try:
                                conn.close()
                            except Exception:
                                pass
                        log.debug("连接 %s (%s) 失败：%s", host, ip, exc)
                else:
                    # 所有 IP 都失败：清掉缓存，让下一次重试重新解析
                    with _dns_lock:
                        _dns_memory.pop(host, None)
                    raise NetworkError(f"连接 {host} 失败：{last_error}") from last_error
                # 跳出 for 表示发生了重定向
                break
        raise NetworkError(f"重定向次数过多：{url}")

    def fetch_bytes(self, url: str, max_size: int = 1024 * 1024,
                    timeout: Optional[float] = None, headers: Optional[dict] = None):
        conn, resp, final_url = self.open(url, headers=headers, timeout=timeout)
        try:
            status = resp.status
            response_headers = {k.lower(): v for k, v in resp.getheaders()}
            body = resp.read(max_size + 1)
            if len(body) > max_size:
                raise NetworkError(f"响应过大（>{max_size} 字节）：{url}")
            return status, response_headers, body, final_url
        finally:
            conn.close()


def parse_sha512(text: str) -> Optional[str]:
    match = re.search(r"(?<![0-9a-fA-F])([0-9a-fA-F]{128})(?![0-9a-fA-F])", text)
    return match.group(1).lower() if match else None


def parse_last_modified(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_content_range(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    match = re.search(r"bytes\s+\d+-\d+/(\d+|\*)", value)
    if not match or match.group(1) == "*":
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def fetch_mirror_meta(base: str, filename: str, client: Optional[HttpClient] = None,
                      timeout: float = 25) -> MirrorMeta:
    """读取某个镜像上 latest zip 的大小、时间与 SHA-512。失败也返回对象（error 字段）。"""
    base = base.rstrip("/")
    url = f"{base}/{urllib.parse.quote(filename)}"
    meta = MirrorMeta(base=base, url=url)
    client = client or HttpClient(timeout)
    try:
        size = None
        last_modified = None
        etag = None
        accept_ranges = False
        status = None
        try:
            conn, resp, _ = client.open(url, method="HEAD", timeout=timeout)
            try:
                status = resp.status
                if status < 400:
                    headers = {k.lower(): v for k, v in resp.getheaders()}
                    try:
                        size = int(headers.get("content-length", ""))
                    except ValueError:
                        size = None
                    last_modified = parse_last_modified(headers.get("last-modified"))
                    etag = headers.get("etag")
                    accept_ranges = headers.get("accept-ranges", "").lower() == "bytes"
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            log.debug("HEAD %s 失败，改用 Range GET：%s", url, exc)

        if not size:
            conn, resp, _ = client.open(url, timeout=timeout,
                                        headers={"Range": "bytes=0-0"})
            try:
                status = resp.status
                headers = {k.lower(): v for k, v in resp.getheaders()}
                size = _parse_content_range(headers.get("content-range"))
                if size is None:
                    try:
                        size = int(headers.get("content-length", ""))
                    except ValueError:
                        size = None
                last_modified = last_modified or parse_last_modified(headers.get("last-modified"))
                etag = etag or headers.get("etag")
                accept_ranges = accept_ranges or headers.get("accept-ranges", "").lower() == "bytes"
            finally:
                conn.close()

        meta.status = status
        meta.size = size
        meta.last_modified = last_modified
        meta.etag = etag
        meta.accept_ranges = accept_ranges
        if not size:
            raise NetworkError(f"服务器没有返回文件大小（HTTP {status}）")

        try:
            c_status, _, body, _ = client.fetch_bytes(url + ".sha512", max_size=4096, timeout=timeout)
            if c_status == 200:
                meta.sha512 = parse_sha512(body.decode("utf-8", "replace"))
                if not meta.sha512:
                    meta.checksum_error = "校验文件中没有 SHA-512"
            else:
                meta.checksum_error = f"HTTP {c_status}"
        except Exception as exc:  # noqa: BLE001
            meta.checksum_error = str(exc)
    except Exception as exc:  # noqa: BLE001
        meta.error = str(exc)
        log.warning("读取镜像信息失败 %s：%s", base, exc)
    return meta


def probe_mirror(base: str, filename: str, seconds: float = 6.0,
                 client: Optional[HttpClient] = None,
                 max_bytes: int = 4 * 1024 * 1024) -> ProbeResult:
    """用 Range 请求下载几秒，估算单连接速度。"""
    base = base.rstrip("/")
    url = f"{base}/{urllib.parse.quote(filename)}"
    result = ProbeResult(base=base)
    client = client or HttpClient(seconds + 8)
    start = time.monotonic()
    conn = None
    try:
        conn, resp, _ = client.open(url, timeout=seconds + 8,
                                    headers={"Range": f"bytes=0-{max_bytes - 1}"})
        result.status = resp.status
        result.latency = time.monotonic() - start
        if resp.status not in (200, 206):
            raise NetworkError(f"HTTP {resp.status}")
        read = 0
        while True:
            elapsed = time.monotonic() - start
            if elapsed >= seconds or read >= max_bytes:
                break
            block = resp.read(65536)
            if not block:
                break
            read += len(block)
        elapsed = max(time.monotonic() - start, 0.001)
        result.bytes_read = read
        result.elapsed = elapsed
        result.bps = read / elapsed
        result.ok = read > 0
        if not result.ok:
            result.error = "没有收到数据"
    except Exception as exc:  # noqa: BLE001
        result.error = str(exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return result
