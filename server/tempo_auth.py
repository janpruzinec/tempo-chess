#!/usr/bin/env python3
"""Tempo auth service: checks access codes and lets a signed-in player change their own code.
Runs on 127.0.0.1:8095 behind nginx (auth_request). Codes are stored only as salted SHA-256 prefixes
(the same 32-hex key the login page computes in the browser). Standard library only.

Sessions: a correct code on /check gets a random session token in an HttpOnly cookie (<profile>_session,
chess_session for the owner); only its SHA-256 is stored (TEMPO_SESSIONS, newest 20 per profile). Changing the
code revokes every other session of that profile. The older cookie (<profile>_key = the code hash itself) is
still accepted until TEMPO_LEGACY_UNTIL, except while the profile is locked; the app swaps it for a session
with one POST /session. GET /session tells the login page whether its new cookie arrived.

Brute-force protection: every wrong value a profile sees (code tries on /check, wrong cookies on /auth and the
other endpoints) counts towards that profile, shared across IPs. Only distinct wrong values count, so a stale
cookie that a browser sends with every file request is one failure, not fifty. After MAX_FAILS distinct
failures within WINDOW seconds the profile's /check is locked (429 + Retry-After): LOCK seconds the first
time, doubling with every further lockout up to LOCK_MAX, back to LOCK after a correct code. Session cookies
keep working during a lockout, so a guesser can't lock a signed-in player out of the app; the old key cookie
does not (it is the guessable code hash, so honouring it would leave /auth open as a guessing oracle).
One address (IPv4) or one /64 (IPv6) sending IP_FAILS distinct wrong values within IP_BLOCK seconds is
refused outright for IP_BLOCK seconds. Lockouts and blocks survive a restart (TEMPO_LOCKS).

Usage (who actually opens their site): per profile the first and last day it was opened, and per day how many visits
(a signed-in request after 30 quiet minutes starts a new visit) and how many progress syncs (POST /state: puzzles,
goals, settings). Nothing else: no address, no device, no time of day. Kept in memory and written to TEMPO_USAGE at
most every 5 minutes (at once for a profile's first request of a day); days older than 90 are dropped. The pipeline
reads the file to stop updating profiles nobody opens (server/pipe/usage.py).

Environment overrides (defaults are the production values):
  TEMPO_KEYS   keys file            (/var/lib/tempo/keys.json)
  TEMPO_SESSIONS  session hashes    (<dir of TEMPO_KEYS>/sessions.json)
  TEMPO_LOCKS  lockouts and blocks  (<dir of TEMPO_KEYS>/locks.json)
  TEMPO_LEGACY_UNTIL  unix time after which the old key cookie is refused (0 = accepted, the default)
  TEMPO_STATE  synced-state folder  (<dir of TEMPO_KEYS>/state)
  TEMPO_PUSH   push subscriptions   (<dir of TEMPO_KEYS>/push.json)
  TEMPO_USAGE  opens per profile    (<dir of TEMPO_KEYS>/usage.json)
  TEMPO_PORT   listen port          (8095, always on 127.0.0.1)
  TEMPO_ORIGINS  comma-separated origins allowed to POST (the public site and the origin host)"""
import collections, hashlib, hmac, ipaddress, json, os, re, secrets, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie, CookieError
from urllib.parse import urlsplit

STORE = os.environ.get("TEMPO_KEYS", "/var/lib/tempo/keys.json")
STATE_DIR = os.environ.get("TEMPO_STATE", os.path.join(os.path.dirname(STORE), "state"))  # synced progress/settings per profile
PUSH = os.environ.get("TEMPO_PUSH", os.path.join(os.path.dirname(STORE), "push.json"))  # Web Push subscriptions per profile
USAGE = os.environ.get("TEMPO_USAGE", os.path.join(os.path.dirname(STORE), "usage.json"))  # {profile: {first, last, days: {day: {opens, syncs}}}}
USAGE_FLUSH, USAGE_GAP, USAGE_KEEP = 300, 30 * 60, 90  # seconds between writes; quiet seconds before a new visit; days kept
usage_lock = threading.Lock()
_usage = {"data": None, "dirty": False, "saved": 0.0, "seen": {}, "timer": None}
SESSIONS = os.environ.get("TEMPO_SESSIONS", os.path.join(os.path.dirname(STORE), "sessions.json"))  # profile -> [[sha256(token), created], ...]
LOCKS = os.environ.get("TEMPO_LOCKS", os.path.join(os.path.dirname(STORE), "locks.json"))  # lockouts and blocks, kept across restarts
try:
    LEGACY_UNTIL = int(os.environ.get("TEMPO_LEGACY_UNTIL", "0") or 0)  # unix time; 0 = the old key cookie is still accepted
