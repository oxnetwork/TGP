# -*- coding: utf-8 -*-
"""Unit tests for Phoenix v9.22 parsers / outbound builders / reject path.
Run: python3 -m pytest tests/ -q   (or plain: python3 tests/test_parsers.py)
Set XRAY_BIN to also validate generated configs with `xray run -test`.
"""
import base64
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from xray_tester import (  # noqa: E402
    _xray_outbound_to_singbox, build_xray_config, decode_vmess_cfg,
    parse_ss_link, share_link_to_outbound,
)

UUID = "11111111-2222-3333-4444-555555555555"


def vmess_link(**kw):
    cfg = {"v": "2", "ps": "t", "add": "example.com", "port": "443", "id": UUID,
           "aid": "0", "scy": "auto", "net": "ws", "type": "none",
           "host": "cdn.example.com", "path": "/ws", "tls": "tls",
           "sni": "sni.example.com", "alpn": "h2,http/1.1", "fp": "chrome"}
    cfg.update(kw)
    return "vmess://" + base64.b64encode(json.dumps(cfg).encode()).decode()


def test_vmess_tls_ws_preserves_fields():
    ob = share_link_to_outbound(vmess_link())
    st = ob["streamSettings"]
    assert st["network"] == "ws" and st["security"] == "tls"
    assert st["wsSettings"]["path"] == "/ws"
    assert st["wsSettings"]["headers"]["Host"] == "cdn.example.com"
    assert st["tlsSettings"]["serverName"] == "sni.example.com"
    assert st["tlsSettings"]["alpn"] == ["h2", "http/1.1"]
    assert "allowInsecure" not in st["tlsSettings"]


def test_vmess_tcp_tls_and_bad_fp():
    ob = share_link_to_outbound(vmess_link(net="tcp", fp="not-a-fingerprint"))
    st = ob["streamSettings"]
    assert st["network"] == "tcp" and st["security"] == "tls"
    assert st["tlsSettings"]["fingerprint"] == "chrome"  # invalid fp must not kill core


def test_vmess_xhttp_and_h2():
    ob = share_link_to_outbound(vmess_link(net="xhttp", path="/xh"))
    assert ob["streamSettings"]["xhttpSettings"]["path"] == "/xh"
    assert ob["streamSettings"]["xhttpSettings"]["host"] == "cdn.example.com"
    ob2 = share_link_to_outbound(vmess_link(net="h2", path="/h2"))
    assert ob2["streamSettings"]["network"] == "xhttp"  # h2 removed in Xray v26


def test_vmess_broken_json_and_fragment_and_urlsafe():
    raw = '{"add":"example.com","port":"443","id":"%s","net":"ws","tls":"tls","fp":,"alpn":}' % UUID
    link = "vmess://" + base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=") + "#name"
    cfg = decode_vmess_cfg(link)
    assert cfg and cfg["add"] == "example.com"
    assert share_link_to_outbound(link) is not None


