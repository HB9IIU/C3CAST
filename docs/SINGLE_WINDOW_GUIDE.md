# One app, one window: how C3CAST does it, and how to build the same in another project

This describes a pattern for a **local web app** (a small server on `127.0.0.1` that the user drives from a browser) that controls something
shared, such as a radio, a camera or a serial port, so that two browser tabs or two launches must never fight over it.
The code samples are Flask and plain JavaScript, taken from C3CAST (`webapp/window_session.py`, `webapp/static/window-session.js`,
`webapp/single_instance.py`, `webapp/app.py`) and made generic. Any server language works; the ideas are what matter.

## 1. What it protects against, in two layers

| Layer | Problem | Solution |
|---|---|---|
| **A. One application per PC** | the user double-clicks the program twice | an OS-wide lock; the second launch exits and may point the user to the first |
| **B. One controlling window per application** | a second tab, a second browser, a reload, a bookmark | a **lease** held by the server: only the page that holds it may act |

Layer B is the interesting one. It must work **across tabs, windows and different browsers** (a Web Lock only works inside one browser), so the
authority is the server. A browser-side lock is added only to make the common case (two tabs of the same browser) answer quickly.

## 2. The idea in one paragraph

Every page load makes a random **token**. The page asks the server to `claim` it. The server hands out **one lease at a time**
(token + expiry, 3 minutes). The owner renews it with a `ping` every 15 seconds and sends it back (`bye`) when the page closes. Every
request that *changes* something carries the token in a header, and the server answers **409** to anyone who is not the owner. A page that
cannot claim the lease shows "already open" and starts nothing. Because the lease expires, a crashed browser or a sleeping PC frees it by
itself.

## 3. The server

### 3.1 The lease (thread-safe, with an injectable clock for tests)

```python
import secrets, threading, time

class WindowLease:
    def __init__(self, ttl=180, clock=time.monotonic):
        self.ttl, self.clock = ttl, clock
        self.lock = threading.Lock()
        self.token, self.until = '', 0

    def claim(self, token):                          # True: now yours (or still yours); False: someone else holds it
        if not isinstance(token, str) or not 16 <= len(token) <= 128:
            return False
        with self.lock:
            now = self.clock()
            if self.token and self.until > now and not secrets.compare_digest(self.token, token):
                return False
            self.token, self.until = token, now + self.ttl
            return True

    def owns(self, token, renew=False):              # renew=True extends the lease (used by the ping only)
        with self.lock:
            valid = bool(self.token and isinstance(token, str) and self.until > self.clock()
                         and secrets.compare_digest(self.token, token))
            if valid and renew:
                self.until = self.clock() + self.ttl
            return valid

    def release(self, token):
        with self.lock:
            if not self.token or not isinstance(token, str) or not secrets.compare_digest(self.token, token):
                return False
            self.token, self.until = '', 0
            return True

    def occupied(self):
        with self.lock:
            return bool(self.token and self.until > self.clock())
```

Notes: compare tokens with `compare_digest`; bound the token length; one global lease object per server process.

### 3.2 The endpoints and the guard (Flask)

```python
WINDOW = WindowLease()
HEADER = 'X-App-Window'
app.config['SINGLE_WINDOW'] = False      # switched on ONLY by the real server start, so unit tests of the app stay simple

@app.before_request
def controlling_window_only():
    if not app.config['SINGLE_WINDOW']:
        return
    if request.path in ('/api/window/claim', '/api/window/state', '/api/bye'):
        return                                           # these three work without owning the lease
    if request.method == 'POST' or request.path in SENSITIVE_GET_PATHS:
        if not WINDOW.owns(request.headers.get(HEADER, '')):
            return jsonify(error='controlled by another window'), 409

@app.post('/api/window/claim')
def window_claim():
    token = (request.get_json(silent=True) or {}).get('token')
    if not WINDOW.claim(token):
        return jsonify(error='already open in another window'), 409
    return jsonify(ok=True, guarded=True)

@app.post('/api/window/ping')                            # the heartbeat: the only call that renews
def window_ping():
    if not WINDOW.owns(request.headers.get(HEADER, ''), renew=True):
        return jsonify(error='this window no longer controls the app'), 409
    return jsonify(ok=True)

@app.get('/api/window/state')                            # for a second LAUNCH to ask: is any window open?
def window_state():
    return jsonify(occupied=WINDOW.occupied())

@app.post('/api/bye')                                    # sent with sendBeacon when the page closes
def bye():
    token = (request.get_json(silent=True) or {}).get('window_token', '')
    WINDOW.release(token)
    return '', 204
```

Rules to keep:
- **Guard every POST** and every GET that reveals or starts control. Reading a harmless status page needs no lease.
- **Only `ping` renews the lease.** If ordinary requests renewed it, a stale tab that still polls could keep it alive for ever.
- The `bye` endpoint must also be exempt: during page close the header cannot be added to a beacon, so the token travels in the body.
- Keep your normal cross-site protection (check `Origin` against `Host`, require JSON on POST). Localhost servers are reachable by any web page.