except ValueError:
    LEGACY_UNTIL = 0
PORT = int(os.environ.get("TEMPO_PORT", "8095"))
HEX = re.compile(r"^[0-9a-f]{32}$")
TOKEN = re.compile(r"^[0-9a-f]{64}$")
SESSION_KEEP, SESSION_AGE = 20, 365 * 86400  # newest sessions kept per profile; cookie lifetime
PROFILE = re.compile(r"^[a-z]{0,20}$")
B64URL = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")
ORIGINS = set(os.environ.get("TEMPO_ORIGINS", "https://tempo.example.com").split(","))  # export-public.sh: origins
PUSH_HOSTS = {"fcm.googleapis.com", "updates.push.services.mozilla.com", "web.push.apple.com"}
PUSH_SUFFIXES = (".push.apple.com", ".notify.windows.com")
STATE_MAX = 2_000_000  # request body and merged document; nginx client_max_body_size must allow this too
STATE_KEYS = 20_000    # keys in one profile's merged state
MAX_FAILS, WINDOW, LOCK, LOCK_MAX = 10, 15 * 60, 15 * 60, 24 * 3600
lock = threading.RLock()      # keys / sessions / state / push files
fail_lock = threading.Lock()  # failure counters
fails = collections.defaultdict(dict)  # profile -> {hash of wrong value: last seen}
locked_until = {}                      # profile -> unix time
lock_level = {}                        # profile -> lockouts in a row (each one doubles the next)
IP_FAILS, IP_BLOCK = 20, 60 * 60          # one address (or IPv6 /64) guessing many keys is blocked outright, even with a right key later
ip_fails = collections.defaultdict(dict)  # address or /64 -> {hash of wrong value: last seen}
ip_blocked = {}                           # address or /64 -> unix time
_sessions = {"sig": None, "data": {}}     # the sessions file as last read


def load():
    with open(STORE) as f:
        return json.load(f)


def save(keys):
    tmp = STORE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(keys, f)
    os.replace(tmp, STORE)


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(tmp, path)


def same(given, want):
    """Constant-time key comparison; a missing key never matches."""
    if not want or not isinstance(want, str) or not isinstance(given, str):
        return False
    return hmac.compare_digest(given.encode("utf-8", "replace"), want.encode("utf-8", "replace"))


def token_hash(token):
    return hashlib.sha256(token.encode("ascii", "replace")).hexdigest()


def sessions():
    """The sessions file (profile -> [[token hash, created], ...]); re-read only when it changed on disk."""
    with lock:
        try:
            st = os.stat(SESSIONS)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        if sig != _sessions["sig"] or sig is None:
            data = {}
            if sig is not None:
                try:
                    with open(SESSIONS) as f:
                        raw = json.load(f)
                    if isinstance(raw, dict):
                        data = {k: [e for e in v if isinstance(e, list) and len(e) == 2 and isinstance(e[0], str)]
                                for k, v in raw.items() if isinstance(v, list)}
                except (OSError, ValueError):
                    data = {}
            _sessions["sig"], _sessions["data"] = sig, data
        return _sessions["data"]


def _save_sessions(data):
    write_json(SESSIONS, data)
    _sessions["sig"] = None  # read back on next use


def session_valid(name, token):
    if not isinstance(token, str) or not TOKEN.match(token):
        return False
    h = token_hash(token)
    return any(e[0] == h for e in sessions().get(name, []))  # h is a hash of the secret, so plain comparison leaks nothing


