#!/usr/bin/env python3
"""Keep a Cloudflare quick tunnel open to the dashboard and tell the Worker
its current address. The tunnel points at a small local gate that only lets
through requests carrying the Worker's key, so the raw tunnel address is
useless on its own. Settings live in tunnel.json (worker_url, key)."""
import json, os, re, subprocess, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(HERE, "tunnel.json")))
DASHBOARD = "http://127.0.0.1:8770"
GATE_PORT = 8771
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
current = None
proc = None


class Gate(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.headers.get("X-Proxy-Key") != CFG["key"]:
            self.send_response(403)
            self.end_headers()
            return
        try:
            with urllib.request.urlopen(DASHBOARD + self.path, timeout=60) as r:
                body, status, ctype = r.read(), r.status, r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            body, status, ctype = e.read(), e.code, e.headers.get("Content-Type", "")
        except OSError:
            body, status, ctype = b"dashboard not running", 502, "text/plain"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    do_HEAD = do_GET


def post():
    req = urllib.request.Request(CFG["worker_url"] + "/_tunnel", method="POST",
                                 data=json.dumps({"url": current}).encode(),
                                 # Cloudflare refuses Python's default user-agent (error 1010)
                                 headers={"Authorization": f"Bearer {CFG['key']}",
                                          "Content-Type": "application/json",
                                          "User-Agent": "inverter-nuc/1.0"})
    try:
        urllib.request.urlopen(req, timeout=20).read()
    except Exception as e:
        print(f"could not reach the Worker: {e}", flush=True)


def tunnel_alive():
    """A quick tunnel can die on Cloudflare's side (e.g. after the home internet
    drops) while cloudflared keeps running with the dead address. Ask the Worker
    to try it: this box's own DNS often can't see a fresh tunnel name.
    None = couldn't ask (home internet down), which proves nothing."""
    req = urllib.request.Request(CFG["worker_url"] + "/_check", method="POST",
                                 data=json.dumps({"url": current}).encode(),
                                 headers={"Authorization": f"Bearer {CFG['key']}",
                                          "Content-Type": "application/json",
                                          "User-Agent": "inverter-nuc/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return bool(json.load(r).get("alive"))
    except Exception:
        return None


def report():
    """Check the tunnel every 2 minutes and replace it after 3 failed checks;
    repeat the address every 6 minutes so the Worker knows home is still up."""
    tick, bad = 0, 0
    while True:
        time.sleep(120)
        tick += 1
        if not current:
            continue
        alive = tunnel_alive()
        bad = bad + 1 if alive is False else 0
        if bad >= 3 and proc:
            print("tunnel address stopped working, getting a new one", flush=True)
            bad = 0
            proc.terminate()
        elif tick % 3 == 0:
            post()


def tunnel():
    global current, proc
    while True:
        p = proc = subprocess.Popen(["/usr/local/bin/cloudflared", "tunnel", "--no-autoupdate",
                              "--url", f"http://127.0.0.1:{GATE_PORT}"],
                             stderr=subprocess.PIPE, text=True)
        for line in p.stderr:
            m = URL_RE.search(line)
            if m and m.group(0) != current and not m.group(0).startswith("https://api."):
                current = m.group(0)
                print(f"tunnel up: {current}", flush=True)
                threading.Timer(5, post).start()   # give the tunnel a moment first
        p.wait()
        print("tunnel closed, restarting", flush=True)
        current = None
        time.sleep(5)


if __name__ == "__main__":
    threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", GATE_PORT), Gate).serve_forever, daemon=True).start()
    threading.Thread(target=report, daemon=True).start()
    tunnel()