def test_vless_reality_and_xhttp_extra_whitelist():
    ob = share_link_to_outbound(
        f"vless://{UUID}@example.com:443?encryption=none&security=reality"
        "&sni=www.microsoft.com&fp=chrome&pbk=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        "&sid=abcd&type=tcp&flow=xtls-rprx-vision#t")
    assert ob["streamSettings"]["realitySettings"]["publicKey"]
    assert ob["settings"]["vnext"][0]["users"][0]["flow"] == "xtls-rprx-vision"
    extra = base64.urlsafe_b64encode(b"").decode()
    import urllib.parse
    ex = urllib.parse.quote(json.dumps({"xPaddingBytes": "bad", "unknownKey": 1, "noSSEHeader": True}))
    ob2 = share_link_to_outbound(
        f"vless://{UUID}@example.com:443?security=tls&sni=example.com&type=xhttp"
        f"&path=%2Fx&host=example.com&extra={ex}#t")
    xhs = ob2["streamSettings"]["xhttpSettings"]
    assert "unknownKey" not in xhs and xhs["noSSEHeader"] is True


def test_ss_all_formats_no_crash():
    b64 = base64.b64encode(b"aes-256-gcm:secret").decode().rstrip("=")
    assert parse_ss_link(f"ss://{b64}@example.com:8388#t")["port"] == 8388
    assert parse_ss_link("ss://aes-256-gcm:secret@example.com:8388#t")["method"] == "aes-256-gcm"
    whole = base64.b64encode(b"aes-256-gcm:secret@example.com:8388").decode()
    assert parse_ss_link(f"ss://{whole}#t")["host"] == "example.com"
    js = base64.b64encode(json.dumps(
        {"add": "1.2.3.4", "port": "8388", "method": "aes-256-gcm", "password": "x"}).encode()).decode()
    assert parse_ss_link(f"ss://{js}")["host"] == "1.2.3.4"
    assert parse_ss_link("ss://garbage") is None
    assert parse_ss_link("ss://@example.com:notaport") is None


def test_core_fail_is_not_forwarded():
    """The bot must not TCP-fallback a failed core test into 'online'."""
    src = open(os.path.join(os.path.dirname(__file__), "..", "bot.py"), encoding="utf-8").read()
    assert "special transport: core fail" not in src
    assert "test_with_core_detailed" in src
    assert 'logging.info(f"reject reason={reason}' in src


def test_no_hardcoded_secrets():
    import re
    root = os.path.join(os.path.dirname(__file__), "..")
    for name in os.listdir(root):
        if name.endswith(".py"):
            text = open(os.path.join(root, name), encoding="utf-8").read()
            assert not re.search(r"[0-9]{8,10}:AA[A-Za-z0-9_-]{20,}", text), name
            assert 'WEB_SECRET_PATH", "phoenix"' not in text, name


def test_xray_binary_accepts_generated_configs():
    xray = os.environ.get("XRAY_BIN") or ""
    if not xray or not os.path.isfile(xray):
        return  # skipped without a binary
    links = [
        vmess_link(), vmess_link(net="tcp"), vmess_link(net="xhttp", path="/xh"),
        vmess_link(net="grpc", path="svc"), vmess_link(net="h2", path="/h2"),
        f"vless://{UUID}@example.com:443?security=tls&sni=example.com&type=xhttp&path=%2Fx&host=example.com#t",
        f"vless://{UUID}@example.com:443?security=tls&sni=example.com&type=grpc&serviceName=svc&host=example.com#t",
        "trojan://pass@example.com:443?security=tls&sni=example.com&type=ws&host=example.com&path=%2Fws#t",
        "ss://" + base64.b64encode(b"aes-256-gcm:secret").decode().rstrip("=") + "@example.com:8388#t",
    ]
    for link in links:
        ob = share_link_to_outbound(link)
        assert ob, link[:40]
        cfg = build_xray_config(ob, 19099)
        with open("/tmp/phoenix_test_cfg.json", "w") as f:
            json.dump(cfg, f)
        r = subprocess.run([xray, "run", "-test", "-c", "/tmp/phoenix_test_cfg.json"],
                           capture_output=True, text=True)
        assert r.returncode == 0, (link[:40], r.stdout, r.stderr)


def test_vmess_scy_tls_is_not_a_cipher():
    # Channels put scy="tls" in vmess JSON; sing-box died with
    # 'unsupported security type: tls' (2026-12-30 log).
    ob = share_link_to_outbound(vmess_link(scy="tls"))
    user = ob["settings"]["vnext"][0]["users"][0]
    assert user["security"] == "auto"
    sb = _xray_outbound_to_singbox(ob)
    assert sb["security"] == "auto" and sb["tls"]["enabled"] is True
    ob2 = share_link_to_outbound(vmess_link(scy="aes-128-gcm"))
    assert ob2["settings"]["vnext"][0]["users"][0]["security"] == "aes-128-gcm"


def test_vless_flow_only_on_tcp_tls():
    ws = share_link_to_outbound(
        f"vless://{UUID}@example.com:443?security=tls&type=ws&flow=xtls-rprx-vision&path=%2Fws#t")
    assert "flow" not in ws["settings"]["vnext"][0]["users"][0]
    tcp = share_link_to_outbound(
        f"vless://{UUID}@example.com:443?security=reality&pbk=abc&type=tcp&flow=xtls-rprx-vision#t")
    assert tcp["settings"]["vnext"][0]["users"][0]["flow"] == "xtls-rprx-vision"


def test_core_error_capture_includes_stdout():
    src = open(os.path.join(os.path.dirname(__file__), "..", "xray_tester.py"),
               encoding="utf-8").read()
    assert "stdout=err_f" in src  # Xray logs config errors to stdout
    assert "core_config_error [%s] exit=%s" in src


def test_extraction_forms_covered():
    src = open(os.path.join(os.path.dirname(__file__), "..", "bot.py"),
               encoding="utf-8").read()
    # mono/code/bold = entities over plain raw_text; findall = multi-config
    assert "MessageEntityPre" in src and "MessageEntityCode" in src
    assert "_join_wrapped_links" in src
    assert "_clean_extracted_link" in src
    assert 'getattr(message, "buttons"' in src


if __name__ == "__main__":
    for name, fn in sorted(list(globals().items())):
        if name.startswith("test_") and callable(fn):
            fn()
            print("PASS", name)
    print("ALL PASS")
