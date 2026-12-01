#!/usr/bin/env python3
"""Add AimiliVPN nodes in bulk from the IP addresses found on a web page.

Give it one or more page URLs (for example a VPNGate server-list page).
It downloads each page, extracts the public IPv4 addresses (and, with
--hostnames, *.opengw.net hostnames) from the HTML, removes duplicates,
then adds every address through the AimiliVPN panel's own add-node API
(POST /api/add_node, the same one the web UI's "add node" button uses).
Nothing in AimiliVPN itself is modified.

Manual usage (on the VPS where AimiliVPN is installed):
  python3 add_nodes_from_url.py https://www.vpngate.net/en/
  python3 add_nodes_from_url.py --dry-run https://example.com/list.html
  AIMILI_PASSWORD=xxxx python3 add_nodes_from_url.py <page-url>

By default the script talks to the panel's local backend directly
(http://127.0.0.1:8501, plain HTTP on localhost; port and the secret
URL path are read from vpngate_data/ui_auth.json when present, and the
script auto-detects whether the API lives under the secret path).

Scheduled usage (installed by install.sh as aimili-node-url-sync.timer):
  With no URL arguments the script reads NODE_SOURCE_URLS (space or
  comma separated) plus NODE_SYNC_USER / NODE_SYNC_PASSWORD from the
  environment (systemd loads them from /etc/default/aimilivpn).
  While NODE_SOURCE_URLS is empty the sync is disabled and the script
  exits quietly.
"""

import argparse
import getpass
import html as html_mod
import json
import os
import re
import ssl
import sys
import time
import urllib.request
import urllib.error
from http.cookiejar import CookieJar

IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?\b")
HOSTNAME_RE = re.compile(r"\b(?:[a-zA-Z0-9-]+\.)+opengw\.net(?::\d{1,5})?\b", re.I)


def _is_public_ipv4(ip):
    """Reject private, loopback, link-local, documentation/benchmark and
    multicast/reserved ranges — none of them can be a public VPN node."""
    parts = ip.split(".")
    if len(parts) != 4:
        return False
    try:
        o = [int(p) for p in parts]
    except ValueError:
        return False
    if any(n < 0 or n > 255 for n in o):
        return False
    a, b = o[0], o[1]
    if a == 0 or a == 10 or a == 127 or a >= 224:
        return False
    if a == 169 and b == 254:
        return False
    if a == 172 and 16 <= b <= 31:
        return False
    if a == 192 and b == 168:
        return False
    if a == 192 and b == 0:
        return False
    if a == 198 and (b == 18 or b == 19 or b == 51):
        return False
    if a == 203 and b == 0:
        return False
    return True


def extract_addresses(text, include_hostnames=False):
    """Pull candidate node addresses out of raw page text, in order."""
    text = html_mod.unescape(text)
    found = []  # (position, address)
    for m in IPV4_RE.finditer(text):
        raw = m.group(0)
        ip, _, port = raw.partition(":")
        if not _is_public_ipv4(ip):
            continue
        if port and not (1 <= int(port) <= 65535):
            continue
        found.append((m.start(), raw))
    if include_hostnames:
        for m in HOSTNAME_RE.finditer(text):
            raw = m.group(0)
            _, _, port = raw.partition(":")
            if port and not (1 <= int(port) <= 65535):
                continue
            found.append((m.start(), raw.lower()))
    found.sort(key=lambda t: t[0])
    seen = set()
    out = []
    for _, addr in found:
        if addr not in seen:
            seen.add(addr)
            out.append(addr)
    return out


def fetch_page(url, timeout=30):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
            )
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, "replace")


class Panel:
    def __init__(self, base, secret_path=""):
        self.base = base.rstrip("/")
        self.secret_path = (secret_path or "").strip("/")
        self.prefix = ""  # chosen by login()
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # panel on localhost often self-signed
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(CookieJar()),
            urllib.request.HTTPSHandler(context=ctx),
        )

    def _json(self, path, payload=None, timeout=30):
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            self.base + self.prefix + path, data=data, headers=headers,
            method="POST" if payload is not None else "GET",
        )
        with self.opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    def login(self, username, password):
        """Try the API at the root first, then under the secret path —
        whichever answers a login is kept as the prefix for all calls."""
        candidates = [""]
        if self.secret_path:
            candidates.append("/" + self.secret_path)
        last_err = None
        for prefix in candidates:
            self.prefix = prefix
            try:
                data = self._json("/api/login", {"username": username, "password": password})
            except Exception as e:
                last_err = e
                continue
            if data.get("ok"):
                return True
            last_err = RuntimeError("panel login failed: %s" % (data.get("error") or data))
            # A JSON answer means we reached the API; wrong credentials
            # will not be fixed by trying another prefix.
            break
        self.prefix = ""
        raise RuntimeError(str(last_err))

    def add_node(self, address):
        return self._json("/api/add_node", {"address": address}, timeout=70)

    def manual_add_state(self):
        data = self._json("/api/ui/state", timeout=15)
        return data.get("state") or {}

    def wait_add_done(self, timeout=180):
        """Poll ui/state until the manual-add run finishes; return its result."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = self.manual_add_state()
            if not st.get("manual_add_running") and st.get("manual_add_finished_at"):
                return st.get("manual_add_result") or {}
            time.sleep(2)
        return {"ok": False, "error": "timed out waiting for add to finish"}


def load_ui_auth():
    """Read the panel's own ui_auth.json for its port and secret path."""
    path = os.environ.get(
        "AIMILI_UI_AUTH", "/opt/aimilivpn/vpngate_data/ui_auth.json")
    try:
        with open(path) as f:
            data = json.load(f)
        return int(data.get("port") or 8501), str(data.get("secret_path") or "")
    except Exception:
        return 8501, ""