def issue_session(name):
    """A new session for this profile: returns the token (only its hash is stored), or None if it couldn't be saved."""
    token = secrets.token_hex(32)
    try:
        with lock:
            data = dict(sessions())
            data[name] = (data.get(name, []) + [[token_hash(token), int(time.time())]])[-SESSION_KEEP:]
            _save_sessions(data)
    except OSError as e:
        print(f"SESSIONS not saved: {e}", file=sys.stderr, flush=True)
        return None
    return token


def revoke_sessions(name, keep=None):
    """Forget this profile's sessions, except the one whose token is `keep`. Raises OSError if that can't be saved."""
    h = token_hash(keep) if keep else None
    with lock:
        data = dict(sessions())
        left = [e for e in data.get(name, []) if e[0] == h]
        if left != data.get(name, []):
            data[name] = left
            _save_sessions(data)


def legacy_ok(now=None):
    """Is the old key cookie (the code hash itself) still accepted?"""
    return LEGACY_UNTIL <= 0 or (now or time.time()) < LEGACY_UNTIL


def ip_key(ip):
    """What per-address limits count on: the address for IPv4, the /64 for IPv6 (one customer gets a whole /64)."""
    ip = (ip or "").strip()
    if not ip:
        return ""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return ip[:64]
    if a.version == 6:
        if a.ipv4_mapped:
            return str(a.ipv4_mapped)
        return str(ipaddress.IPv6Network((int(a) >> 64 << 64, 64)))
    return str(a)


def _save_locks(now):
    """Write lockouts and blocks to disk (call with fail_lock held). A failed write only costs persistence."""
    for d in (locked_until, ip_blocked):
        for k in [k for k, t in d.items() if t <= now]:
            del d[k]
    try:
        write_json(LOCKS, {"locked_until": locked_until, "lock_level": lock_level, "ip_blocked": ip_blocked})
    except OSError as e:
        print(f"LOCKS not saved: {e}", file=sys.stderr, flush=True)


def load_locks(now=None):
    """Read lockouts and blocks saved before a restart; expired ones are dropped."""
    now = now or time.time()
    try:
        with open(LOCKS) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    part = lambda k: data.get(k) if isinstance(data.get(k), dict) else {}
    with fail_lock:
        for k, t in part("locked_until").items():
            if num(t) and now < t <= now + LOCK_MAX:
                locked_until[k] = t
        for k, n in part("lock_level").items():
            if isinstance(n, int) and not isinstance(n, bool) and 0 < n <= 64:
                lock_level[k] = n
        for k, t in part("ip_blocked").items():
            if num(t) and now < t <= now + IP_BLOCK:
                ip_blocked[k] = t


def locked(name, now=None):
    """Seconds left on this profile's /check lockout (0 = not locked)."""
    now = now or time.time()
    with fail_lock:
        return max(0, int(locked_until.get(name, 0) - now + 0.999))


def clear_lock_level(name):
    """A correct code: the next lockout starts at LOCK again."""
    with fail_lock:
        if lock_level.pop(name, None) is not None:
            _save_locks(time.time())


def ip_is_blocked(ip, now=None):
    """Seconds left on this address's (or /64's) block; 0 = not blocked."""
    now = now or time.time()
    ip = ip_key(ip)
    with fail_lock:
        return max(0, int(ip_blocked.get(ip, 0) - now + 0.999)) if ip else 0


def record_ip_failure(ip, value, now=None):
    ip = ip_key(ip)
    if not ip:
        return
    now = now or time.time()
    h = hashlib.sha256(("y" + str(value)).encode("utf-8", "replace")).hexdigest()[:16]
    with fail_lock:
        seen = ip_fails[ip]
        for k in [k for k, t in seen.items() if t < now - IP_BLOCK]:
            del seen[k]
        fresh = h not in seen
        seen[h] = now
        if len(ip_fails) > 5000:  # bound memory
            for old in list(ip_fails)[:1000]:
                if old != ip:
                    ip_fails.pop(old, None)
        if fresh and len(seen) >= IP_FAILS:  # a new wrong value past the limit starts or extends the block
            if ip_blocked.get(ip, 0) <= now:
                print(f"IPBLOCK {ip} ({len(seen)} wrong keys)", file=sys.stderr, flush=True)
            ip_blocked[ip] = now + IP_BLOCK
            _save_locks(now)