### 3.3 Layer A: one application per PC

Windows, with a named mutex (error 183 = already exists), plus a small state file so the second launch can find the first one's address:

```python
import ctypes, json, os
from ctypes import wintypes
from pathlib import Path

class MainInstance:
    def __init__(self, name='Local\\MyApp.MainInstance'):
        self.name, self.handle, self.acquired = name, None, True
        self.state = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'MyApp' / 'instance.json'

    def __enter__(self):
        k = self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        k.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        k.CreateMutexW.restype = wintypes.HANDLE
        ctypes.set_last_error(0)
        self.handle = k.CreateMutexW(None, False, self.name)
        self.acquired = ctypes.get_last_error() != 183          # 183 = ERROR_ALREADY_EXISTS
        return self

    def publish(self, url):                                       # the running instance records where it listens
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(json.dumps({'pid': os.getpid(), 'url': url}), encoding='utf-8')

    def existing_url(self):                                       # only accept http://127.0.0.1:<digits>
        try:
            url = json.loads(self.state.read_text(encoding='utf-8')).get('url', '')
            return url if url.startswith('http://127.0.0.1:') and url.split(':')[-1].isdigit() else ''
        except (OSError, ValueError):
            return ''

    def __exit__(self, *_):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
```

Start-up logic: if the mutex is already held, print "already running", ask the first instance `GET /api/window/state`, and **open the browser only
if no window is open** (`occupied == False`), then exit. Never start a second server. On Linux and macOS use a lock file with `fcntl.flock`
or bind a fixed local port instead of a mutex.

## 4. The page

### 4.1 Make sure nothing runs before the lease is won

A blocked page must not start players, timers or polling. So the application's own JavaScript is **not** executed at load: it sits inside a
`<script type="text/plain">` block, and a small bootstrap runs it only after the lease is claimed. The body starts hidden:

```html
<body class="window-pending">
  ...page markup...
  <script id="window-config" type="application/json">{{ {'guarded': single_window, 'before': [], 'after': [], 'version': app_version}|tojson }}</script>
  <script id="app-code" type="text/plain"> /* the page's normal JavaScript lives here */ </script>
  <script src="/static/window-session.js"></script>
</body>
```
```css
.window-pending > .wrap { visibility: hidden; }     /* revealed by the bootstrap after the claim */
```
`before` and `after` are optional lists of extra scripts to load before and after the main code.

### 4.2 The bootstrap, step by step

1. `token = crypto.randomUUID()`, new for every page load (so a reload is a new claim, which is fine).
2. **Same browser:** `navigator.locks.request('app-console', {ifAvailable: true}, own)`. If the lock is taken, show the blocked page at once. Hold the
   lock for as long as the page lives, by returning a promise that is resolved on close. If `navigator.locks` does not exist, skip this step: the server still protects.
3. **Any browser:** `POST /api/window/claim` with the token. On `409`, **retry up to 4 times, 250 ms apart**, because after a reload the old page's
   `bye` may arrive a moment after the new page's claim. Still `409`: show the blocked page.
4. Won: wrap `window.fetch` so every same-origin request carries `X-App-Window: <token>`, start the heartbeat (`POST /api/window/ping` every 15 s;
   a `409` answer means the lease was lost, so `location.reload()`), run the page code, remove `window-pending`.