def main():
    ap = argparse.ArgumentParser(description="Add AimiliVPN nodes from IPs found on web pages.")
    ap.add_argument("urls", nargs="*",
                    help="page URL(s) to extract node IPs from "
                         "(default: $NODE_SOURCE_URLS; empty = sync disabled)")
    ap.add_argument("--panel", default=os.environ.get("AIMILI_PANEL", ""),
                    help="AimiliVPN panel base URL (default: http://127.0.0.1:<port> "
                         "from ui_auth.json, usually 8501)")
    ap.add_argument("--user", default=os.environ.get("NODE_SYNC_USER") or os.environ.get("AIMILI_USER", "admin"),
                    help="panel username (default: $NODE_SYNC_USER / $AIMILI_USER or admin)")
    ap.add_argument("--password", default=os.environ.get("NODE_SYNC_PASSWORD") or os.environ.get("AIMILI_PASSWORD", ""),
                    help="panel password (default: $NODE_SYNC_PASSWORD / $AIMILI_PASSWORD, else prompt)")
    ap.add_argument("--hostnames", action="store_true",
                    default=os.environ.get("NODE_SYNC_HOSTNAMES", "") in ("1", "true", "yes"),
                    help="also extract *.opengw.net hostnames, not just IPs")
    ap.add_argument("--limit", type=int, default=300,
                    help="max addresses to add in one run (default 300)")
    ap.add_argument("--delay", type=float, default=1.0,
                    help="seconds to wait between adds (default 1)")
    ap.add_argument("--dry-run", action="store_true",
                    help="only extract and list addresses, do not add anything")
    args = ap.parse_args()

    urls = list(args.urls)
    if not urls:
        urls = [u for u in re.split(r"[\s,]+", os.environ.get("NODE_SOURCE_URLS", "")) if u]
    if not urls:
        print("NODE_SOURCE_URLS is empty; node URL sync is disabled, nothing to do.")
        return 0

    addresses = []
    seen = set()
    for url in urls:
        try:
            page = fetch_page(url)
        except Exception as e:
            print("fetch failed for %s: %s" % (url, e), file=sys.stderr)
            return 1
        got = extract_addresses(page, include_hostnames=args.hostnames)
        fresh = [a for a in got if a not in seen]
        seen.update(fresh)
        addresses.extend(fresh)
        print("%s -> %d candidate addresses" % (url, len(got)))

    if not addresses:
        print("no usable public IP addresses found on the page(s).")
        return 0
    if len(addresses) > args.limit:
        print("capping at --limit %d (found %d)" % (args.limit, len(addresses)))
        addresses = addresses[: args.limit]

    if args.dry_run:
        print("\n".join(addresses))
        print("--dry-run: %d addresses, nothing added." % len(addresses))
        return 0

    password = args.password
    if not password:
        if sys.stdin.isatty():
            password = getpass.getpass("AimiliVPN panel password: ")
        else:
            print("no panel password configured (set NODE_SYNC_PASSWORD in "
                  "/etc/default/aimilivpn); cannot add nodes.", file=sys.stderr)
            return 1
    ui_port, secret_path = load_ui_auth()
    panel = Panel(args.panel or "http://127.0.0.1:%d" % ui_port,
                  secret_path=secret_path)
    try:
        panel.login(args.user, password)
    except Exception as e:
        print("cannot log in to the panel at %s: %s" % (panel.base, e), file=sys.stderr)
        return 1
    print("logged in to %s%s; adding %d nodes..." % (
        panel.base, panel.prefix, len(addresses)))

    added, existed, failed = 0, 0, []
    for i, addr in enumerate(addresses, 1):
        try:
            resp = panel.add_node(addr)
            if resp.get("already_exists"):
                existed += 1
                print("[%d/%d] %s - already exists" % (i, len(addresses), addr))
            elif resp.get("running"):
                result = panel.wait_add_done()
                if result.get("already_exists"):
                    existed += 1
                    print("[%d/%d] %s - already exists" % (i, len(addresses), addr))
                elif result.get("ok"):
                    added += 1
                    print("[%d/%d] %s - added" % (i, len(addresses), addr))
                else:
                    failed.append(addr)
                    print("[%d/%d] %s - failed: %s" % (
                        i, len(addresses), addr,
                        str(result.get("error") or result.get("attempts") or result)[:200]))
            elif resp.get("ok"):
                added += 1
                print("[%d/%d] %s - added" % (i, len(addresses), addr))
            else:
                failed.append(addr)
                print("[%d/%d] %s - failed: %s" % (
                    i, len(addresses), addr, str(resp.get("error") or resp)[:200]))
        except Exception as e:
            failed.append(addr)
            print("[%d/%d] %s - error: %s" % (i, len(addresses), addr, e))
        if args.delay:
            time.sleep(args.delay)

    print("\ndone: %d added, %d already existed, %d failed (of %d)" % (
        added, existed, len(failed), len(addresses)))
    if failed:
        print("failed addresses: %s" % ", ".join(failed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