def record_failure(name, value, now=None):
    """Count one wrong value for this profile; lock /check once MAX_FAILS distinct ones fall inside WINDOW."""
    now = now or time.time()
    h = hashlib.sha256(("x" + str(value)).encode("utf-8", "replace")).hexdigest()[:16]  # never keep the raw value
    with fail_lock:
        seen = fails[name]
        for k in [k for k, t in seen.items() if t < now - WINDOW]:
            del seen[k]
        fresh = h not in seen
        seen[h] = now
        if len(seen) > 1000:  # bound memory under a flood; the oldest entries go first
            for k in sorted(seen, key=seen.get)[: len(seen) - 1000]:
                del seen[k]
        if fresh and len(seen) >= MAX_FAILS:  # a repeated stale cookie neither starts nor extends a lockout
            was = locked_until.get(name, 0) > now
            if not was:
                lock_level[name] = min(lock_level.get(name, 0) + 1, 64)  # each lockout in a row doubles the next
            span = min(LOCK * 2 ** (lock_level.get(name, 1) - 1), LOCK_MAX)
            locked_until[name] = now + span  # continued guessing keeps it locked
            _save_locks(now)
            if not was:
                print(f"LOCKOUT {name or 'owner'} for {span // 60} min ({len(seen)} wrong keys in {WINDOW // 60} min)", file=sys.stderr, flush=True)


def _usage_data():
    if _usage["data"] is None:
        try:
            with open(USAGE) as f:
                d = json.load(f)
            _usage["data"] = d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            _usage["data"] = {}
    return _usage["data"]


def flush_usage(force=True):
    """Write the usage counts if they changed. Never raises: counting visits must not break signing in."""
    with usage_lock:
        _usage["timer"] = None
        if not _usage["dirty"] or _usage["data"] is None:
            return
        try:
            write_json(USAGE, _usage["data"])
            _usage["dirty"], _usage["saved"] = False, time.time()
        except OSError as e:
            print(f"USAGE not saved: {e}", file=sys.stderr, flush=True)


def note_use(name, sync=False, now=None):
    """A signed-in request from this profile: counts a visit (after USAGE_GAP quiet seconds) or a progress sync."""
    try:
        now = now or time.time()
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        write = False
        with usage_lock:
            visit = now - _usage["seen"].get(name, 0) >= USAGE_GAP
            _usage["seen"][name] = now
            if not visit and not sync:
                return  # the usual case (every file of a page load): nothing to count
            d = _usage_data()
            p = d.get(name)
            if not isinstance(p, dict) or not isinstance(p.get("days"), dict):
                p = d[name] = {"first": day, "last": day, "days": {}}
            new_day = day not in p["days"]
            e = p["days"].setdefault(day, {"opens": 0, "syncs": 0})
            if visit or new_day:
                e["opens"] = e.get("opens", 0) + 1
            if sync:
                e["syncs"] = e.get("syncs", 0) + 1
            p["last"] = max(day, p.get("last") or day)
            if new_day:
                cut = time.strftime("%Y-%m-%d", time.gmtime(now - USAGE_KEEP * 86400))
                p["days"] = {k: v for k, v in p["days"].items() if k >= cut}
            _usage["dirty"] = True
            write = new_day or now - _usage["saved"] >= USAGE_FLUSH
            if not write and _usage["timer"] is None:  # nobody may come by again: write what is pending a little later
                t = _usage["timer"] = threading.Timer(USAGE_FLUSH, flush_usage)
                t.daemon = True
                t.start()
        if write:
            flush_usage()
    except Exception as e:  # never in the way of the request
        print(f"usage: {type(e).__name__} {e}", file=sys.stderr, flush=True)


def push_endpoint_ok(endpoint):
    if not isinstance(endpoint, str) or len(endpoint) > 1024:
        return False
    try:
        u = urlsplit(endpoint)
        port = u.port
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    if u.scheme != "https" or u.username or u.password or port not in (None, 443):
        return False
    return host in PUSH_HOSTS or any(host.endswith(s) and len(host) > len(s) for s in PUSH_SUFFIXES)


