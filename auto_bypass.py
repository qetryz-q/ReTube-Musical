import os, sys, json, time, socket, struct, select, selectors, shutil, tarfile, zipfile
import threading, subprocess, urllib.parse, ssl
from concurrent.futures import ThreadPoolExecutor, as_completed
import debug_logger

BYPASS_MODES = ("auto", "force_bypass", "off")

STRATEGIES = [
    ("cia_tlsrec_se", "ByeDPI Pure TLSRec (-r-5+se, Fast/No-OOB)"),
    ("cia_oob2", "ByeDPI OOB-2 + Reverse SNI (-o2 -r-5+se -a1)"),
    ("py_tlsrec_sni", "ReTube TLS-Rec + SNI Split (Built-in)"),
    ("py_mss_tlsrec", "ReTube TCP-MSS 64 + TLS-Rec (Built-in)"),
    ("py_tlsrec_1b", "ReTube 1-Byte TLS-Rec Split (Built-in)"),
    ("py_sni_micro", "ReTube 2-Byte SNI Micro-TLSRec (Built-in)"),
    ("cia_split_se", "ByeDPI SNI-End Split + Disorder (-s0+s -d1 -r-5+se)"),
    ("cia_disorder", "ByeDPI Disorder + TLSRec (-d1 -r1+s -s1+s)"),
    ("cia_oob_tls", "ByeDPI OOB + TLSRec (-o1 -r1+s -s1+s)"),
    ("cia_fake_ttl", "ByeDPI Fake TTL=6 + Disorder (-f-1 -t6 -r1+s -d1)"),
    ("cia_cascade", "ByeDPI Multi-Cascade (-s1 -o1 -Ar -f-1 -t7 -r1+s -As)"),
    ("custom_proxy", "Custom Proxy (Murglar-style HTTP/SOCKS5)"),
]

CIADPI_PRESETS = {
    "cia_tlsrec_se": ["-r-5+se"],
    "cia_oob2": ["-o2", "-r-5+se", "-a1"],
    "cia_split_se": ["-s0+s", "-d1", "-r-5+se"],
    "cia_disorder": ["-d1", "-r1+s", "-s1+s"],
    "cia_oob_tls": ["-o1", "-r1+s", "-s1+s"],
    "cia_fake_ttl": ["-f-1", "-t6", "-r1+s", "-d1"],
    "cia_cascade": ["-s1", "-o1", "-Ar", "-o1", "-At", "-f-1", "-t7", "-r1+s", "-As"],
}

PY_STRATEGIES = ("py_tlsrec_sni", "py_mss_tlsrec", "py_tlsrec_1b", "py_sni_micro")

YT_SUFFIXES = (
    "youtube.com", "youtu.be", "ytimg.com", "ggpht.com",
    "googleapis.com", "googleusercontent.com",
)
GV_SUFFIXES = ("googlevideo.com",)
OTHER_TARGET_SUFFIXES = (
    "workers.dev", "github.com", "githubusercontent.com",
    "sponsor.ajay.app", "returnyoutubedislikeapi.com", "lrclib.net",
)

DOH_ENDPOINTS = [
    ("8.8.8.8", 443, "dns.google", "/resolve"),
    ("9.9.9.9", 5053, "dns.quad9.net", "/dns-query"),
    ("1.1.1.1", 443, "cloudflare-dns.com", "/dns-query"),
]


def _classify_host(host):
    h = (host or "").lower().rstrip(".")
    if any(h == s or h.endswith("." + s) for s in GV_SUFFIXES):
        return "googlevideo"
    if any(h == s or h.endswith("." + s) for s in YT_SUFFIXES):
        return "youtube"
    if any(h == s or h.endswith("." + s) for s in OTHER_TARGET_SUFFIXES):
        return "other"
    return "direct"


def _is_bogon_ip(ip):
    return (
        not ip
        or ip.startswith("127.")
        or ip.startswith("0.")
        or ip.startswith("10.")
        or ip.startswith("192.168.")
        or ip.startswith("169.254.")
    )


def _pick_free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def _find_sni_span(hs_payload):
    try:
        if len(hs_payload) < 42 or hs_payload[0] != 0x01:
            return None
        idx = 38
        sid_len = hs_payload[idx]
        idx += 1 + sid_len
        if idx + 2 > len(hs_payload):
            return None
        cs_len = struct.unpack("!H", hs_payload[idx:idx + 2])[0]
        idx += 2 + cs_len
        if idx + 1 > len(hs_payload):
            return None
        comp_len = hs_payload[idx]
        idx += 1 + comp_len
        if idx + 2 > len(hs_payload):
            return None
        ext_len = struct.unpack("!H", hs_payload[idx:idx + 2])[0]
        idx += 2
        end_ext = min(len(hs_payload), idx + ext_len)
        while idx + 4 <= end_ext:
            etype, elen = struct.unpack("!HH", hs_payload[idx:idx + 4])
            idx += 4
            if etype == 0x0000 and idx + 5 <= end_ext:
                nlen = struct.unpack("!H", hs_payload[idx + 3:idx + 5])[0]
                s_start = idx + 5
                s_end = min(end_ext, s_start + nlen)
                if s_end > s_start:
                    return (s_start, s_end)
            idx += elen
    except Exception:
        pass
    return None