5. On `pagehide`: stop the heartbeat, `navigator.sendBeacon('/api/bye', Blob([JSON.stringify({window_token: token})], {type: 'application/json'}))`, release the Web Lock.
6. On `pageshow` with `event.persisted` (the browser's back-forward cache): if the page had already said goodbye, `location.reload()`.

```js
(() => {
  const token = crypto.randomUUID();
  const originalFetch = window.fetch.bind(window);
  let active = false, leaving = false, heartbeat = null, releaseLock = () => {};

  function blocked(message) {                       // replace the page with a plain notice and a retry button
    document.body.classList.remove('window-pending');
    const main = document.createElement('main'); main.className = 'window-blocked';
    const h = document.createElement('h1'); h.textContent = 'The app is already open';
    const p = document.createElement('p'); p.textContent = message || 'Use the window that is already open. This window has not started anything.';
    const b = document.createElement('button'); b.textContent = 'Try again'; b.onclick = () => location.reload();
    main.append(h, p, b); document.body.replaceChildren(main);
  }

  function release() {
    if (!active) return;
    active = false; leaving = true; clearInterval(heartbeat);
    navigator.sendBeacon('/api/bye', new Blob([JSON.stringify({window_token: token})], {type: 'application/json'}));
    releaseLock();
  }
  addEventListener('pagehide', release);
  addEventListener('pageshow', e => { if (e.persisted && leaving) location.reload(); });

  async function claim() {
    for (let i = 0; i < 4; i++) {
      const r = await originalFetch('/api/window/claim', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({token})});
      if (r.ok) return true;
      if (r.status !== 409) throw new Error('Cannot contact the app');
      if (i < 3) await new Promise(r => setTimeout(r, 250));
    }
    return false;
  }

  async function activate() {
    active = true;
    window.fetch = (input, init = {}) => {                       // add the token to every same-origin request
      const url = new URL(input instanceof Request ? input.url : input, location.href);
      if (url.origin !== location.origin) return originalFetch(input, init);
      const headers = new Headers(init.headers || (input instanceof Request ? input.headers : undefined));
      headers.set('X-App-Window', token);
      return originalFetch(input, {...init, headers});
    };
    let pinging = false;
    heartbeat = setInterval(async () => {
      if (pinging || !active) return;
      pinging = true;
      try { if ((await window.fetch('/api/window/ping', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'})).status === 409) location.reload(); }
      catch (_) { /* server gone: the app's own handling takes over */ }
      finally { pinging = false; }
    }, 15000);
    const code = document.createElement('script'); code.textContent = document.getElementById('app-code').textContent; document.body.append(code);
    document.body.classList.remove('window-pending');
  }

  async function run() {
    const own = async lock => {
      if (!lock) { blocked(); return; }
      if (!await claim()) { blocked(); return; }
      await new Promise((resolve, reject) => { releaseLock = resolve; activate().catch(reject); });   // holds the Web Lock until the page closes
    };
    if (navigator.locks) await navigator.locks.request('app-console', {ifAvailable: true}, own);
    else await own(true);
  }
  run().catch(error => { release(); blocked(error.message + '. Reload this window to retry.'); });
})();
```

## 5. Optional: end the app when its window is gone

C3CAST also quits (and stops any transmission) when the last window is closed. It uses the same events: a `bye` starts a 10-second grace
timer, and any request from the **owner** cancels it (a reload or a link inside the app comes back within seconds). If the owner is silent for
3 minutes (a crashed browser, a sleeping PC) the app quits. A page that does not own the lease must **not** count as "someone is looking",
otherwise a blocked tab would keep the app alive. Implementation: a `seen` timestamp updated in a `before_request` hook only when `WINDOW.owns(token)` is true.

## 6. Pitfalls that cost time

- **Reload looks like a second window.** The old page's `bye` and the new page's `claim` race. The 4 × 250 ms retry in step 3 is what fixes it; do not remove it.
- **Every navigation inside the app is a new page load**, so it releases and claims again. That is intended; keep the pages light so it takes milliseconds.
- **`sendBeacon` sends no custom headers**, so the token goes in the JSON body, and the Blob needs `type: 'application/json'` or your "JSON only" check rejects it.
- **TTL much larger than the heartbeat** (180 s against 15 s). Background tabs are throttled by browsers to about one timer a minute; a short TTL would steal the lease from a tab the user merely minimised.
- **Do not renew on ordinary requests**, only on `ping`.
- **Turn the guard on only in the real server start** (`SINGLE_WINDOW = True`). Tests of the app can then call endpoints without a token.
- **The unguarded endpoints are exactly three** (`claim`, `state`, `bye`). Review them as the whole attack surface of this feature.
- **This is not a security boundary.** It prevents accidents, not an attacker on the same PC. Keep the Origin/JSON checks for the real protection.

## 7. How to test it

Unit tests for the lease with a fake clock: claim, second claim refused, same token re-claims, expiry frees it, `ping` renews, `release` with a wrong token does nothing, bad token types and lengths refused.

Browser tests (Playwright or similar), as in `tools/check_single_window.py`:
1. First page loads and is visible.
2. A second tab of the same browser shows the blocked notice, creates no players or iframes, and its POST requests get **409**.
3. A second browser (a separate context) is blocked by the server lease alone.
4. Closing the blocked tab does nothing to the owner.
5. Reloading the owner works (the retry covers the race), and a stale page's "stop" request is refused with 409.
6. Navigating to another page inside the app works and shows no blocked notice.
7. A second process taking the OS-wide lock reports "not acquired"; after the first exits, a new one acquires it.

## 8. Checklist for the new project

- [ ] `WindowLease` and the four endpoints, with the guard exempting only `claim`, `state` and `bye`
- [ ] The app's JavaScript moved into a `text/plain` block, run by the bootstrap after the claim
- [ ] `body.window-pending` hidden by CSS until the claim succeeds
- [ ] Token header on every same-origin request, heartbeat every 15 s, TTL 180 s, `409` means reload
- [ ] `pagehide` sends `bye`; `pageshow` with `persisted` reloads; Web Lock as a fast path
- [ ] A blocked page that starts nothing and offers "Try again"
- [ ] Layer A (OS lock plus state file) and "open the browser only if no window is open"
- [ ] `SINGLE_WINDOW` switched on only in the real server start
- [ ] The tests above