def clean_subscription(sub):
    """The parts of a PushSubscription the sender needs, or None if it doesn't look like a real one."""
    if not isinstance(sub, dict) or not push_endpoint_ok(sub.get("endpoint")):
        return None
    keys = sub.get("keys")
    if not isinstance(keys, dict):
        return None
    for k in ("p256dh", "auth"):
        v = keys.get(k)
        if not isinstance(v, str) or not v or len(v) > 200 or not B64URL.match(v):
            return None
    exp = sub.get("expirationTime")
    out = {"endpoint": sub["endpoint"], "keys": {"p256dh": keys["p256dh"], "auth": keys["auth"]}}
    if exp is None or (isinstance(exp, (int, float)) and not isinstance(exp, bool)):
        out["expirationTime"] = exp
    return out


def _t(e):
    t = e.get("t", 0) if isinstance(e, dict) else 0
    return t if isinstance(t, (int, float)) and not isinstance(t, bool) else 0


def _json(s):
    try:
        return json.loads(s) if isinstance(s, str) else None
    except (ValueError, RecursionError):
        return None


def merge_learn(a, b):
    """learn-progress: puzzle entries merge one by one (newest t wins); the rest comes from the newer document."""
    pa, pb = _json(a.get("v")), _json(b.get("v"))
    if not isinstance(pa, dict):
        return b
    if not isinstance(pb, dict):
        return a
    ra, rb = pa.get("r") if isinstance(pa.get("r"), dict) else {}, pb.get("r") if isinstance(pb.get("r"), dict) else {}
    r = dict(ra)
    for pid, e in rb.items():
        if pid not in r or _t(e) > _t(r[pid]):
            r[pid] = e
    newer = pb if _t(b) >= _t(a) else pa
    best = [x for x in (pa.get("best"), pb.get("best")) if isinstance(x, (int, float)) and not isinstance(x, bool)]
    doc = {**newer, "r": r}
    if best:
        doc["best"] = max(best)
    return {"v": json.dumps(doc, separators=(",", ":")), "t": max(_t(a), _t(b))}


def merge_state(old, new):
    """Per key, newest t wins (a tie goes to the incoming value). Mirrors the app's own merge in template.html."""
    out = dict(old)
    for k, b in new.items():
        a = out.get(k)
        if not isinstance(a, dict):
            out[k] = b
        elif k == "learn-progress":
            out[k] = merge_learn(a, b)
        elif k == "daily5Days":
            da, db = _json(a.get("v")), _json(b.get("v"))
            days = sorted({str(x) for x in (da if isinstance(da, list) else []) + (db if isinstance(db, list) else [])})[-120:]
            out[k] = {"v": json.dumps(days, separators=(",", ":")), "t": max(_t(a), _t(b))}
        elif k == "dailyDone":
            out[k] = a if str(a.get("v")) > str(b.get("v")) else b
        else:
            out[k] = b if _t(b) >= _t(a) else a
    return out