def _build_split_tls_records(data, mode="py_tlsrec_sni"):
    if len(data) < 12 or data[0] != 0x16:
        return [data]
    ver = data[1:3]
    rec_len = struct.unpack("!H", data[3:5])[0]
    if 5 + rec_len > len(data) or data[5] != 0x01:
        return [data]

    hs = data[5:5 + rec_len]
    tail = data[5 + rec_len:]
    span = _find_sni_span(hs)
    mid = ((span[0] + span[1]) // 2) if span else max(4, len(hs) // 3)

    if mode == "py_sni_micro" and span and (span[1] - span[0]) >= 4:
        parts = [hs[:2], hs[2:span[0]]]
        pos = span[0]
        while pos < span[1]:
            nxt = min(span[1], pos + 2)
            parts.append(hs[pos:nxt])
            pos = nxt
        parts.append(hs[span[1]:])
        out = [b"\x16" + ver + struct.pack("!H", len(p)) + p for p in parts if p]
        if tail:
            out.append(tail)
        return out if out else [data]

    if mode == "py_tlsrec_1b":
        parts = [hs[:1], hs[1:mid], hs[mid:]] if mid > 2 else [hs[:1], hs[1:]]
        out = [b"\x16" + ver + struct.pack("!H", len(p)) + p for p in parts if p]
        if tail:
            out.append(tail)
        return out if out else [data]

    c1 = 2
    c2 = max(c1 + 2, mid)
    if c2 >= len(hs) - 2:
        c2 = max(c1 + 1, len(hs) // 2)
    parts = [hs[:c1], hs[c1:c2], hs[c2:]]
    out = [b"\x16" + ver + struct.pack("!H", len(p)) + p for p in parts if p]
    if tail:
        out.append(tail)
    return out if out else [data]


class DoHResolver:
    def __init__(self):
        self._cache = {}
        self._lock = threading.Lock()
        self._ctx = ssl.create_default_context()
        self._ctx.check_hostname = False
        self._ctx.verify_mode = ssl.CERT_NONE

    def invalidate(self, host=None):
        with self._lock:
            if host:
                self._cache.pop((host or "").strip().lower(), None)
            else:
                self._cache.clear()

    def resolve(self, host, bypass_cache=False):
        h = (host or "").strip().lower()
        if not h:
            return []
        try:
            socket.inet_aton(h)
            return [h]
        except OSError:
            pass

        now = time.time()
        if not bypass_cache:
            with self._lock:
                hit = self._cache.get(h)
                if hit and hit[1] > now:
                    return list(hit[0])

        ips = []
        try:
            infos = socket.getaddrinfo(h, None, socket.AF_INET, socket.SOCK_STREAM)
            seen = set()
            for inf in infos:
                ip = inf[4][0]
                if ip not in seen and not _is_bogon_ip(ip):
                    seen.add(ip)
                    ips.append(ip)
        except Exception:
            pass

        if (not ips or bypass_cache) and _classify_host(h) != "direct":
            doh_ips = self._query_doh(h)
            for ip in doh_ips:
                if ip not in ips:
                    ips.append(ip)

        if ips:
            with self._lock:
                if len(self._cache) > 600:
                    self._cache.clear()
                self._cache[h] = (ips, now + 180)
        return ips

    def _query_doh(self, host):
        for ip, port, sni, path in DOH_ENDPOINTS:
            try:
                q = urllib.parse.urlencode({"name": host, "type": "A"})
                raw_sock = socket.create_connection((ip, port), timeout=1.8)
                tls_sock = self._ctx.wrap_socket(raw_sock, server_hostname=sni)
                req = (
                    f"GET {path}?{q} HTTP/1.1\r\n"
                    f"Host: {sni}\r\n"
                    f"Accept: application/dns-json\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("ascii")
                tls_sock.sendall(req)
                chunks = []
                while True:
                    b = tls_sock.recv(4096)
                    if not b:
                        break
                    chunks.append(b)
                tls_sock.close()
                raw = b"".join(chunks).decode("utf-8", errors="replace")
                body = raw.split("\r\n\r\n", 1)[1] if "\r\n\r\n" in raw else ""
                if "\r\n" in body and not body.lstrip().startswith("{"):
                    lines = body.splitlines()
                    body = "".join(ln for ln in lines if ln.strip().startswith("{"))
                data = json.loads(body)
                ans = data.get("Answer") or []
                ips = [a["data"] for a in ans if a.get("type") == 1 and a.get("data") and not _is_bogon_ip(a["data"])]
                if ips:
                    return ips
            except Exception:
                continue
        return []


def _socks5_connect_ipv4(proxy_host, proxy_port, target_ip, target_port, auth=None, timeout=5.0):
    s = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    if auth:
        s.sendall(b"\x05\x02\x00\x02")
        rep_m = _recv_exact(s, 2)
        if len(rep_m) < 2 or rep_m[0] != 0x05 or rep_m[1] not in (0x00, 0x02):
            s.close()
            raise OSError("SOCKS5 auth negotiation failed")
        if rep_m[1] == 0x02:
            u_b = auth[0].encode("utf-8")
            p_b = auth[1].encode("utf-8")
            s.sendall(b"\x01" + bytes([len(u_b)]) + u_b + bytes([len(p_b)]) + p_b)
            if _recv_exact(s, 2) != b"\x01\x00":
                s.close()
                raise OSError("SOCKS5 credentials rejected")
    else:
        s.sendall(b"\x05\x01\x00")
        if _recv_exact(s, 2) != b"\x05\x00":
            s.close()
            raise OSError("SOCKS5 handshake failed")

    try:
        ip_bytes = socket.inet_aton(target_ip)
        req = b"\x05\x01\x00\x01" + ip_bytes + struct.pack("!H", target_port)
    except OSError:
        hb = target_ip.encode("utf-8")
        req = b"\x05\x01\x00\x03" + bytes([len(hb)]) + hb + struct.pack("!H", target_port)

    s.sendall(req)
    head = _recv_exact(s, 4)
    if len(head) < 4 or head[1] != 0x00:
        s.close()
        raise OSError(f"SOCKS5 connect refused (rep={head[1] if len(head) > 1 else 'EOF'})")
    atyp = head[3]
    if atyp == 0x01:
        _recv_exact(s, 6)
    elif atyp == 0x04:
        _recv_exact(s, 18)
    elif atyp == 0x03:
        ln = _recv_exact(s, 1)
        if ln:
            _recv_exact(s, ln[0] + 2)
    return s


class SmartRouterProxy:
    def __init__(self, doh, get_route_fn):
        self.doh = doh
        self.get_route_fn = get_route_fn
        self.port = 0
        self._srv = None
        self._running = False
        self.tunneled_count = 0

    def start(self):
        if self._running:
            return self.port
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(160)
        self.port = srv.getsockname()[1]
        self._srv = srv
        self._running = True
        threading.Thread(target=self._accept_loop, daemon=True, name="retube-smart-proxy").start()
        debug_logger.log(f"[BYPASS] SmartRouterProxy listening on 127.0.0.1:{self.port}")
        return self.port

    def _accept_loop(self):
        while self._running:
            try:
                cli, _ = self._srv.accept()
                threading.Thread(target=self._handle_client, args=(cli,), daemon=True).start()
            except Exception:
                time.sleep(0.03)

    def _connect_upstream_once(self, host, port, ips, strat, cia_port, custom_cfg):
        target_ip = ips[0] if ips else host

        if strat == "custom_proxy" and custom_cfg:
            if custom_cfg["scheme"] in ("socks5", "socks5h"):
                return _socks5_connect_ipv4(
                    custom_cfg["host"], custom_cfg["port"], host, port,
                    auth=custom_cfg.get("auth"), timeout=6.0
                ), "direct"
            s = socket.create_connection((custom_cfg["host"], custom_cfg["port"]), timeout=6.0)
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            auth_h = custom_cfg.get("auth_header") or ""
            s.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n{auth_h}\r\n".encode("ascii"))
            resp = s.recv(1024)
            if b"200" not in resp:
                s.close()
                raise OSError("Custom HTTP proxy CONNECT failed")
            return s, "direct"

        if strat.startswith("cia_") and cia_port:
            last_err = None
            for ip in (ips[:2] if ips else [target_ip]):
                try:
                    s = _socks5_connect_ipv4("127.0.0.1", cia_port, ip, port, timeout=5.0)
                    return s, "direct"
                except Exception as e:
                    last_err = e
            raise last_err or OSError("ciadpi connect failed")

        last_err = None
        for ip in (ips[:2] if ips else [host]):
            s = None
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(5.0)
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                if strat == "py_mss_tlsrec" and hasattr(socket, "TCP_MAXSEG"):
                    try:
                        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG, 64)
                    except OSError:
                        pass
                s.connect((ip, port))
                return s, strat
            except Exception as e:
                last_err = e
                if s:
                    try:
                        s.close()
                    except Exception:
                        pass
        raise last_err or OSError(f"Cannot connect to {host}:{port}")

    def _connect_upstream(self, host, port):
        strat, cia_port, custom_cfg = self.get_route_fn(host)
        ips = self.doh.resolve(host, bypass_cache=False)
        try:
            return self._connect_upstream_once(host, port, ips, strat, cia_port, custom_cfg)
        except Exception:
            # Сбрасываем кэш DNS (лечит 502 после смены мобильной вышки/IP) и пробуем 1 раз со свежим IP
            self.doh.invalidate(host)
            fresh_ips = self.doh.resolve(host, bypass_cache=True)
            strat2, cia_port2, custom_cfg2 = self.get_route_fn(host)
            return self._connect_upstream_once(host, port, fresh_ips or ips, strat2, cia_port2, custom_cfg2)

    def _handle_client(self, cli):
        rem = None
        try:
            cli.settimeout(10.0)
            cli.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            first = cli.recv(4096)
            if not first:
                return

            if first[0] == 0x05:
                cli.sendall(b"\x05\x00")
                req = cli.recv(512)
                if len(req) < 7 or req[1] != 0x01:
                    cli.sendall(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
                    return
                atyp = req[3]
                if atyp == 0x01:
                    host = socket.inet_ntoa(req[4:8])
                    port = struct.unpack("!H", req[8:10])[0]
                    extra = req[10:]
                elif atyp == 0x03:
                    dlen = req[4]
                    host = req[5:5 + dlen].decode("utf-8", errors="replace")
                    port = struct.unpack("!H", req[5 + dlen:7 + dlen])[0]
                    extra = req[7 + dlen:]
                else:
                    cli.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                    return
                try:
                    rem, py_strat = self._connect_upstream(host, port)
                except Exception:
                    cli.sendall(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
                    return
                cli.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
                if extra:
                    self._send_first_payload(rem, host, port, extra, py_strat)
                self._relay(cli, rem, host, port, py_strat, need_first=(not extra))
                return

            head_end = first.find(b"\r\n\r\n")
            while head_end == -1 and len(first) < 16384:
                more = cli.recv(4096)
                if not more:
                    break
                first += more
                head_end = first.find(b"\r\n\r\n")
            if head_end == -1:
                return

            head_bytes = first[:head_end]
            leftover = first[head_end + 4:]
            lines = head_bytes.decode("latin1").split("\r\n")
            parts = lines[0].split(" ")
            if len(parts) < 2:
                return
            method, target = parts[0].upper(), parts[1]

            if method == "CONNECT":
                if ":" in target:
                    host, p_str = target.rsplit(":", 1)
                    port = int(p_str)
                else:
                    host, port = target, 443
                try:
                    rem, py_strat = self._connect_upstream(host, port)
                except Exception:
                    try:
                        cli.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                    except Exception:
                        pass
                    return
                cli.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if leftover:
                    self._send_first_payload(rem, host, port, leftover, py_strat)
                self._relay(cli, rem, host, port, py_strat, need_first=(not leftover))
            else:
                u = urllib.parse.urlsplit(target)
                host = u.hostname or ""
                port = u.port or 80
                if not host:
                    return
                try:
                    rem, py_strat = self._connect_upstream(host, port)
                except Exception:
                    try:
                        cli.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                    except Exception:
                        pass
                    return
                path = u.path or "/"
                if u.query:
                    path += "?" + u.query
                new_lines = [f"{method} {path} HTTP/1.1"]
                for ln in lines[1:]:
                    if not ln.lower().startswith("proxy-"):
                        new_lines.append(ln)
                raw_req = ("\r\n".join(new_lines) + "\r\n\r\n").encode("latin1") + leftover
                rem.sendall(raw_req)
                self._relay(cli, rem, host, port, "direct", need_first=False)
        except Exception:
            pass
        finally:
            for s in (cli, rem):
                if s:
                    try:
                        s.close()
                    except Exception:
                        pass

    def _send_first_payload(self, rem, host, port, data, py_strat):
        if py_strat in PY_STRATEGIES and port == 443 and data and data[0] == 0x16:
            self.tunneled_count += 1
            chunks = _build_split_tls_records(data, py_strat)
            for idx, ch in enumerate(chunks):
                rem.sendall(ch)
                if idx + 1 < len(chunks):
                    time.sleep(0.002)
        else:
            rem.sendall(data)

    def _relay(self, cli, rem, host, port, py_strat, need_first=True):
        for s in (cli, rem):
            try:
                s.settimeout(None)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 262144)
            except Exception:
                pass
        first_pending = need_first
        sel = selectors.DefaultSelector()
        try:
            sel.register(cli, selectors.EVENT_READ, 0)
            sel.register(rem, selectors.EVENT_READ, 1)
            while True:
                events = sel.select(timeout=25.0)
                if not events:
                    break
                for key, _ in events:
                    s = key.fileobj
                    data = s.recv(131072)
                    if not data:
                        return
                    if key.data == 0:
                        if first_pending:
                            first_pending = False
                            self._send_first_payload(rem, host, port, data, py_strat)
                        else:
                            rem.sendall(data)
                    else:
                        cli.sendall(data)
        finally:
            try:
                sel.close()
            except Exception:
                pass

class NetworkWatchdog:
    def __init__(self):
        self.app_dir = ""
        self.user_data_dir = ""
        self.cfg_path = ""
        self.on_change = None

        self.doh = DoHResolver()
        self.router_proxy = SmartRouterProxy(self.doh, self._resolve_route_for_host)
        self.ciadpi_procs = {}

        self.mode = "auto"
        self.preferred_strategy = "auto"
        self.custom_proxy_url = ""
        self._custom_cfg = None

        self.routes = {
            "youtube": "direct",
            "googlevideo": "direct",
            "other": "direct",
        }
        self.last_good_routes = {}
        self.route_latencies = {"youtube": 0, "googlevideo": 0}
        self.active = False
        self.proxy_url = ""
        self.last_event = "Initializing..."
        self.last_gv_host = "manifest.googlevideo.com"
        self.fail_count = 0
        self.recover_count = 0

        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._last_fail_ts = 0.0
        self._recent_fails = 0
        self._last_blockcheck_ts = 0.0
        self._probing = False

    def init(self, app_dir, user_data_dir, on_change=None):
        self.app_dir = app_dir
        self.user_data_dir = user_data_dir
        self.on_change = on_change
        self.cfg_path = os.path.join(user_data_dir, "bypass_settings.json")
        self.router_proxy.start()
        self._load_cfg()
        self._apply_initial_state()
        threading.Thread(target=self._loop, daemon=True, name="retube-bypass-watchdog").start()

    def _parse_custom_proxy(self, url_str):
        u = (url_str or "").strip()
        if not u:
            return None
        if "://" not in u:
            u = "http://" + u
        p = urllib.parse.urlsplit(u)
        if not p.hostname:
            return None
        cfg = {
            "scheme": (p.scheme or "http").lower(),
            "host": p.hostname,
            "port": p.port or (1080 if "socks" in (p.scheme or "") else 8080),
        }
        if p.username:
            user = urllib.parse.unquote(p.username)
            pwd = urllib.parse.unquote(p.password or "")
            cfg["auth"] = (user, pwd)
            import base64
            tok = base64.b64encode(f"{user}:{pwd}".encode()).decode()
            cfg["auth_header"] = f"Proxy-Authorization: Basic {tok}\r\n"
        return cfg

    def _load_cfg(self):
        valid_strats = ("auto", "direct") + tuple(x[0] for x in STRATEGIES)
        try:
            if os.path.exists(self.cfg_path):
                d = json.load(open(self.cfg_path, encoding="utf-8"))
                if d.get("mode") in BYPASS_MODES:
                    self.mode = d["mode"]
                ps = d.get("preferred_strategy")
                self.preferred_strategy = ps if ps in valid_strats else "auto"
                self.custom_proxy_url = str(d.get("custom_proxy_url") or "").strip()
                self._custom_cfg = self._parse_custom_proxy(self.custom_proxy_url)
                if d.get("last_gv_host") and str(d["last_gv_host"]).endswith(".googlevideo.com"):
                    self.last_gv_host = str(d["last_gv_host"])
                for key, target_dict in (("routes", self.routes), ("last_good_routes", self.last_good_routes)):
                    src = d.get(key)
                    if isinstance(src, dict):
                        for g in ("youtube", "googlevideo", "other"):
                            if src.get(g) in valid_strats and src.get(g) != "auto":
                                target_dict[g] = src[g]
        except Exception:
            pass

    def _save_cfg(self):
        try:
            with open(self.cfg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "mode": self.mode,
                    "preferred_strategy": self.preferred_strategy,
                    "custom_proxy_url": self.custom_proxy_url,
                    "last_gv_host": self.last_gv_host,
                    "routes": self.routes,
                    "last_good_routes": self.last_good_routes,
                }, f, indent=2)
        except Exception:
            pass

    def find_ciadpi_binary(self):
        exe = "ciadpi.exe" if sys.platform == "win32" else "ciadpi"
        candidates = [
            os.path.join(self.user_data_dir, "bin", exe),
            os.path.join(self.app_dir, "bin", exe),
            os.path.expanduser(f"~/.retube_musical_data/bin/{exe}"),
            shutil.which("ciadpi") or "",
            shutil.which("byedpi") or "",
        ]
        for c in candidates:
            if c and os.path.isfile(c):
                return c
        return None

    def _stop_ciadpi_preset(self, preset):
        item = self.ciadpi_procs.pop(preset, None)
        if not item:
            return
        proc, _ = item
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass

    def _gc_unused_ciadpi(self):
        needed = {v for v in self.routes.values() if v.startswith("cia_")}
        for preset in list(self.ciadpi_procs.keys()):
            if preset not in needed:
                self._stop_ciadpi_preset(preset)

    def _ensure_ciadpi(self, preset):
        bin_path = self.find_ciadpi_binary()
        if not bin_path or preset not in CIADPI_PRESETS:
            return 0
        with self._lock:
            existing = self.ciadpi_procs.get(preset)
            if existing and existing[0].poll() is None:
                return existing[1]
            self._stop_ciadpi_preset(preset)

            port = _pick_free_port()
            extra_args = CIADPI_PRESETS[preset]
            args = [bin_path, "-i", "127.0.0.1", "-p", str(port)] + extra_args
            kw = {"stdout": subprocess.DEVNULL, "stderr": subprocess.PIPE}
            if sys.platform == "win32":
                kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                proc = subprocess.Popen(args, **kw)
                time.sleep(0.25)
                if proc.poll() is None:
                    self.ciadpi_procs[preset] = (proc, port)
                    debug_logger.log(f"[BYPASS] Started {preset} on 127.0.0.1:{port} args={' '.join(extra_args)}")
                    return port
                err_out = ""
                try:
                    err_out = (proc.stderr.read() or b"").decode("utf-8", errors="replace").strip()
                except Exception:
                    pass
                debug_logger.log(f"[BYPASS] {preset} exited ({proc.returncode}): {err_out[:180]}")
            except Exception as e:
                debug_logger.log(f"[BYPASS] Failed to spawn {preset}: {e}")
        return 0

    def _resolve_route_for_host(self, host):
        grp = _classify_host(host)
        if self.mode == "off":
            return "direct", 0, None
        strat = self.routes.get(grp, "direct")
        if strat == "custom_proxy" and self._custom_cfg:
            return "custom_proxy", 0, self._custom_cfg
        if strat.startswith("cia_"):
            p = self._ensure_ciadpi(strat)
            if p:
                return strat, p, None
            return "py_tlsrec_sni", 0, None
        return strat, 0, None

    def _apply_routes(self, yt_strat, gv_strat, yt_ms=0, gv_ms=0, reason="", mark_good=False):
        with self._lock:
            old_routes = dict(self.routes)
            old_active = self.active
            self.routes["youtube"] = yt_strat
            self.routes["googlevideo"] = gv_strat
            self.routes["other"] = "direct" if yt_strat == "direct" else yt_strat
            if mark_good:
                self.last_good_routes = dict(self.routes)
            self.route_latencies["youtube"] = int(yt_ms)
            self.route_latencies["googlevideo"] = int(gv_ms)
            need_proxy = (self.mode != "off") and (yt_strat != "direct" or gv_strat != "direct")
            self.active = need_proxy
            self.proxy_url = f"http://127.0.0.1:{self.router_proxy.port}" if need_proxy else ""
            if reason:
                self.last_event = reason
            changed = (old_routes != self.routes) or (old_active != self.active)
            if self.active and changed:
                self.recover_count += 1
        self._gc_unused_ciadpi()
        self._save_cfg()
        if changed:
            debug_logger.log(
                f"[BYPASS] ROUTES -> yt={yt_strat}({yt_ms}ms) | gv={gv_strat}({gv_ms}ms) | proxy={self.proxy_url or 'DIRECT'} | {reason}"
            )
            if callable(self.on_change):
                try:
                    self.on_change(self.get_status())
                except Exception as e:
                    debug_logger.log(f"[BYPASS] on_change error: {e}")

    def _apply_initial_state(self):
        if self.mode == "off":
            self._apply_routes("direct", "direct", 0, 0, "Bypass disabled by user")
            return
        yt_s = self.last_good_routes.get("youtube") or self.routes.get("youtube", "direct")
        gv_s = self.last_good_routes.get("googlevideo") or self.routes.get("googlevideo", "direct")
        # Не восстанавливаем сломанный фоллбэк cia_disorder на старте — сразу берём cia_oob2
        if self.find_ciadpi_binary():
            if gv_s == "cia_disorder": gv_s = "cia_oob2"
            if yt_s == "cia_oob2": yt_s = "cia_tlsrec_se"
        if self.mode == "force_bypass" and yt_s == "direct":
            yt_s = "py_tlsrec_sni"
            gv_s = "cia_oob2" if self.find_ciadpi_binary() else "py_tlsrec_sni"
        if yt_s != "direct" or gv_s != "direct":
            if yt_s.startswith("cia_"):
                self._ensure_ciadpi(yt_s)
            if gv_s.startswith("cia_"):
                self._ensure_ciadpi(gv_s)
            self._apply_routes(yt_s, gv_s, 0, 0, f"Restored routes (yt={yt_s}, gv={gv_s})")

    def _probe_host_with_strategy(self, strat, host, path="/generate_204", read_bytes=0):
        t0 = time.time()
        raw = None
        tls_s = None
        try:
            ips = self.doh.resolve(host)
            target_ip = ips[0] if ips else host
            ctx = ssl.create_default_context()

            if strat == "custom_proxy":
                if not self._custom_cfg:
                    return False, 9999, "no_custom_proxy"
                if self._custom_cfg["scheme"] in ("socks5", "socks5h"):
                    raw = _socks5_connect_ipv4(
                        self._custom_cfg["host"], self._custom_cfg["port"], host, 443,
                        auth=self._custom_cfg.get("auth"), timeout=4.0
                    )
                else:
                    raw = socket.create_connection((self._custom_cfg["host"], self._custom_cfg["port"]), timeout=4.0)
                    auth_h = self._custom_cfg.get("auth_header") or ""
                    raw.sendall(f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n{auth_h}\r\n".encode("ascii"))
                    if b"200" not in raw.recv(1024):
                        raise OSError("CONNECT_FAIL")
                tls_s = ctx.wrap_socket(raw, server_hostname=host)
            elif strat.startswith("cia_"):
                cport = self._ensure_ciadpi(strat)
                if not cport:
                    return False, 9999, "no_ciadpi"
                raw = _socks5_connect_ipv4("127.0.0.1", cport, target_ip, 443, timeout=4.0)
                raw.settimeout(4.0)
                tls_s = ctx.wrap_socket(raw, server_hostname=host)
            elif strat in PY_STRATEGIES:
                raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                raw.settimeout(4.0)
                raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                if strat == "py_mss_tlsrec" and hasattr(socket, "TCP_MAXSEG"):
                    try:
                        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG, 64)
                    except OSError:
                        pass
                raw.connect((target_ip, 443))
                in_bio = ssl.MemoryBIO()
                out_bio = ssl.MemoryBIO()
                ssl_obj = ctx.wrap_bio(in_bio, out_bio, server_hostname=host)
                first_hello = True
                while True:
                    try:
                        ssl_obj.do_handshake()
                        break
                    except ssl.SSLWantReadError:
                        out_data = out_bio.read()
                        if out_data:
                            if first_hello and out_data[0] == 0x16:
                                first_hello = False
                                for idx, ch in enumerate(_build_split_tls_records(out_data, strat)):
                                    raw.sendall(ch)
                                    if idx + 1 < 4:
                                        time.sleep(0.002)
                            else:
                                raw.sendall(out_data)
                        inc = raw.recv(16384)
                        if not inc:
                            raise EOFError("EOF during handshake")
                        in_bio.write(inc)
                method = "GET" if read_bytes > 0 else "HEAD"
                req_b = f"{method} {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode("ascii")
                ssl_obj.write(req_b)
                raw.sendall(out_bio.read())
                resp = bytearray()
                while len(resp) < max(64, read_bytes):
                    try:
                        chunk = ssl_obj.read(8192)
                        if not chunk:
                            break
                        resp.extend(chunk)
                    except ssl.SSLWantReadError:
                        inc = raw.recv(16384)
                        if not inc:
                            break
                        in_bio.write(inc)
                raw.close()
                ms = int((time.time() - t0) * 1000)
                first_line = bytes(resp).splitlines()[0].decode("latin1", errors="replace") if resp else "EMPTY"
                ok = bool(resp) and (b" 20" in resp[:40] or b" 30" in resp[:40] or b" 404" in resp[:40])
                return ok, ms, first_line
            else:
                raw = socket.create_connection((target_ip, 443), timeout=3.0)
                raw.settimeout(3.5)
                tls_s = ctx.wrap_socket(raw, server_hostname=host)

            tls_s.settimeout(3.8)
            method = "GET" if read_bytes > 0 else "HEAD"
            tls_s.sendall(f"{method} {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode("ascii"))
            resp = bytearray()
            while len(resp) < max(64, read_bytes):
                chunk = tls_s.recv(8192)
                if not chunk:
                    break
                resp.extend(chunk)
            tls_s.close()
            ms = int((time.time() - t0) * 1000)
            first_line = bytes(resp).splitlines()[0].decode("latin1", errors="replace") if resp else "EMPTY"
            ok = bool(resp) and (b" 20" in resp[:40] or b" 30" in resp[:40] or b" 404" in resp[:40])
            return ok, ms, first_line
        except Exception as e:
            return False, 9999, f"{type(e).__name__}: {str(e)[:60]}"
        finally:
            for s in (tls_s, raw):
                if s:
                    try:
                        s.close()
                    except Exception:
                        pass

    def _bench_strategy(self, strat, gv_host):
        ok_yt, ms_yt, st_yt = self._probe_host_with_strategy(strat, "www.youtube.com", "/generate_204", read_bytes=0)
        ok_img = False
        ms_img = 9999
        if ok_yt:
            ok_img, ms_img, _ = self._probe_host_with_strategy(strat, "i.ytimg.com", "/vi/dQw4w9WgXcQ/default.jpg", read_bytes=1024)
        ok_gv, ms_gv, st_gv = self._probe_host_with_strategy(strat, gv_host, "/generate_204", read_bytes=0)
        yt_ok = ok_yt and ok_img
        yt_ms = (ms_yt + ms_img) // 2 if yt_ok else 9999
        debug_logger.log(
            f"[BLOCKCHECK] {strat:13s} | yt={'OK' if yt_ok else 'FAIL'}({yt_ms}ms, {st_yt}) | gv[{gv_host}]={'OK' if ok_gv else 'FAIL'}({ms_gv}ms, {st_gv})"
        )
        return {
            "strategy": strat,
            "yt_ok": yt_ok,
            "yt_ms": yt_ms,
            "gv_ok": ok_gv,
            "gv_ms": ms_gv,
        }

    def run_smart_blockcheck(self, force_retest=False, ignore_cooldown=False):
        if self._probing:
            return self.get_status()
        if not ignore_cooldown and (time.time() - self._last_blockcheck_ts) < 60.0:
            return self.get_status()

        self._probing = True
        try:
            if self.mode == "off":
                self._apply_routes("direct", "direct", 0, 0, "Bypass OFF (Direct)")
                return self.get_status()

            gv_host = self.last_gv_host or "manifest.googlevideo.com"

            if self.preferred_strategy != "auto":
                res = self._bench_strategy(self.preferred_strategy, gv_host)
                st = self.preferred_strategy
                self._apply_routes(
                    st, st,
                    res["yt_ms"] if res["yt_ok"] else 0,
                    res["gv_ms"] if res["gv_ok"] else 0,
                    f"Manual {st}: yt={'OK' if res['yt_ok'] else 'FAIL'} gv={'OK' if res['gv_ok'] else 'FAIL'}",
                    mark_good=(res["yt_ok"] and res["gv_ok"])
                )
                return self.get_status()

            # Быстрая проверка текущих или последних рабочих маршрутов (без шторма из 10 процессов!)
            if not ignore_cooldown:
                cur_yt = self.routes.get("youtube", "direct")
                cur_gv = self.routes.get("googlevideo", "direct")
                if cur_yt != "direct" or cur_gv != "direct":
                    ok_yt, ms_yt, _ = self._probe_host_with_strategy(cur_yt, "www.youtube.com", "/generate_204")
                    ok_gv, ms_gv, _ = self._probe_host_with_strategy(cur_gv, gv_host, "/generate_204")
                    if ok_yt and ok_gv:
                        self._recent_fails = 0
                        self._apply_routes(cur_yt, cur_gv, ms_yt, ms_gv, f"Active routes healthy: YT={cur_yt}({ms_yt}ms) | CDN={cur_gv}({ms_gv}ms)", mark_good=True)
                        return self.get_status()

                # Быстрая проверка связки: чистый C без OOB (cia_tlsrec_se) для YT + cia_oob2 для CDN
                if self.find_ciadpi_binary():
                    ok_yt_clean, ms_yt_clean, _ = self._probe_host_with_strategy("cia_tlsrec_se", "www.youtube.com", "/generate_204")
                    ok_gv_oob, ms_gv_oob, _ = self._probe_host_with_strategy("cia_oob2", gv_host, "/generate_204")
                    if ok_yt_clean and ok_gv_oob:
                        self._recent_fails = 0
                        self._apply_routes("cia_tlsrec_se", "cia_oob2", ms_yt_clean, ms_gv_oob, f"Turbo C-Bypass: YT=cia_tlsrec_se({ms_yt_clean}ms) | CDN=cia_oob2({ms_gv_oob}ms)", mark_good=True)
                        return self.get_status()
                    if ok_gv_oob:
                        ok_yt_oob, ms_yt_oob, _ = self._probe_host_with_strategy("cia_oob2", "www.youtube.com", "/generate_204")
                        if ok_yt_oob:
                            self._recent_fails = 0
                            self._apply_routes("cia_oob2", "cia_oob2", ms_yt_oob, ms_gv_oob, f"Quick lock: YT+CDN=cia_oob2 ({ms_gv_oob}ms)", mark_good=True)
                            return self.get_status()

            if self.mode == "auto" and not force_retest and self._recent_fails == 0:
                d_res = self._bench_strategy("direct", gv_host)
                if d_res["yt_ok"] and d_res["gv_ok"] and d_res["yt_ms"] < 2000:
                    self._apply_routes("direct", "direct", d_res["yt_ms"], d_res["gv_ms"], f"Direct OK ({d_res['yt_ms']}ms)")
                    return self.get_status()

            self.doh.invalidate()
            candidates = []
            if self._custom_cfg:
                candidates.append("custom_proxy")
            candidates.extend(list(PY_STRATEGIES))
            if self.find_ciadpi_binary():
                candidates.extend(list(CIADPI_PRESETS.keys()))

            debug_logger.log(f"[BLOCKCHECK] Starting parallel tournament ({len(candidates)} strategies) against yt + {gv_host}...")
            results = []
            with ThreadPoolExecutor(max_workers=min(5, len(candidates))) as ex:
                futs = {ex.submit(self._bench_strategy, c, gv_host): c for c in candidates}
                for f in as_completed(futs):
                    try:
                        results.append(f.result())
                    except Exception:
                        pass

            yt_winners = sorted([r for r in results if r["yt_ok"]], key=lambda x: (1 if "oob" in x["strategy"] else 0, x["yt_ms"]))
            gv_winners = sorted([r for r in results if r["gv_ok"]], key=lambda x: x["gv_ms"])

            best_yt = yt_winners[0] if yt_winners else None
            best_gv = gv_winners[0] if gv_winners else None

            # КРИТИЧНО: если ВООБЩЕ никто не ответил (краткий обрыв мобильной связи),
            # НЕ перезаписываем проверенную рабочую стратегию на мёртвый fallback!
            if not best_yt and not best_gv:
                keep_yt = self.last_good_routes.get("youtube") or ("cia_oob2" if self.find_ciadpi_binary() else "py_tlsrec_sni")
                keep_gv = self.last_good_routes.get("googlevideo") or ("cia_oob2" if self.find_ciadpi_binary() else "py_tlsrec_sni")
                self._recent_fails = 0
                self._apply_routes(keep_yt, keep_gv, 0, 0, f"Network blip — kept proven routes (YT={keep_yt}, CDN={keep_gv})", mark_good=False)
                return self.get_status()

            yt_s = best_yt["strategy"] if best_yt else (self.last_good_routes.get("youtube") or "py_tlsrec_sni")
            yt_ms = best_yt["yt_ms"] if best_yt else 0
            gv_s = best_gv["strategy"] if best_gv else (self.last_good_routes.get("googlevideo") or ("cia_oob2" if self.find_ciadpi_binary() else yt_s))
            gv_ms = best_gv["gv_ms"] if best_gv else 0

            self._recent_fails = 0
            both_ok = bool(best_yt and best_gv)
            summary = f"Blockcheck: YT={yt_s}({yt_ms}ms) | CDN={gv_s}({gv_ms if best_gv else 'kept'}ms)"
            self._apply_routes(yt_s, gv_s, yt_ms, gv_ms, summary, mark_good=both_ok)
            return self.get_status()
        finally:
            self._last_blockcheck_ts = time.time()
            self._wake.clear()
            self._probing = False

    def set_last_gv_host(self, host):
        h = (host or "").strip().lower()
        if h.endswith(".googlevideo.com") and h != "manifest.googlevideo.com":
            self.last_gv_host = h

    def report_failure(self, reason="", host=""):
        if self.mode == "off":
            return
        if host:
            self.set_last_gv_host(host)
        grp = _classify_host(host) if host else "youtube"
        if grp == "other":
            return
        now = time.time()
        with self._lock:
            self.fail_count += 1
            if now - self._last_fail_ts < 25.0:
                self._recent_fails += 1
            else:
                self._recent_fails = 1
            self._last_fail_ts = now
            self.last_event = f"Issue on {host or grp} ({reason[:45]}), checking..."
        debug_logger.log(f"[BYPASS] report_failure: host={host or '-'} reason={reason} (recent={self._recent_fails})")
        if not self.active or self._recent_fails >= 4:
            if not self._probing:
                self._wake.set()

    def set_config(self, mode=None, preferred_strategy=None, custom_proxy_url=None):
        valid_strats = ("auto",) + tuple(x[0] for x in STRATEGIES)
        with self._lock:
            if mode in BYPASS_MODES:
                self.mode = mode
            if preferred_strategy in valid_strats:
                self.preferred_strategy = preferred_strategy
            if custom_proxy_url is not None:
                self.custom_proxy_url = str(custom_proxy_url).strip()
                self._custom_cfg = self._parse_custom_proxy(self.custom_proxy_url)
            self._recent_fails = 0
        self._save_cfg()
        return self.run_smart_blockcheck(force_retest=True, ignore_cooldown=True)

    def _loop(self):
        time.sleep(0.5)
        self.run_smart_blockcheck(force_retest=False, ignore_cooldown=False)
        while True:
            woke = self._wake.wait(timeout=180.0)
            self._wake.clear()
            if self.mode == "off":
                continue
            if woke:
                self.run_smart_blockcheck(force_retest=True, ignore_cooldown=False)
            else:
                ok_yt, ms_yt, _ = self._probe_host_with_strategy(self.routes["youtube"], "www.youtube.com", "/generate_204")
                ok_gv, ms_gv, _ = self._probe_host_with_strategy(self.routes["googlevideo"], self.last_gv_host, "/generate_204")
                if ok_yt and ok_gv:
                    with self._lock:
                        self.route_latencies["youtube"] = ms_yt
                        self.route_latencies["googlevideo"] = ms_gv
                        self.last_good_routes = dict(self.routes)
                else:
                    # 1 тихий повтор через 2с, чтобы не запускать турнир из-за случайного пика пинга
                    time.sleep(2.0)
                    ok_yt2, _, _ = self._probe_host_with_strategy(self.routes["youtube"], "www.youtube.com", "/generate_204")
                    ok_gv2, _, _ = self._probe_host_with_strategy(self.routes["googlevideo"], self.last_gv_host, "/generate_204")
                    if not (ok_yt2 and ok_gv2):
                        self.run_smart_blockcheck(force_retest=True, ignore_cooldown=False)
    def get_proxy_url(self):
        return self.proxy_url if self.active else ""

    def get_proxies_dict(self):
        u = self.get_proxy_url()
        if not u:
            return None
        return {"http": u, "https": u}

    def get_status(self):
        labels = dict(STRATEGIES)
        labels["direct"] = "Direct"
        yt_s = self.routes.get("youtube", "direct")
        gv_s = self.routes.get("googlevideo", "direct")
        main_strat = yt_s if yt_s == gv_s else f"{yt_s}+{gv_s}"
        return {
            "mode": self.mode,
            "preferred_strategy": self.preferred_strategy,
            "custom_proxy_url": self.custom_proxy_url,
            "active": self.active,
            "strategy": main_strat,
            "strategy_label": f"YT: {labels.get(yt_s, yt_s)} | CDN: {labels.get(gv_s, gv_s)}",
            "routes": dict(self.routes),
            "ciadpi_ports": {k: v[1] for k, v in self.ciadpi_procs.items() if v[0] and v[0].poll() is None},
            "route_latencies": dict(self.route_latencies),
            "proxy_url": self.proxy_url,
            "builtin_port": self.router_proxy.port,
            "latency_ms": self.route_latencies.get("youtube", 0),
            "byedpi_installed": bool(self.find_ciadpi_binary()),
            "tunneled_count": self.router_proxy.tunneled_count,
            "recover_count": self.recover_count,
            "last_event": self.last_event,
            "log_path": debug_logger.get_path(),
        }

    def install_byedpi(self):
        try:
            return self._install_byedpi_impl()
        except Exception as _ie:
            debug_logger.log(f"[BYPASS] install_byedpi failed: {type(_ie).__name__}: {_ie}")
            raise

    def _install_byedpi_impl(self):
        import platform, requests as _req
        mach = platform.machine().lower()
        bin_dir = os.path.join(self.user_data_dir, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        exe_name = "ciadpi.exe" if sys.platform == "win32" else "ciadpi"
        dst_bin = os.path.join(bin_dir, exe_name)

        old_bin = os.path.expanduser(f"~/.retube_musical_data/bin/{exe_name}")
        if os.path.isfile(old_bin) and not os.path.isfile(dst_bin):
            shutil.copy2(old_bin, dst_bin)
            if sys.platform != "win32":
                os.chmod(dst_bin, 0o755)
            return self.run_smart_blockcheck(force_retest=True, ignore_cooldown=True)

        px = self.get_proxies_dict()
        r = _req.get(
            "https://api.github.com/repos/hufrea/byedpi/releases/latest",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "ReTubeAntiDPI"},
            proxies=px,
            timeout=15
        )
        r.raise_for_status()
        rel = r.json()
        assets = rel.get("assets") or []
        asset = None
        if sys.platform == "win32":
            is64 = ("64" in mach or "amd64" in mach)
            for a in assets:
                n = (a.get("name") or "").lower()
                if n.endswith(".zip") and ((is64 and ("x86_64" in n or "w64" in n)) or ((not is64) and ("i686" in n or "w32" in n))):
                    asset = a
                    break
        else:
            keys = ("aarch64", "arm64") if ("aarch64" in mach or "arm64" in mach) else (("armv7", "arm") if "arm" in mach else ("x86_64", "amd64"))
            for a in assets:
                n = (a.get("name") or "").lower()
                if any(bad in n for bad in ("w64", "w32", "win", "mingw", "mac", "darwin", ".zip", ".apk")):
                    continue
                if any(k in n for k in keys):
                    asset = a
                    break
        if not asset:
            raise RuntimeError(f"No ByeDPI asset matched {sys.platform}/{mach}")

        arc_path = os.path.join(bin_dir, asset["name"])
        with _req.get(asset["browser_download_url"], proxies=px, stream=True, timeout=30) as dr:
            dr.raise_for_status()
            with open(arc_path, "wb") as out_f:
                for ch in dr.iter_content(chunk_size=65536):
                    if ch:
                        out_f.write(ch)

        extracted = False
        if arc_path.endswith(".zip"):
            with zipfile.ZipFile(arc_path, "r") as zf:
                for member in zf.namelist():
                    bn = os.path.basename(member).lower()
                    if bn.startswith("ciadpi") and (sys.platform != "win32" or bn.endswith(".exe")):
                        with zf.open(member) as src_f, open(dst_bin, "wb") as out_f:
                            shutil.copyfileobj(src_f, out_f)
                        extracted = True
                        break
        elif arc_path.endswith((".tar.gz", ".tgz")):
            with tarfile.open(arc_path, "r:gz") as tf:
                for member in tf.getmembers():
                    if member.isfile() and os.path.basename(member.name).lower().startswith("ciadpi"):
                        src_f = tf.extractfile(member)
                        if src_f:
                            with open(dst_bin, "wb") as out_f:
                                shutil.copyfileobj(src_f, out_f)
                            extracted = True
                            break
        try:
            os.remove(arc_path)
        except Exception:
            pass
        if not extracted or not os.path.exists(dst_bin):
            raise RuntimeError("ciadpi binary not found in archive")
        if sys.platform != "win32":
            os.chmod(dst_bin, 0o755)
        return self.run_smart_blockcheck(force_retest=True, ignore_cooldown=True)


WATCHDOG = NetworkWatchdog()


def init(app_dir, user_data_dir, on_change=None):
    WATCHDOG.init(app_dir, user_data_dir, on_change=on_change)


def get_proxy_url():
    return WATCHDOG.get_proxy_url()


def get_proxies_dict():
    return WATCHDOG.get_proxies_dict()


def report_failure(reason="", host=""):
    WATCHDOG.report_failure(reason, host=host)


def set_last_gv_host(host):
    WATCHDOG.set_last_gv_host(host)


def get_status():
    return WATCHDOG.get_status()


def set_config(mode=None, preferred_strategy=None, custom_proxy_url=None):
    return WATCHDOG.set_config(mode=mode, preferred_strategy=preferred_strategy, custom_proxy_url=custom_proxy_url)


def probe_now():
    return WATCHDOG.run_smart_blockcheck(force_retest=True, ignore_cooldown=True)


def install_byedpi():
    return WATCHDOG.install_byedpi()
