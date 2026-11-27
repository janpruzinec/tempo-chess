#!/usr/bin/env python3
"""Tempo auth service: checks access codes and lets a signed-in player change their own code.
Runs on 127.0.0.1:8095 behind nginx (auth_request). Codes are stored only as salted SHA-256 prefixes
(the same 32-hex key the login page computes in the browser). Standard library only."""
import json, os, re, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie

STORE = os.environ.get("TEMPO_KEYS", "/var/lib/tempo/keys.json")
HEX = re.compile(r"^[0-9a-f]{32}$")
PROFILE = re.compile(r"^[a-z]{0,20}$")
lock = threading.Lock()

def load():
    with open(STORE) as f:
        return json.load(f)

def save(keys):
    tmp = STORE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(keys, f)
    os.replace(tmp, STORE)

class H(BaseHTTPRequestHandler):
    def log_message(self, *a):  # nginx already logs requests
        pass

    def profile(self):
        p = (self.headers.get("X-Profile") or "").strip("/")
        return p if PROFILE.match(p) else None

    def cookie_key(self, prof):
        c = SimpleCookie(self.headers.get("Cookie") or "")
        name = f"{prof}_key" if prof else "chess_key"
        return c[name].value if name in c else ""

    def reply(self, code, body=b""):
        self.send_response(code)
        self.send_header("Cache-Control", "no-store")
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        prof = self.profile()
        if prof is None:
            return self.reply(400)
        keys = load()
        want = keys.get(prof or "owner")
        if self.path.startswith("/auth"):        # every page/file request (nginx auth_request)
            return self.reply(204 if want and self.cookie_key(prof) == want else 401)
        if self.path.startswith("/check"):       # login page: is this code right?
            return self.reply(204 if want and self.headers.get("X-Key", "") == want else 401)
        return self.reply(404)

    def do_POST(self):
        prof = self.profile()
        if prof is None or not self.path.startswith("/code"):
            return self.reply(404)
        try:
            n = min(int(self.headers.get("Content-Length", "0")), 512)
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self.reply(400)
        old, new = body.get("old", ""), body.get("new", "")
        if not (HEX.match(old) and HEX.match(new)):
            return self.reply(400)
        with lock:
            keys = load()
            name = prof or "owner"
            if keys.get(name) != old or self.cookie_key(prof) != old:
                return self.reply(401)
            keys[name] = new
            save(keys)
        return self.reply(200, b'{"ok":true}')

if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8095), H).serve_forever()
