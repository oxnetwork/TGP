# -*- coding: utf-8 -*-
"""
Xray-based real connectivity tester for VLESS / VMess / Trojan / Shadowsocks share links.
Improved: empty fp cleanup, reality validation, xhttp/httpupgrade map, reliable process kill,
prefer XRAY_BIN=/data/xray, shorter startup, clean TCP fallback signal.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import random
import re
import shutil
import subprocess
import tempfile
from typing import Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

logger = logging.getLogger(__name__)

TEST_SOCKS_HOST = "127.0.0.1"
TEST_HTTP_URL = os.environ.get("XRAY_TEST_URL", "http://www.gstatic.com/generate_204")
XRAY_BIN_CANDIDATES = [
    os.environ.get("XRAY_BIN", ""),
    "/data/xray",
    "./xray",
    "./bin/xray",
    "/usr/local/bin/xray",
    "/usr/bin/xray",
    shutil.which("xray") or "",
]


def find_xray_binary() -> Optional[str]:
    for path in XRAY_BIN_CANDIDATES:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def xray_available() -> bool:
    return find_xray_binary() is not None


def _b64decode_padded(data: str) -> bytes:
    """Tolerant base64: urlsafe alphabet, missing padding, whitespace."""
    t = re.sub(r"\s+", "", str(data or "")).replace("-", "+").replace("_", "/")
    t += "=" * (-len(t) % 4)
    return base64.b64decode(t)


def decode_vmess_cfg(link: str):
    """vmess:// -> dict|None. Tolerates #fragment, urlsafe b64 and the common
    broken JSON from channels with empty values ("fp":, / "alpn":})."""
    try:
        raw = str(link or "")[8:].split("#")[0].split("?")[0].strip()
        text = _b64decode_padded(raw).decode("utf-8", "ignore").strip()
        try:
            cfg = json.loads(text)
        except Exception:
            repaired = re.sub(r':\s*([,}])', r':""\1', text)
            repaired = re.sub(r',\s*([}])', r'\1', repaired)
            cfg = json.loads(repaired)
        return cfg if isinstance(cfg, dict) else None
    except Exception:
        return None


_VALID_FP = {"chrome", "firefox", "safari", "ios", "android", "edge", "360", "qq",
             "random", "randomized", "chrome_psk", "chrome_psk_shuffle",
             "chrome_padding_psk_shuffle", "chrome_pq", "chrome_pq_psk", "unsafe"}


def _is_ip(host: str) -> bool:
    return bool(re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", host or "")) or ":" in (host or "")


def _tls_settings(sni, host, add, fp, alpn):
    """TLS settings valid on Xray v26: allowInsecure was removed there, so it
    is never emitted. Invalid fingerprints (which make the core refuse to
    start: 'unknown fingerprint') fall back to chrome."""
    server_name = (sni or host or "").strip()
    if not server_name and add and not _is_ip(str(add)):
        server_name = str(add)
    tls = {"fingerprint": _clean_fp(fp)}
    if server_name:
        tls["serverName"] = server_name
    if alpn:
        vals = [x.strip() for x in str(alpn).split(",") if x.strip()]
        if vals:
            tls["alpn"] = vals
    return tls


_XHTTP_EXTRA_KEYS = {
    "noSSEHeader", "xPaddingBytes", "xPaddingObfsMode", "xPaddingKey",
    "xPaddingHeader", "xPaddingPlacement", "xPaddingMethod",
    "uplinkHTTPMethod", "sessionPlacement", "sessionKey", "seqPlacement",
    "seqKey", "uplinkDataPlacement", "uplinkDataKey", "uplinkChunkSize",
    "scMaxEachPostBytes", "scMinPostsIntervalMs", "scMaxBufferedPosts",
    "scStreamUpServerSecs", "xmux",
}


def _xhttp_settings(path, host, mode, extra_raw=""):
    mode = (mode or "auto").strip().lower()
    if mode not in ("auto", "stream-one", "stream-up", "packet-up"):
        mode = "auto"
    xhs = {"path": path or "/", "mode": mode}
    if host:
        xhs["host"] = host
    extra_raw = (extra_raw or "").strip()
    if extra_raw:
        try:
            extra_obj = json.loads(extra_raw)
            if isinstance(extra_obj, dict):
                # Whitelist: unknown/invalid extra keys make Xray refuse the
                # whole config (verified with xray run -test on v26.3.27).
                for k, v in extra_obj.items():
                    if k in _XHTTP_EXTRA_KEYS and isinstance(v, (str, int, bool, dict)):
                        xhs[k] = v
        except Exception:
            pass
    return xhs


def _stream_settings(network, security, *, path="/", host="", sni="", add="",
                     fp="", alpn="", header_type="", service_name="",
                     mode="", extra="", pbk="", sid="", spx=""):
    """Build streamSettings shared by vmess/vless/trojan (v9.22).

    h2/http transport was removed from Xray v26 -> map to xhttp stream-one.
    """
    network = _norm_network(network)
    if network == "h2":
        network = "xhttp"
        mode = mode or "stream-one"
    stream = {"network": network, "security": security}
    eff_host = (host or sni or (add if add and not _is_ip(str(add)) else "") or "")
    if network == "ws":
        # Xray 26.12 deprecates headers.Host; use the independent host field.
        stream["wsSettings"] = {"path": path or "/"}
        if eff_host:
            stream["wsSettings"]["host"] = eff_host
    elif network == "grpc":
        gs = {"serviceName": service_name or path or ""}
        if eff_host:
            gs["authority"] = eff_host
        if mode == "multi":
            gs["multiMode"] = True
        stream["grpcSettings"] = gs
    elif network == "xhttp":
        stream["xhttpSettings"] = _xhttp_settings(path, eff_host, mode, extra)
    elif network == "httpupgrade":
        stream["httpupgradeSettings"] = {"path": path or "/", "host": eff_host}
    elif network == "tcp":
        ht = (header_type or "none").lower()
        if ht == "http":
            stream["tcpSettings"] = {"header": {"type": "http", "request": {
                "path": [path or "/"],
                "headers": {"Host": [eff_host]} if eff_host else {},
            }}}
        elif ht not in ("none", ""):
            stream["tcpSettings"] = {"header": {"type": ht}}
    if security == "tls":
        stream["tlsSettings"] = _tls_settings(sni, host, add, fp, alpn)
    elif security == "reality":
        stream["realitySettings"] = {
            "serverName": (sni or host or add or ""),
            "fingerprint": _clean_fp(fp),
            "publicKey": pbk,
            "shortId": sid or "",
            "spiderX": spx or "",
        }
    return stream


def _parse_qs_flat(query: str) -> dict:
    qs = parse_qs(query, keep_blank_values=True)
    return {k: (v[0] if v else "") for k, v in qs.items()}


def _clean_fp(fp: str) -> str:
    fp = str(fp or "").strip().lower()
    # Xray refuses to start on unknown fingerprint values (verified v26.3.27).
    return fp if fp in _VALID_FP else "chrome"


_VMESS_CIPHERS = {"auto", "aes-128-gcm", "chacha20-poly1305", "none", "zero"}


def _clean_vmess_cipher(scy) -> str:
    """vmess user security is a cipher, not the transport security.

    Some channels put scy="tls" in the vmess JSON; passing that through
    makes sing-box refuse the config ('unsupported security type: tls',
    seen in the 2026-12-30 log) and Xray reject it too."""
    scy = str(scy or "").strip().lower()
    return scy if scy in _VMESS_CIPHERS else "auto"


def _norm_network(net: str) -> str:
    net = (net or "tcp").lower().strip()
    if net in ("websocket",):
        return "ws"
    if net in ("splithttp",):
        return "xhttp"
    if net in ("httpupgrade",):
        return "httpupgrade"
    if net in ("http",):
        return "tcp"
    if net in ("h2", "http2"):
        return "h2"
    # keep xhttp as-is for modern Xray cores
    return net


def share_link_to_outbound(link: str) -> Optional[dict]:
    try:
        link = (link or "").strip()
        if link.startswith("vmess://"):
            return _vmess_to_outbound(link)
        if link.startswith("vless://"):
            return _vless_to_outbound(link)
        if link.startswith("trojan://"):
            return _trojan_to_outbound(link)
        if link.startswith("ss://"):
            return _ss_to_outbound(link)
    except Exception as e:
        logger.warning("share_link_to_outbound failed: %s", e)
    return None


def _vmess_to_outbound(link: str) -> Optional[dict]:
    cfg = decode_vmess_cfg(link)
    if not cfg:
        return None
    add = cfg.get("add") or cfg.get("host")
    try:
        port = int(cfg.get("port") or 0)
    except Exception:
        return None
    uuid = str(cfg.get("id") or "").strip()
    if not add or not (0 < port <= 65535) or not uuid:
        return None
    security = str(cfg.get("tls") or "").lower()
    sec = security if security in ("tls", "reality") else "none"
    if sec == "reality" and not cfg.get("pbk"):
        return None
    try:
        aid = int(cfg.get("aid") or 0)
    except Exception:
        aid = 0
    stream = _stream_settings(
        cfg.get("net") or "tcp", sec,
        path=cfg.get("path") or "/", host=cfg.get("host") or "",
        sni=cfg.get("sni") or "", add=add, fp=cfg.get("fp"),
        alpn=cfg.get("alpn"), header_type=cfg.get("type") or "none",
        service_name=cfg.get("serviceName") or "", mode=cfg.get("mode") or "",
        extra=cfg.get("extra") or "", pbk=cfg.get("pbk") or "",
        sid=cfg.get("sid") or "", spx=cfg.get("spx") or "",
    )
    return {
        "tag": "proxy",
        "protocol": "vmess",
        # Flat settings: Xray 26.12.22 removed settings.vnext (production
        # core, 2026-12-30 log); flat form is accepted since 26.11.9.
        "settings": {
            "address": add, "port": port, "id": uuid, "alterId": aid,
            "security": _clean_vmess_cipher(cfg.get("scy")),
        },
        "streamSettings": stream,
    }

def _vless_to_outbound(link: str) -> Optional[dict]:
    u = urlparse(link)
    uuid = unquote(u.username or "")
    host = u.hostname
    port = u.port or 443
    if not uuid or not host:
        return None
    q = _parse_qs_flat(u.query)

    network = _norm_network(q.get("type") or q.get("network") or "tcp")
    security = (q.get("security") or "none").lower()
    if security not in ("none", "tls", "reality"):
        security = "none"

    if security == "reality" and not (q.get("pbk") or "").strip():
        logger.debug("reality missing pbk — skip xray test")
        return None
    stream = _stream_settings(
        network, security,
        path=q.get("path") or "/", host=q.get("host") or "",
        sni=q.get("sni") or "", add=host, fp=q.get("fp"), alpn=q.get("alpn"),
        header_type=q.get("headerType") or "none",
        service_name=q.get("serviceName") or "", mode=q.get("mode") or "",
        extra=q.get("extra") or "", pbk=(q.get("pbk") or "").strip(),
        sid=q.get("sid") or "", spx=q.get("spx") or "",
    )

    enc = (q.get("encryption") or "none").strip()
    # Post-quantum / experimental encryption values may break older cores during test
    if enc and enc.lower() not in ("none", "zero"):
        if any(x in enc.lower() for x in ("mlkem", "kyber", "x25519plus", "native")):
            enc = "none"
    settings = {"address": host, "port": int(port), "id": uuid,
                "encryption": enc or "none"}
    flow = (q.get("flow") or "").strip()
    # XTLS flow is only valid on raw TCP + TLS/Reality; channels often copy
    # flow=xtls-rprx-vision onto ws/grpc/xhttp links, which makes Xray
    # refuse the whole test config (core_config_error) even though the
    # server itself may be fine.
    if flow and network == "tcp" and security in ("tls", "reality"):
        settings["flow"] = flow

    return {
        "tag": "proxy",
        "protocol": "vless",
        "settings": settings,
        "streamSettings": stream,
    }


def _trojan_to_outbound(link: str) -> Optional[dict]:
    u = urlparse(link)
    password = unquote(u.username or "")
    host = u.hostname
    port = u.port or 443
    if not password or not host:
        return None
    q = _parse_qs_flat(u.query)
    network = _norm_network(q.get("type") or "tcp")
    security = (q.get("security") or "tls").lower()
    if security not in ("tls", "reality", "none"):
        security = "tls"
    if security == "reality" and not (q.get("pbk") or "").strip():
        return None
    stream = _stream_settings(
        network, security,
        path=q.get("path") or "/", host=q.get("host") or "",
        sni=q.get("sni") or "", add=host, fp=q.get("fp"), alpn=q.get("alpn"),
        header_type=q.get("headerType") or "none",
        service_name=q.get("serviceName") or "", mode=q.get("mode") or "",
        extra=q.get("extra") or "", pbk=(q.get("pbk") or "").strip(),
        sid=q.get("sid") or "", spx=q.get("spx") or "",
    )
    return {
        "tag": "proxy",
        "protocol": "trojan",
        "settings": {"address": host, "port": int(port), "password": password},
        "streamSettings": stream,
    }


def parse_ss_link(link: str) -> Optional[dict]:
    """Parse ss:// in all common forms; never raises.

    Forms: ss://b64(method:pass)@host:port, ss://method:pass@host:port,
    ss://b64(method:pass@host:port), and the JSON-payload form some NPVT
    sources emit (ss://b64({"add":..,"port":..,"id"/"password":..})).
    """
    try:
        raw = str(link or "")[5:].split("#")[0]
        query = ""
        if "?" in raw:
            raw, query = raw.split("?", 1)
        raw = raw.strip().rstrip("/")
        method = password = host = None
        port = 0

        def split_hostport(hp: str):
            hp = hp.strip().rstrip("/")
            if hp.startswith("["):  # IPv6
                m = re.match(r"\[([^\]]+)\]:(\d+)", hp)
                return (m.group(1), int(m.group(2))) if m else (None, 0)
            if ":" not in hp:
                return None, 0
            h, p = hp.rsplit(":", 1)
            m = re.match(r"(\d+)", p or "")
            return (h, int(m.group(1))) if h and m else (None, 0)

        if "@" in raw:
            userinfo, hostport = raw.rsplit("@", 1)
            host, port = split_hostport(hostport)
            ui = unquote(userinfo)
            if ":" in ui and not re.fullmatch(r"[A-Za-z0-9+/=_-]+", ui.split(":")[0] + "x") is None and ui.split(":")[0].islower():
                method, password = ui.split(":", 1)
            else:
                try:
                    decoded = _b64decode_padded(ui).decode("utf-8", "ignore")
                except Exception:
                    decoded = ""
                if ":" in decoded:
                    method, password = decoded.split(":", 1)
                elif ":" in ui:
                    method, password = ui.split(":", 1)
        else:
            decoded = _b64decode_padded(raw).decode("utf-8", "ignore").strip()
            if decoded.startswith("{"):
                cfg = json.loads(re.sub(r':\s*([,}])', r':""\1', decoded))
                host = cfg.get("add") or cfg.get("host") or cfg.get("server")
                port = int(cfg.get("port") or cfg.get("server_port") or 0)
                method = cfg.get("method") or cfg.get("scy") or "aes-256-gcm"
                password = cfg.get("password") or cfg.get("id") or cfg.get("pass")
            elif "@" in decoded:
                userinfo, hostport = decoded.rsplit("@", 1)
                if ":" in userinfo:
                    method, password = userinfo.split(":", 1)
                host, port = split_hostport(hostport)
        if not method or not password or not host or not (0 < int(port) <= 65535):
            return None
        return {"method": str(method).strip(), "password": str(password),
                "host": str(host).strip(), "port": int(port)}
    except Exception as e:
        logger.warning("SS parse error: %s", e)
        return None


def _ss_to_outbound(link: str) -> Optional[dict]:
    info = parse_ss_link(link)
    if not info:
        return None
    return {
        "tag": "proxy",
        "protocol": "shadowsocks",
        "settings": {
            "address": info["host"], "port": info["port"],
            "method": info["method"], "password": info["password"],
        },
    }

def build_xray_config(outbound: dict, socks_port: int) -> dict:
    return {
        "log": {"loglevel": "none"},
        "inbounds": [{
            "tag": "socks-in",
            "listen": TEST_SOCKS_HOST,
            "port": socks_port,
            "protocol": "socks",
            "settings": {"udp": False, "auth": "noauth"},
        }],
        "outbounds": [
            outbound,
            {"tag": "direct", "protocol": "freedom"},
            {"tag": "block", "protocol": "blackhole"},
        ],
        "routing": {
            "domainStrategy": "AsIs",
            "rules": [{"type": "field", "outboundTag": "proxy", "network": "tcp,udp"}],
        },
    }


async def _kill_proc(proc) -> None:
    if proc is None:
        return
    try:
        if proc.returncode is None:
            proc.kill()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except Exception:
                pass
    except Exception:
        pass


def _free_port() -> int:
    """Ask the OS for a free port (random ports collide under concurrency)."""
    import socket as _socket
    with _socket.socket() as sk:
        sk.bind((TEST_SOCKS_HOST, 0))
        return int(sk.getsockname()[1])


async def _wait_socks_ready(port: int, proc, timeout: float = 3.0) -> bool:
    """Wait until the core SOCKS inbound accepts connections.

    The old fixed 0.35s sleep raced core startup under load and produced
    intermittent false 'core fail' results (بگیر نگیر)."""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if proc is not None and proc.returncode is not None:
            return False
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(TEST_SOCKS_HOST, port), timeout=0.5)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return True
        except Exception:
            await asyncio.sleep(0.08)
    return False


async def _http_via_socks(socks_port: int, t_limit: float):
    """Returns (ok, ping_ms, reason)."""
    try:
        import aiohttp
        from aiohttp_socks import ProxyConnector
        connector = ProxyConnector.from_url(f"socks5://{TEST_SOCKS_HOST}:{socks_port}")
        start = asyncio.get_event_loop().time()
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.get(
                TEST_HTTP_URL,
                timeout=aiohttp.ClientTimeout(total=t_limit),
                allow_redirects=True,
            ) as resp:
                if resp.status in (200, 204, 301, 302, 404):
                    ping = int((asyncio.get_event_loop().time() - start) * 1000)
                    return True, max(ping, 1), "ok"
                return False, -1, f"http_{resp.status}"
    except ImportError:
        curl = shutil.which("curl")
        if not curl:
            return False, -1, "core_unavailable_no_http_client"
        start = asyncio.get_event_loop().time()
        curl_proc = await asyncio.create_subprocess_exec(
            curl, "-s", "-o", "/dev/null", "-w", "%{http_code}",
            "--socks5-hostname", f"{TEST_SOCKS_HOST}:{socks_port}",
            "--max-time", str(int(t_limit)), TEST_HTTP_URL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            stdout, _ = await asyncio.wait_for(curl_proc.communicate(), timeout=t_limit + 1)
        except asyncio.TimeoutError:
            try:
                curl_proc.kill()
            except Exception:
                pass
            return False, -1, "timeout"
        code = (stdout or b"").decode().strip()
        if code in ("200", "204", "301", "302", "404"):
            ping = int((asyncio.get_event_loop().time() - start) * 1000)
            return True, max(ping, 1), "ok"
        return False, -1, "dead"
    except asyncio.TimeoutError:
        return False, -1, "timeout"
    except Exception:
        return False, -1, "dead"


async def _run_core_test(binary, cfg: dict, cfg_name: str, timeout: float, core: str):
    """Shared core runner. Returns (ok, ping_ms, reason).

    reason distinguishes infrastructure failure (core_unavailable,
    core_config_error, core_start_timeout) from a dead config (dead/timeout),
    so callers never confuse 'test did not run' with 'config is alive'."""
    socks_port = cfg["inbounds"][0].get("port") or cfg["inbounds"][0].get("listen_port")
    tmp_dir = tempfile.mkdtemp(prefix=f"{core}_test_")
    cfg_path = os.path.join(tmp_dir, cfg_name)
    err_path = os.path.join(tmp_dir, "stderr.log")
    proc = None
    err_f = None
    try:
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        err_f = open(err_path, "wb")
        # Xray writes its log (incl. config errors) to STDOUT, sing-box to
        # stderr; capture both or the failure detail is empty (the flood of
        # 'xray core_config_error:' with nothing after the colon).
        proc = await asyncio.create_subprocess_exec(
            binary, "run", "-c", cfg_path,
            stdout=err_f, stderr=asyncio.subprocess.STDOUT)
        if not await _wait_socks_ready(int(socks_port), proc, timeout=3.0):
            if proc.returncode is not None:
                tail = ""
                try:
                    err_f.flush()
                    with open(err_path, encoding="utf-8", errors="ignore") as f:
                        lines = [ln.strip() for ln in (f.read() or "").splitlines()
                                 if ln.strip()]
                    tail = " | ".join(lines[-3:])[:500]
                except Exception:
                    pass
                ob = (cfg.get("outbounds") or [{}])[0]
                st = ob.get("streamSettings") or {}
                summary = "%s/%s/%s" % (
                    ob.get("protocol") or ob.get("type") or "?",
                    st.get("network") or (ob.get("transport") or {}).get("type") or "tcp",
                    st.get("security") or ("tls" if (ob.get("tls") or {}).get("enabled") else "none"))
                logger.warning("%s core_config_error [%s] exit=%s: %s",
                               core, summary, proc.returncode, tail or "(no output)")
                return False, -1, "core_config_error"
            return False, -1, "core_start_timeout"
        t_limit = max(3.0, min(float(timeout), 12.0))
        return await _http_via_socks(int(socks_port), t_limit)
    except Exception as e:
        logger.warning("%s core_error: %s", core, e)
        return False, -1, "core_error"
    finally:
        await _kill_proc(proc)
        try:
            if err_f:
                err_f.close()
        except Exception:
            pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


_core_version_logged = set()


def _log_core_version_once(core: str, binary: str) -> None:
    """Log the actual core version once per boot (production /data binaries
    can be much older than the version configs were validated against)."""
    if core in _core_version_logged:
        return
    _core_version_logged.add(core)
    try:
        r = subprocess.run([binary, "version"], capture_output=True,
                           text=True, timeout=5)
        first = ((r.stdout or r.stderr or "").strip().splitlines() or ["?"])[0]
        logger.info("%s core version: %s (%s)", core, first[:160], binary)
    except Exception as e:
        logger.info("%s core version: unknown (%s)", core, e)


async def test_with_xray_detailed(link: str, timeout: float = 8.0):
    """Returns (is_online, ping_ms, reason)."""
    xray_bin = find_xray_binary()
    if not xray_bin:
        return False, -1, "core_unavailable"
    _log_core_version_once("xray", xray_bin)
    outbound = share_link_to_outbound(link)
    if not outbound:
        return False, -1, "unparseable"
    cfg = build_xray_config(outbound, _free_port())
    return await _run_core_test(xray_bin, cfg, "config.json", timeout, "xray")


async def test_with_xray(link: str, timeout: float = 8.0) -> Tuple[bool, int]:
    ok, ping, _reason = await test_with_xray_detailed(link, timeout=timeout)
    return ok, ping




# ---------------------------------------------------------------------------
# Sing-box connectivity tester (alternative core)
# ---------------------------------------------------------------------------
SINGBOX_BIN_CANDIDATES = [
    os.environ.get("SINGBOX_BIN", ""),
    "/data/sing-box",
    "/data/singbox",
    "./sing-box",
    "./bin/sing-box",
    "/usr/local/bin/sing-box",
    shutil.which("sing-box") or "",
]


def find_singbox_binary() -> Optional[str]:
    for path in SINGBOX_BIN_CANDIDATES:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def singbox_available() -> bool:
    return find_singbox_binary() is not None


def _xray_outbound_to_singbox(outbound: dict) -> Optional[dict]:
    """Best-effort convert Xray-style outbound to sing-box outbound."""
    if not outbound:
        return None
    proto = (outbound.get("protocol") or "").lower()
    settings = outbound.get("settings") or {}
    stream = outbound.get("streamSettings") or {}
    network = (stream.get("network") or "tcp").lower()
    security = (stream.get("security") or "none").lower()

    server = None
    port = None
    out: dict = {"tag": "proxy"}

    # Flat settings (Xray >= 26.11.9) with nested vnext/servers fallback.
    nested = ((settings.get("vnext") or settings.get("servers") or [{}])[0])
    users = (nested.get("users") or [{}])[0]
    server = settings.get("address") or nested.get("address")
    port = settings.get("port") or nested.get("port")
    if proto == "vless":
        out.update({"type": "vless",
                    "uuid": settings.get("id") or users.get("id"),
                    "flow": settings.get("flow") or users.get("flow") or ""})
    elif proto == "vmess":
        out.update({
            "type": "vmess",
            "uuid": settings.get("id") or users.get("id"),
            "security": _clean_vmess_cipher(
                settings.get("security") or users.get("security")),
            "alter_id": int(settings.get("alterId") or users.get("alterId") or 0),
        })
    elif proto == "trojan":
        out.update({"type": "trojan",
                    "password": settings.get("password") or nested.get("password")})
    elif proto == "shadowsocks":
        out.update({
            "type": "shadowsocks",
            "method": settings.get("method") or nested.get("method"),
            "password": settings.get("password") or nested.get("password"),
        })
    else:
        return None

    if not server or not port:
        return None
    out["server"] = server
    out["server_port"] = int(port)

    # TLS / Reality
    if security == "tls":
        tls = stream.get("tlsSettings") or {}
        out["tls"] = {
            "enabled": True,
            "server_name": tls.get("serverName") or server,
            "insecure": bool(tls.get("allowInsecure")),
        }
        fp = tls.get("fingerprint") or "chrome"
        out["tls"]["utls"] = {"enabled": True, "fingerprint": fp}
        if tls.get("alpn"):
            out["tls"]["alpn"] = tls["alpn"]
    elif security == "reality":
        rs = stream.get("realitySettings") or {}
        out["tls"] = {
            "enabled": True,
            "server_name": rs.get("serverName") or server,
            "utls": {"enabled": True, "fingerprint": rs.get("fingerprint") or "chrome"},
            "reality": {
                "enabled": True,
                "public_key": rs.get("publicKey") or "",
                "short_id": rs.get("shortId") or "",
            },
        }

    # Transport
    if network == "ws":
        ws = stream.get("wsSettings") or {}
        headers = dict(ws.get("headers") or {})
        if ws.get("host") and not any(k.lower() == "host" for k in headers):
            headers["Host"] = ws["host"]
        out["transport"] = {
            "type": "ws",
            "path": ws.get("path") or "/",
            "headers": headers,
        }
    elif network == "grpc":
        gs = stream.get("grpcSettings") or {}
        out["transport"] = {"type": "grpc", "service_name": gs.get("serviceName") or ""}
    elif network in ("h2", "http"):
        out["transport"] = {"type": "http"}
    elif network in ("xhttp", "splithttp"):
        # sing-box may use httpupgrade / different naming depending on version
        xs = stream.get("xhttpSettings") or stream.get("splithttpSettings") or {}
        out["transport"] = {
            "type": "httpupgrade",
            "path": xs.get("path") or "/",
            "host": (xs.get("host") or ""),
        }
    elif network == "httpupgrade":
        hs = stream.get("httpupgradeSettings") or {}
        out["transport"] = {
            "type": "httpupgrade",
            "path": hs.get("path") or "/",
            "host": (hs.get("host") or ""),
        }

    return out


def build_singbox_config(outbound: dict, socks_port: int) -> dict:
    return {
        "log": {"level": "error"},
        "inbounds": [{
            "type": "socks",
            "tag": "socks-in",
            "listen": TEST_SOCKS_HOST,
            "listen_port": socks_port,
            "users": [],
        }],
        "outbounds": [
            outbound,
            {"type": "direct", "tag": "direct"},
            {"type": "block", "tag": "block"},
        ],
        "route": {
            "final": outbound.get("tag") or "proxy",
        },
    }


async def test_with_singbox_detailed(link: str, timeout: float = 8.0):
    """Returns (is_online, ping_ms, reason)."""
    sb = find_singbox_binary()
    if not sb:
        return False, -1, "core_unavailable"
    _log_core_version_once("singbox", sb)
    xout = share_link_to_outbound(link)
    if not xout:
        return False, -1, "unparseable"
    outbound = _xray_outbound_to_singbox(xout)
    if not outbound:
        return False, -1, "unparseable"
    cfg = build_singbox_config(outbound, _free_port())
    return await _run_core_test(sb, cfg, "config.json", timeout, "singbox")


async def test_with_singbox(link: str, timeout: float = 8.0) -> Tuple[bool, int]:
    ok, ping, _reason = await test_with_singbox_detailed(link, timeout=timeout)
    return ok, ping

async def test_with_core_detailed(link: str, timeout: float = 8.0, method: str = "auto"):
    """method: xray | singbox | auto. Returns (ok, ping_ms, reason).

    auto tries each available core once (the old code re-ran Xray a second
    time). A config is online only if a core actually carried traffic."""
    method = (method or "auto").lower().strip()
    if method == "xray":
        return await test_with_xray_detailed(link, timeout=timeout)
    if method == "singbox":
        return await test_with_singbox_detailed(link, timeout=timeout)
    reasons = []
    if xray_available():
        ok, ping, reason = await test_with_xray_detailed(link, timeout=timeout)
        if ok:
            return ok, ping, reason
        reasons.append(reason)
    if singbox_available():
        ok, ping, reason = await test_with_singbox_detailed(link, timeout=timeout)
        if ok:
            return ok, ping, reason
        reasons.append(reason)
    if not reasons:
        return False, -1, "core_unavailable"
    # Prefer the most informative reason.
    for pref in ("core_config_error", "unparseable", "timeout", "dead"):
        if pref in reasons:
            return False, -1, pref
    return False, -1, reasons[-1]


async def test_with_core(link: str, timeout: float = 8.0, method: str = "auto") -> Tuple[bool, int]:
    ok, ping, _reason = await test_with_core_detailed(link, timeout=timeout, method=method)
    return ok, ping

async def test_with_tcp(ip: str, port: int, timeout: float = 2.0) -> Tuple[bool, int]:
    if not ip or not port:
        return False, -1
    try:
        start = asyncio.get_event_loop().time()
        _, writer = await asyncio.wait_for(asyncio.open_connection(ip, int(port)), timeout=timeout)
        ping = int((asyncio.get_event_loop().time() - start) * 1000)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return True, max(ping, 1)
    except Exception:
        return False, -1


def auto_update_xray(target_path: str = None) -> dict:
    """Download latest Xray-linux-64 from GitHub releases into target_path."""
    import urllib.request
    import zipfile
    import stat

    target = target_path or os.environ.get("XRAY_BIN") or "/data/xray"
    result = {"ok": False, "path": target, "version": None, "error": None, "updated": False}
    try:
        url = None
        version = None
        try:
            req = urllib.request.Request(
                "https://api.github.com/repos/XTLS/Xray-core/releases/latest",
                headers={"User-Agent": "daily-config-bot"},
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.loads(r.read().decode())
            version = data.get("tag_name", "")
            for a in data.get("assets", []):
                if a.get("name") == "Xray-linux-64.zip":
                    url = a.get("browser_download_url")
                    break
        except Exception as e:
            logger.warning("Xray release API failed: %s", e)

        if not url:
            version = version or "v26.3.27"
            url = f"https://github.com/XTLS/Xray-core/releases/download/{version}/Xray-linux-64.zip"

        result["version"] = version
        parent = os.path.dirname(os.path.abspath(target)) or "."
        os.makedirs(parent, exist_ok=True)

        tmp_zip = tempfile.mktemp(suffix=".zip")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 daily-config-bot"})
        with urllib.request.urlopen(req, timeout=180) as r, open(tmp_zip, "wb") as f:
            f.write(r.read())

        with zipfile.ZipFile(tmp_zip) as z:
            member = next((n for n in z.namelist() if n == "xray" or n.endswith("/xray")), None)
            if not member:
                raise RuntimeError("xray binary not found in zip")
            data = z.read(member)

        tmp_bin = target + ".new"
        with open(tmp_bin, "wb") as f:
            f.write(data)
        os.chmod(tmp_bin, 0o755)
        os.replace(tmp_bin, target)
        try:
            os.remove(tmp_zip)
        except Exception:
            pass

        result["ok"] = True
        result["updated"] = True
        return result
    except Exception as e:
        result["error"] = str(e)
        return result