class H(BaseHTTPRequestHandler):
    timeout = 20  # a client that announces a body and never sends it can't hold a thread forever

    def log_message(self, *a):  # nginx already logs requests
        pass

    def profile(self):
        p = (self.headers.get("X-Profile") or "").strip("/")
        return p if PROFILE.match(p) else None

    def cookie(self, prof, kind):
        """This profile's cookie: kind 'session' (random token) or 'key' (the old one, the code hash)."""
        try:
            c = SimpleCookie(self.headers.get("Cookie") or "")
        except CookieError:
            return ""
        name = f"{prof or 'chess'}_{kind}"
        return c[name].value if name in c else ""

    def set_cookies(self, prof, token=None):
        """Headers that hand out a session cookie (if a token is given) and remove the old key cookie."""
        path = f"/{prof}/" if prof else "/"
        out = [("X-Tempo-Session", "1")]
        if token:
            out.append(("Set-Cookie", f"{prof or 'chess'}_session={token}; Max-Age={SESSION_AGE}; Path={path}; Secure; HttpOnly; SameSite=Lax"))
        out.append(("Set-Cookie", f"{prof or 'chess'}_key=; Max-Age=0; Path={path}; Secure; SameSite=Lax"))
        return out

    def auth(self, prof, keys=None):
        """How is this request signed in: 'session', 'legacy' (old key cookie, while still accepted) or '' (not).
        A present but wrong cookie counts as a failure for the profile and the address."""
        name = prof or "owner"
        want = (keys if keys is not None else load()).get(name)
        ip = self.headers.get("X-Real-IP", "")
        if not want or ip_is_blocked(ip):
            return ""
        token, key = self.cookie(prof, "session"), self.cookie(prof, "key")
        wrong = []
        if token:
            if session_valid(name, token):
                return "session"
            wrong.append(token)
        if key:
            if not same(key, want):
                wrong.append(key)
            elif legacy_ok() and not locked(name):
                return "legacy"
            # else: the right key, no longer (or not right now) accepted. Not a guess, so not counted; the reply
            # is the same 401 a wrong key gets, so it tells a guesser nothing.
        for v in wrong:
            record_failure(name, v)
            record_ip_failure(ip, v)
        return ""

    def signed_in(self, prof, keys=None):
        return bool(self.auth(prof, keys))

    def reply(self, code, body=b"", headers=()):
        self.send_response(code)
        self.send_header("Cache-Control", "no-store")
        for k, v in headers:
            self.send_header(k, v)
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
        name = prof or "owner"
        keys = load()
        want = keys.get(name)
        if self.path.startswith("/auth"):        # every page/file request (nginx auth_request); only 2xx/401/403 allowed here
            ok = self.signed_in(prof, keys)
            if ok:
                note_use(name)
            return self.reply(204 if ok else 401)
        if self.path.startswith("/state"):       # synced progress for a signed-in player
            if not self.signed_in(prof, keys):
                return self.reply(401)
            note_use(name)
            try:
                with open(os.path.join(STATE_DIR, name + ".json"), "rb") as f:
                    return self.reply(200, f.read())
            except OSError:
                return self.reply(200, b'{"state":{},"updated":0}')
        if self.path.startswith("/session"):     # login page: did the session cookie arrive?
            return self.reply(204 if self.signed_in(prof, keys) else 401)
        if self.path.startswith("/check"):       # login page: is this code right?
            ip = self.headers.get("X-Real-IP", "")
            wait = ip_is_blocked(ip)
            if wait:
                return self.reply(429, b'{"error":"locked"}', [("Retry-After", str(wait))])
            wait = locked(name)
            if wait:  # not even a right code gets through, or /check would stay a guessing oracle
                return self.reply(429, b'{"error":"locked"}', [("Retry-After", str(wait))])
            got = self.headers.get("X-Key", "")
            if same(got, want):
                clear_lock_level(name)
                token = issue_session(name)
                if token:
                    return self.reply(204, headers=self.set_cookies(prof, token))
                # the session couldn't be stored: the login page falls back to the old key cookie while that is accepted
                return self.reply(204 if legacy_ok() else 503)
            if want:
                record_failure(name, got)
                record_ip_failure(ip, got)
            return self.reply(401)
        return self.reply(404)

    def post_ok(self):
        """Browser POSTs must come from Tempo itself and be JSON (the app sends application/json everywhere)."""
        origin = self.headers.get("Origin")
        if origin is not None and origin not in ORIGINS:
            self.reply(403)
            return False
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self.reply(415)
            return False
        return True

    def body(self, cap):
        """Parsed JSON body, or None after replying 400/413."""
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.reply(400)
            return None
        if n < 0:
            self.reply(400)
            return None
        if n > cap:
            self.reply(413)
            return None
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, RecursionError):
            self.reply(400)
            return None
        if not isinstance(data, dict):
            self.reply(400)
            return None
        return data

    def do_POST(self):
        prof = self.profile()
        route = next((r for r in ("/push", "/state", "/session", "/code") if self.path.startswith(r)), None)
        if prof is None or not route:
            return self.reply(404)
        if not self.post_ok():
            return
        if route == "/push":
            return self.push(prof)
        if route == "/state":
            return self.save_state(prof)
        if route == "/session":
            return self.upgrade(prof)
        body = self.body(512)
        if body is None:
            return
        old, new = body.get("old", ""), body.get("new", "")
        if not (isinstance(old, str) and isinstance(new, str) and HEX.match(old) and HEX.match(new)):
            return self.reply(400)
        name = prof or "owner"
        with lock:
            keys = load()
            how = self.auth(prof, keys)
            if not how:
                return self.reply(401)
            if not same(old, keys.get(name)):
                record_failure(name, old)
                return self.reply(401)
            # every other device is signed out; this one keeps its session (or gets one, if it still had the old cookie)
            token = None
            try:
                revoke_sessions(name, keep=self.cookie(prof, "session") if how == "session" else None)
                if how != "session":
                    token = issue_session(name)
                    if not token:
                        return self.reply(500)
            except OSError as e:
                print(f"SESSIONS not saved: {e}", file=sys.stderr, flush=True)
                return self.reply(500)
            keys[name] = new
            save(keys)
        return self.reply(200, b'{"ok":true}', self.set_cookies(prof, token))

    def upgrade(self, prof):
        """POST /session: a device signed in with the old key cookie gets a session cookie instead (the app calls this once)."""
        if self.body(512) is None:
            return
        how = self.auth(prof)
        if not how:
            return self.reply(401)
        token = None
        if how != "session":
            token = issue_session(prof or "owner")
            if not token:
                return self.reply(503)  # the old cookie stays, the app tries again next time
        return self.reply(204, headers=self.set_cookies(prof, token))

    def save_state(self, prof):
        name = prof or "owner"
        if not self.signed_in(prof):
            return self.reply(401)
        body = self.body(STATE_MAX)
        if body is None:
            return
        state = body.get("state")
        if not isinstance(state, dict):
            return self.reply(400)
        try:
            updated = int(body.get("updated", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            return self.reply(400)
        incoming = {k: v for k, v in state.items() if isinstance(v, dict) and "v" in v}
        os.makedirs(STATE_DIR, exist_ok=True)
        path = os.path.join(STATE_DIR, name + ".json")
        try:
            with lock:
                try:
                    with open(path) as f:
                        cur = json.load(f)
                except (OSError, ValueError):
                    cur = {}
                old = cur.get("state") if isinstance(cur, dict) and isinstance(cur.get("state"), dict) else {}
                prev = cur.get("updated", 0) if isinstance(cur, dict) else 0
                merged = {"state": merge_state(old, incoming),
                          "updated": max(updated, prev if isinstance(prev, int) else 0)}
                out = json.dumps(merged, separators=(",", ":"))  # ASCII, so characters = bytes
                if len(out) > STATE_MAX or len(merged["state"]) > STATE_KEYS:
                    return self.reply(413)  # nothing is written; what was stored before stays
                write_json(path, merged)
        except (RecursionError, ValueError):
            return self.reply(400)
        note_use(name, sync=True)
        return self.reply(200, ('{"ok":true,' + out[1:]).encode())  # the merged state, for the app to adopt

    def push(self, prof):
        """Save or remove this device's Web Push subscription (signed-in players only)."""
        name = prof or "owner"
        if not self.signed_in(prof):
            return self.reply(401)
        body = self.body(4096)
        if body is None:
            return
        raw, prefs = body.get("subscription"), body.get("prefs", {})
        if raw is not None:
            sub = clean_subscription(raw)
            if not sub:
                return self.reply(400)
            if not (isinstance(prefs, dict) and len(prefs) <= 20
                    and all(isinstance(k, str) and len(k) <= 32 and isinstance(v, bool) for k, v in prefs.items())):
                return self.reply(400)
            endpoint = sub["endpoint"]
        else:
            sub, endpoint = None, body.get("unsubscribe")
            if not push_endpoint_ok(endpoint):
                return self.reply(400)
        with lock:
            try:
                with open(PUSH) as f:
                    data = json.load(f)
            except (OSError, ValueError):
                data = {}
            devices = [d for d in data.get(name, []) if d.get("subscription", {}).get("endpoint") != endpoint]
            if sub:
                devices.append({"subscription": sub, "prefs": dict(prefs)})
            data[name] = devices[-5:]  # a few devices per player at most
            write_json(PUSH, data)
        return self.reply(200, b'{"ok":true}')


def serve(port=PORT):
    return ThreadingHTTPServer(("127.0.0.1", port), H)


load_locks()

if __name__ == "__main__":
    serve().serve_forever()
