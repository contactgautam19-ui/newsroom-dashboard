"""Echo — newsroom intelligence dashboard — FastAPI app.

Endpoints:
  GET  /                     dashboard UI
  GET  /api/stream           SSE: rundown | tweet | velocity_event | system_status
  GET  /api/rundown          current ranked stories with score breakdowns
  GET  /api/tweets           recent kept tweets per column
  GET  /api/velocity         recent velocity events
  GET  /api/briefings/latest most recent hourly brief (HTML)
  POST /api/ingest           manual ingest cycle (debug)
  POST /api/brief            generate + send brief now (debug)
  POST /api/sim/spike        trigger simulated viral spike on the top story (demo)
"""

import asyncio
import hashlib
import json
import logging
import os
import re
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, Body, FastAPI, HTTPException, Request
from fastapi.responses import (HTMLResponse, JSONResponse, RedirectResponse,
                               StreamingResponse)
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from app import broker, config, db, events, guest, scheduler
from app.news import ingest
from app.x.pipeline import pipeline, seed_handles_table

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("newsroom")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    seeded = seed_handles_table()
    log.info("seeded %d handles", seeded)
    pipeline.load_handles()
    events.bind_loop(asyncio.get_running_loop())
    if config.IS_SERVERLESS:
        # No background threads on Vercel: the scheduler and warm executors are
        # skipped. Refresh loops are driven by the /api/cron/* endpoints (and
        # the client auto-refresh) instead. init_db + seeding above are cheap
        # and idempotent (IF NOT EXISTS + upserts), so they stay.
        log.info("serverless mode: scheduler + warm cycles disabled")
        yield
        return
    scheduler.start()
    # first boot with an empty board: pull a cycle immediately
    with db.connect() as con:
        empty = con.execute("SELECT COUNT(*) c FROM stories").fetchone()["c"] == 0
    if empty:
        asyncio.get_running_loop().run_in_executor(None, ingest.run_ingest_cycle)
    # warm the live rival-TV monitor so chips/keywords are ready at startup
    from app.news import live_monitor, onair
    asyncio.get_running_loop().run_in_executor(None, live_monitor.run_live_cycle)
    asyncio.get_running_loop().run_in_executor(None, onair.run_onair_cycle)
    yield
    scheduler.shutdown()


app = FastAPI(title="Echo", lifespan=lifespan)


@app.exception_handler(ValidationError)
async def _bad_request(request: Request, exc: ValidationError):
    """A request body that does not fit its schema is refused, not guessed at."""
    first = exc.errors()[0] if exc.errors() else {}
    where = ".".join(str(x) for x in first.get("loc", ()))
    return JSONResponse({"ok": False, "error": "That request was not valid"
                         + (f" ({where})." if where else ".")}, status_code=422)


# --------------------------------------------------------------------------
# Shared passcode gate (active only when PASSCODE is set — local dev unaffected)
# --------------------------------------------------------------------------
def _passcode_hash() -> str:
    return hashlib.sha256(config.PASSCODE.encode()).hexdigest()


# paths reachable without the cookie: the login flow, static assets, and the
# cron endpoints (which carry their own secret)
# unsubscribe is exempt on purpose: it arrives from an inbox, carries its own
# signed token, and an opt-out behind a login is not an opt-out
_AUTH_EXEMPT_PREFIXES = ("/login", "/api/login", "/static/", "/api/cron/", "/guest",
                         "/api/guest/", "/landing", "/api/alerts/unsubscribe")
# guests get a demo, not the keys: GET everywhere except the blocked paths, plus
# the POSTs below. Free actions (board refresh, alert scan, keyless on-air poll)
# are open; the paid ones are metered per guest — see guest.QUOTAS.
_GUEST_POST_ALLOW = ("/api/guest/", "/api/ingest", "/api/alerts/scan",
                     "/api/live-coverage/refresh", "/api/x/refresh", "/api/npro/",
                     "/api/hyper/scan", "/api/track")
# the notebook holds the newsroom's own notes and scripts: not for demo guests
_GUEST_BLOCK = ("/api/settings", "/api/sim/", "/api/guests", "/api/npro/records",
                "/api/alerts/mail/")
# metered guest POSTs: path prefix -> quota kind. Context and the intelligence
# panel fire automatically alongside these, so they are not counted twice.
_GUEST_METERED = (("/api/x/refresh", "x"), ("/api/npro/open", "ai"),
                  ("/api/npro/chat", "ai"), ("/api/npro/retrieve", "ai"),
                  ("/api/npro/generate", "ai"), ("/api/npro/action", "ai"),
                  ("/api/npro/note", "ai"))
# these ride along with a metered call and cost nothing extra, but they stop
# with it: once a guest's N-Pro allowance is spent they answer 429 too
_GUEST_GATED = ("/api/npro/brief", "/api/npro/intelligence", "/api/npro/trace",
                "/api/npro/context")
_WRITE_RE = re.compile(r"^/api/stories/[0-9]+/write$")


def _guest_quota_block(path: str, email: str):
    """Spend the guest's quota for a metered path; a response when it is gone.
    The body carries every field the calling screens read, so each one shows
    the limit message instead of breaking."""
    kind = next((k for p, k in _GUEST_METERED if path.startswith(p)), None)
    if kind is None and _WRITE_RE.match(path):
        kind = "ai"
    if kind is None:
        if (any(path.startswith(p) for p in _GUEST_GATED)
                and guest.remaining(email).get("ai", 1) <= 0):
            return JSONResponse({"ok": False, "error": "demo limit reached",
                                 "summary": "", "traces": [], "items": []},
                                status_code=429)
        return None
    message = guest.consume(email, kind)
    if message is None:
        return None
    return JSONResponse({"ok": False, "limit_reached": True, "error": message,
                         "answer": message, "summary": message, "result": message,
                         "retrieved": [], **guest.remaining(email)}, status_code=429)


@app.middleware("http")
async def passcode_gate(request: Request, call_next):
    if not config.PASSCODE:
        return await call_next(request)  # no-op when unset (local dev)
    path = request.url.path
    if any(path == p or path.startswith(p) for p in _AUTH_EXEMPT_PREFIXES):
        return await call_next(request)
    if request.cookies.get("nk_auth") == _passcode_hash():
        return await call_next(request)
    g = guest.parse_token(request.cookies.get(guest.COOKIE))
    if g:
        allowed_post = (any(path.startswith(p) for p in _GUEST_POST_ALLOW)
                        or _WRITE_RE.match(path))
        if (any(path.startswith(p) for p in _GUEST_BLOCK)
                or (request.method != "GET" and not allowed_post)):
            return JSONResponse({"error": "read-only guest"}, status_code=403)
        if request.method == "POST":
            blocked = _guest_quota_block(path, g["email"])
            if blocked is not None:
                return blocked
        request.state.guest = g
        return await call_next(request)
    # unauthenticated: JSON 401 for API calls; a stranger at the front door
    # gets the public landing page; any other page goes to /login
    if path.startswith("/api/"):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if path == "/":
        # "/" answers differently for a stranger (landing page) and for someone
        # signed in (the dashboard), so it must never be cached: a cached copy
        # of the landing page was being served back to people who had just
        # signed in, leaving them on the landing page.
        return landing_page(shared=False)
    return RedirectResponse("/login", status_code=302)


_LOGIN_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#05080F"><title>Echo | Editor login</title><link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin><link href="https://fonts.googleapis.com/css2?family=Geist:wght@400;500;600&family=Newsreader:opsz,wght@6..72,400&display=swap" rel="stylesheet">
<style>
  body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#05080F;color:#EEF1F6;font-family:Geist,-apple-system,Segoe UI,Arial,sans-serif;-webkit-font-smoothing:antialiased}
  .card{background:#0E1624;border:1px solid #1B2636;border-radius:18px;padding:38px 36px;width:340px;max-width:calc(100vw - 32px);box-sizing:border-box;text-align:center}
  .brand{display:flex;align-items:center;justify-content:center;gap:10px;margin-bottom:10px;font-family:Newsreader,Georgia,serif;font-size:30px;letter-spacing:-.02em;color:inherit;text-decoration:none}
  .brand i{width:11px;height:11px;border-radius:50%;background:#E5383B;box-shadow:0 0 0 5px rgba(229,56,59,.18)}
  .sub{font-size:13px;line-height:1.5;color:#8C9AB0;margin:0 0 24px}
  input{width:100%;box-sizing:border-box;padding:13px 16px;border:1px solid #2A384D;border-radius:999px;font:inherit;font-size:15px;background:#0A101B;color:#EEF1F6;margin-bottom:12px;text-align:center}
  input:focus{outline:2px solid #FF6B6B;outline-offset:2px}
  button{width:100%;padding:13px;border:0;border-radius:999px;background:#E5383B;color:#fff;font:inherit;font-size:15px;font-weight:600;cursor:pointer;transition:background .2s}
  button:hover{background:#FF6B6B}
  .err{color:#FF8A8A;font-size:13px;margin-top:12px;height:16px}
  .alt{display:block;margin-top:16px;font-size:13px;color:#8C9AB0;text-decoration:none}.alt b{color:#EEF1F6;font-weight:600}
</style></head>
<body>
<div class="card">
  <a class="brand" href="/"><i></i>Echo</a>
  <p class="sub">Listens to social chatter, wire services and breaking news cycles.</p>
  <input id="pc" type="password" placeholder="Passcode" autofocus aria-label="Passcode">
  <button id="go">Enter Echo</button>
  <div id="err" class="err"></div>
  <a class="alt" href="/guest">Here for a demo? <b>Get guest access →</b></a>
</div>
<script>
const inp=document.getElementById('pc'),err=document.getElementById('err');
async function submit(){
  err.textContent='';
  const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({passcode:inp.value})});
  const d=await r.json();
  if(d.ok){location.href='/?in='+Date.now();}else{err.textContent='Wrong passcode';inp.value='';inp.focus();}
}
document.getElementById('go').onclick=submit;
inp.addEventListener('keydown',e=>{if(e.key==='Enter')submit();});
</script>
</body></html>"""


@app.get("/landing", response_class=HTMLResponse)
def landing_page(shared: bool = True):
    """Public marketing page. Also what an unauthenticated visitor sees at /.
    ``shared`` = safe to cache: true at /landing, which is the same for everyone."""
    html = (config.STATIC_DIR / "landing.html").read_text(encoding="utf-8")
    cache = "public, max-age=300" if shared else "no-store"
    return HTMLResponse(html, headers={"Cache-Control": cache, "Vary": "Cookie"})


@app.get("/login", response_class=HTMLResponse)
def login_page():
    return _LOGIN_HTML


_GUEST_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#05080F"><title>Echo | Demo access</title><link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin><link href="https://fonts.googleapis.com/css2?family=Geist:wght@400;500;600&family=Newsreader:opsz,wght@6..72,400&display=swap" rel="stylesheet">
<style>
  body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#05080F;font-family:Geist,-apple-system,Segoe UI,Arial,sans-serif;color:#EEF1F6;-webkit-font-smoothing:antialiased}
  .card{background:#0E1624;border:1px solid #1B2636;border-radius:18px;padding:36px;width:400px;max-width:calc(100vw - 32px);box-sizing:border-box}
  .brand{display:flex;align-items:center;gap:10px;margin-bottom:8px}.brand i{width:11px;height:11px;border-radius:50%;background:#E5383B;box-shadow:0 0 0 5px rgba(229,56,59,.18);display:inline-block}
  .brand b{font-family:Newsreader,Georgia,serif;font-weight:400;font-size:30px;letter-spacing:-.02em}.sub{font-size:13px;line-height:1.5;color:#8C9AB0;margin:0 0 18px}
  label{display:block;font-size:12px;color:#8C9AB0;margin:12px 0 5px}
  input{width:100%;box-sizing:border-box;padding:12px 14px;border:1px solid #2A384D;border-radius:12px;font:inherit;font-size:15px;background:#0A101B;color:#EEF1F6}
  input:focus{outline:2px solid #FF6B6B;outline-offset:2px}
  button{width:100%;margin-top:18px;padding:13px;border:0;border-radius:999px;background:#E5383B;color:#fff;font:inherit;font-size:15px;font-weight:600;cursor:pointer;transition:background .2s}
  button:hover{background:#FF6B6B}button[disabled]{opacity:.6;cursor:wait}
  .err{color:#FF8A8A;font-size:13px;margin-top:10px;min-height:16px}.note{font-size:12.5px;color:#8C9AB0;margin-top:14px;line-height:1.5}
  .code{font-family:Consolas,Menlo,monospace;font-size:24px;letter-spacing:.3em;text-align:center}
  .hidden{display:none}.link{background:none;color:#B3BFD0;font-weight:500;font-size:13px;margin-top:10px;padding:0}.link:hover{background:none;color:#EEF1F6}
  .ask{margin-top:18px;background:#0A101B;border:1px solid #2A384D;border-radius:12px;padding:13px 14px}
  .ask label{display:flex;align-items:flex-start;gap:10px;margin:0;cursor:pointer;color:#EEF1F6;font-size:13.5px;line-height:1.45}
  .ask input{width:17px;height:17px;flex:0 0 auto;margin:1px 0 0;accent-color:#E5383B;cursor:pointer}
  .ask p{margin:7px 0 0 27px;font-size:12px;color:#8C9AB0;line-height:1.5}
</style></head>
<body>
<div class="card">
  <div class="brand"><i></i><b>Echo</b></div>
  <p class="sub" style="margin-bottom:8px">Listens to social chatter, wire services and breaking news cycles.</p>
  <p class="sub">Demo access. A one-time code goes to your email.</p>
  <p id="ended" class="sub hidden" style="background:#2A2010;color:#F6C777;padding:10px 12px;border-radius:10px">Your 15-minute demo session has ended. Thanks for taking a look — contact Gautam for extended access.</p>
  <form id="f1">
    <label>Your name</label><input id="name" autocomplete="name" required maxlength="80">
    <label>Work email</label><input id="email" type="email" autocomplete="email" required maxlength="160">
    <label>Organisation <span style="color:#5E6B80">(optional)</span></label><input id="org" autocomplete="organization" maxlength="120">
    <button id="b1" type="submit">Email me a code</button>
    <div id="e1" class="err"></div>
    <p class="note">Demo sessions last __SESSION_MINUTES__ minutes: the live board, alerts and on-air monitor, Hyper Search, N-Pro scripting, and up to 3 live X pulls. Settings and publishing stay locked. Gautam is notified when you enter.</p>
  </form>
  <form id="f2" class="hidden">
    <p class="sub" id="sent"></p>
    <label>6-digit code</label><input id="code" class="code" inputmode="numeric" pattern="[0-9]*" maxlength="6" autocomplete="one-time-code" required>
    <div class="ask">
      <label><input type="checkbox" id="alerts"><span>Email me breaking alerts</span></label>
      <p>When Echo spots a major story on the wires, it emails you — the headline, how many outlets have it, and why it was flagged. A few a day on a busy news cycle, and every one has a one-click stop link.</p>
    </div>
    <button id="b2" type="submit">Enter Echo</button>
    <div id="e2" class="err"></div>
    <button type="button" class="link" id="again">Didn't get it? Send another code</button>
  </form>
</div>
<script>
const $=id=>document.getElementById(id);
const src=new URLSearchParams(location.search).get('src')||'direct';
if(new URLSearchParams(location.search).get('ended'))$('ended').classList.remove('hidden');
async function post(url,body){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});let d={};try{d=await r.json();}catch{}return {ok:r.ok&&d.ok,d};}
$('f1').onsubmit=async e=>{e.preventDefault();$('e1').textContent='';$('b1').disabled=true;
  const {ok,d}=await post('/api/guest/request',{name:$('name').value,email:$('email').value,org:$('org').value,source:src});
  $('b1').disabled=false;
  if(!ok){$('e1').textContent=d.error||'Something went wrong.';return;}
  $('sent').textContent='Code sent to '+$('email').value.trim()+' from contactgautam19@gmail.com, subject \u201cYour Echo demo access code\u201d. If it is not in your inbox within a minute, look in Spam and Promotions.';
  if(d.dev_code){$('code').value=d.dev_code;}
  $('f1').classList.add('hidden');$('f2').classList.remove('hidden');$('code').focus();};
$('f2').onsubmit=async e=>{e.preventDefault();$('e2').textContent='';$('b2').disabled=true;
  const {ok,d}=await post('/api/guest/verify',{email:$('email').value,code:$('code').value,alerts:$('alerts').checked});
  $('b2').disabled=false;
  if(!ok){$('e2').textContent=d.error||'Wrong code.';$('code').select();return;}
  location.href='/?in='+Date.now()+'#stories';};
$('again').onclick=()=>{$('f2').classList.add('hidden');$('f1').classList.remove('hidden');};
</script>
</body></html>"""


@app.get("/guest", response_class=HTMLResponse)
def guest_page():
    # Substituted rather than hardcoded: the page told visitors 15 minutes
    # for as long as the constant said 30, and a sign-in page that misstates
    # how long you get is the first thing a visitor catches you on.
    return _GUEST_HTML.replace("__SESSION_MINUTES__", str(guest.SESSION_MINUTES))


@app.post("/api/guest/request")
def guest_request(request: Request, tasks: BackgroundTasks, payload: dict = Body(...)):
    try:
        result = guest.request_code(payload.get("name", ""), payload.get("email", ""),
                                    payload.get("org", ""), payload.get("source", ""),
                                    request.headers.get("user-agent", ""))
    except guest.GuestError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    # Start the cycle now, not when they land. A visitor spends 30–120 seconds
    # fetching this code from their inbox; a cold cycle takes about the same.
    # Spending the two in parallel is the difference between a demo that opens
    # on a full board and one that opens on a spinner. Skips itself if the
    # board is already fresh.
    tasks.add_task(ingest.warm_if_stale, 10)
    return result


@app.post("/api/guest/verify")
def guest_verify(request: Request, tasks: BackgroundTasks, payload: dict = Body(...)):
    try:
        visitor = guest.verify_code(payload.get("email", ""), payload.get("code", ""),
                                    request.headers.get("user-agent", ""),
                                    alerts=bool(payload.get("alerts")))
    except guest.GuestError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    # A correct code is the strongest "a real person is about to look at this"
    # signal the app gets, and it is seconds ahead of them landing. Warming on
    # "/" alone could never cover them: the gate answers "/" with the landing
    # page for anyone without a session, so the dashboard route is not reached
    # until they already have one. Bots cannot reach this, which is why the
    # warm hangs off here rather than off the public landing page.
    tasks.add_task(ingest.warm_on_visit)
    resp = JSONResponse({"ok": True, "name": visitor.get("name", "")})
    resp.set_cookie(guest.COOKIE, guest.make_token(visitor["email"], visitor.get("name", "")),
                    max_age=guest.SESSION_MINUTES * 60, httponly=True, samesite="lax",
                    secure=config.IS_SERVERLESS)
    return resp


@app.get("/api/me")
def whoami(request: Request):
    """Who is looking: the editor (passcode cookie) or a read-only guest."""
    if not config.PASSCODE or request.cookies.get("nk_auth") == _passcode_hash():
        return {"role": "editor"}
    g = getattr(request.state, "guest", None)
    if g:
        return {"role": "guest", "name": g["name"], "email": g["email"],
                "quota": guest.remaining(g["email"]), "expires_at": g["exp"]}
    return {"role": "anonymous"}


@app.get("/api/guests")
def guests_list(request: Request):
    if getattr(request.state, "guest", None):
        return JSONResponse({"error": "read-only guest"}, status_code=403)
    return {"visitors": guest.list_visitors()}


@app.post("/api/login")
def do_login(payload: dict = Body(...)):
    if config.PASSCODE and payload.get("passcode") == config.PASSCODE:
        resp = JSONResponse({"ok": True})
        resp.set_cookie(
            "nk_auth", _passcode_hash(), max_age=60 * 60 * 24 * 30,
            httponly=True, samesite="lax", secure=config.IS_SERVERLESS,
        )
        return resp
    return JSONResponse({"ok": False}, status_code=401)


@app.get("/api/stream")
async def stream():
    if config.IS_SERVERLESS:
        # No long-lived connections on Vercel: the client falls back to polling.
        return JSONResponse({"disabled": True}, status_code=404)
    q = events.subscribe()

    async def gen():
        # snapshot on connect so a fresh client paints immediately
        yield events.sse_format({"type": "rundown", "data": ingest.get_rundown()})
        yield events.sse_format({"type": "system_status",
                                 "data": {"x_layer": pipeline.active_layer}})
        try:
            while True:
                try:
                    event = await asyncio.wait_for(q.get(), timeout=25)
                    yield events.sse_format(event)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            events.unsubscribe(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@app.get("/api/rundown")
def rundown():
    return ingest.get_rundown()


@app.get("/api/tweets")
def tweets(limit: int = 40):
    with db.connect() as con:
        rows = con.execute(
            "SELECT * FROM tweets WHERE discarded=0 ORDER BY created_at DESC LIMIT ?",
            (limit * 3,),
        ).fetchall()
    return db.rows_to_dicts(rows)


@app.get("/api/sources")
def news_sources():
    from app.news.sources import load_sources
    return load_sources(active_only=False)


_UNSUB_PAGE = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Echo | Breaking alerts</title>
<style>
  body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
       background:#05080F;color:#EEF1F6;font-family:-apple-system,Segoe UI,Arial,sans-serif}}
  .card{{background:#0E1624;border:1px solid #1B2636;border-radius:18px;padding:34px;
         width:420px;max-width:calc(100vw - 32px);box-sizing:border-box}}
  .brand{{display:flex;align-items:center;gap:10px;margin-bottom:16px}}
  .brand i{{width:11px;height:11px;border-radius:50%;background:#E5383B;display:inline-block}}
  .brand b{{font-size:26px;font-weight:500;letter-spacing:-.02em}}
  h1{{font-size:18px;margin:0 0 10px;font-weight:600}}
  p{{font-size:13.5px;line-height:1.6;color:#8C9AB0;margin:0 0 10px}}
  a{{color:#B3BFD0}}
</style></head>
<body><div class="card">
  <div class="brand"><i></i><b>Echo</b></div>
  <h1>{heading}</h1>
  <p>{body}</p>
</div></body></html>"""


@app.get("/api/alerts/unsubscribe", response_class=HTMLResponse)
def alerts_unsubscribe(e: str = "", t: str = ""):
    """One click from the email, no login. The token is signed, so a stranger
    cannot unsubscribe somebody else by guessing their address."""
    from app import alerts_mail
    if alerts_mail.unsubscribe(e, t):
        return _UNSUB_PAGE.format(
            heading="Breaking alerts are off",
            body="You won't get any more breaking-news emails from Echo. "
                 "Nothing else changes — demo access still works the same way.")
    return _UNSUB_PAGE.format(
        heading="That link didn't work",
        body="It may have been truncated by your mail client. Reply to the alert "
             "and Gautam will take you off the list.")


@app.get("/api/alerts/mail/enabled")
def alerts_mail_enabled():
    """Whether breaking alerts are being emailed. Editor only (_GUEST_BLOCK)."""
    from app import alerts_mail
    return {"enabled": alerts_mail.enabled()}


@app.post("/api/alerts/mail/enabled")
def alerts_mail_set_enabled(payload: dict = Body(...)):
    """Turn breaking alert emails on or off.

    Separate from the hourly brief on purpose: the two share one recipient
    list, so before this the only way to stop the alerts was to stop the brief
    as well. Read from the database on every scan, so it takes effect on the
    next scan rather than on the next deploy.
    """
    from app import alerts_mail
    on = bool(payload.get("enabled"))
    alerts_mail.set_enabled(on)
    return {"enabled": alerts_mail.enabled()}


@app.get("/api/alerts/mail/preview", response_class=HTMLResponse)
def alerts_mail_preview(request: Request):
    """The breaking alert exactly as it would arrive, built from whatever is
    currently over the bar — a way to check the email without waiting for news.
    Editor only (listed in _GUEST_BLOCK)."""
    from datetime import datetime, timezone
    from app import alerts_mail
    now = datetime.now(timezone.utc)
    rows = alerts_mail.candidates(now)
    if not rows:
        return _UNSUB_PAGE.format(
            heading="Nothing over the bar right now",
            body=f"No signal in the last {alerts_mail.MAX_AGE_MIN} minutes has "
                 f"reached urgency {alerts_mail.MAIL_FLOOR} with "
                 f"{alerts_mail.MIN_OUTLETS}+ outlets, so there is no alert to show. "
                 "That is the normal state — the bar is set high on purpose.")
    lead, *others = [alerts_mail._prepare(r, now) for r in rows]
    _, html = alerts_mail.build(lead, others, now,
                                unsub=alerts_mail.unsub_link("you@example.com"))
    return html


@app.get("/api/alerts/feed")
def alerts_feed(hours: int = 12, limit: int = 40):
    """Live breaking feed for the Alerts page + flash strip. Merges, newest
    first, with NO board-match requirement:
      - TV: headlines Indian channels are flagging as BREAKING on air
      - X:  posts from monitored handles that carry a news signal
      - velocity: viral acceleration events
    """
    from datetime import datetime, timedelta, timezone
    since = (datetime.now(timezone.utc) - timedelta(hours=max(1, min(hours, 48)))
             ).isoformat()
    items = []
    with db.connect() as con:
        # fast lane: spotted on the wires, usually before the ranking cycle has
        # had a chance to run. These are the earliest thing the desk can see,
        # so they lead the feed and carry their own reasons for being here.
        for r in con.execute(
                "SELECT title, publisher, urgency, outlets, reasons, first_seen, "
                "story_id, on_board, promoted FROM fast_signals "
                "WHERE first_seen >= ? ORDER BY first_seen DESC LIMIT ?",
                (since, limit)).fetchall():
            try:
                reasons = json.loads(r["reasons"] or "[]")
            except (ValueError, TypeError):
                reasons = []
            items.append({"kind": "fast", "source": r["publisher"] or "Wires",
                          "title": r["title"], "at": r["first_seen"],
                          "story_id": r["story_id"],
                          "urgency": r["urgency"], "outlets": r["outlets"],
                          "why": reasons,
                          "tag": ("ON THE BOARD" if (r["on_board"] or r["promoted"])
                                  else f"BREAKING WATCH · {r['urgency']}")})
        # board stories: flagged the moment a breaking or high-ranking story is
        # FIRST detected (first_seen_at), not when its article was published
        for r in con.execute(
                "SELECT id, title, publisher, status, score, first_seen_at FROM stories "
                "WHERE first_seen_at >= ? AND (status='breaking' OR score >= ?) "
                "ORDER BY first_seen_at DESC LIMIT ?",
                (since, ALERT_STORY_SCORE, limit)).fetchall():
            if ingest._FOLLOWUP_RE.search(r["title"] or ""):
                continue  # explainers/follow-ups are not breaking signals
            brk = r["status"] == "breaking"
            items.append({"kind": "story", "source": r["publisher"] or "Board",
                          "title": r["title"], "at": r["first_seen_at"],
                          "story_id": r["id"],
                          "tag": "BREAKING" if brk else f"NEW ON BOARD · SCORE {r['score']}"})
        for r in con.execute(
                "SELECT channel, headline, breaking, first_seen FROM live_onair "
                "WHERE first_seen >= ? AND breaking=1 "
                "ORDER BY first_seen DESC LIMIT ?", (since, limit)).fetchall():
            items.append({"kind": "tv", "source": r["channel"],
                          "title": r["headline"], "at": r["first_seen"],
                          "tag": "BREAKING ON AIR"})
        for r in con.execute(
                "SELECT handle, display_name, text, news_signal, created_at "
                "FROM tweets WHERE discarded=0 AND news_signal IS NOT NULL "
                "AND created_at >= ? ORDER BY created_at DESC LIMIT ?",
                (since, limit)).fetchall():
            items.append({"kind": "x", "source": r["handle"],
                          "title": r["text"], "at": r["created_at"],
                          "tag": (r["news_signal"] or "signal").upper()})
        for r in con.execute(
                "SELECT v.term, v.velocity_pct, v.high_demand, v.created_at, "
                "s.title AS story_title FROM velocity_events v "
                "LEFT JOIN stories s ON s.id=v.story_id "
                "WHERE v.created_at >= ? ORDER BY v.created_at DESC LIMIT ?",
                (since, limit)).fetchall():
            items.append({"kind": "velocity", "source": f"#{r['term']}",
                          "title": r["story_title"] or f"'{r['term']}' spiking "
                          f"+{round(r['velocity_pct'])}% on X",
                          "at": r["created_at"],
                          "tag": "HIGH DEMAND" if r["high_demand"] else "VIRAL SPIKE"})
    items.sort(key=lambda i: i["at"] or "", reverse=True)
    return items[:limit]


ALERT_STORY_SCORE = 55       # non-breaking stories at/above this still alert
# The scan used to run a full ingest cycle, so it could not be allowed near a
# breaking-news cadence. It now runs the fast lane (~6s, no enrichment), so
# the floor is set by politeness to the sources rather than by our own cost.
ALERT_SCAN_MIN_SECONDS = 45
_ALERT_SCAN_KEY = "alerts_last_scan"


@app.post("/api/alerts/scan")
async def alerts_scan():
    """Go and LOOK for new breaking signals instead of re-reading what is stored.

    The Alerts page calls this on a loop while it is open: a story ingest cycle
    (Google News past-hour discovery + the source matrix) and the keyless
    on-air poll of rival channels. Both are free. One scan serves every viewer —
    the timestamp in settings throttles it across serverless invocations."""
    from datetime import datetime, timezone
    from app import settings_store
    now = datetime.now(timezone.utc)
    last = settings_store.get_setting(_ALERT_SCAN_KEY, "")
    try:
        age = (now - datetime.fromisoformat(last)).total_seconds() if last else None
    except ValueError:
        age = None
    if age is not None and age < ALERT_SCAN_MIN_SECONDS:
        return {"scanned": False, "last_scan": last,
                "next_in": int(ALERT_SCAN_MIN_SECONDS - age)}
    settings_store.set_setting(_ALERT_SCAN_KEY, now.isoformat())

    def _scan() -> dict:
        from app.news import fastlane, live_monitor, onair
        out = {}
        # The fast lane replaces the full ingest cycle here. Looking for what
        # is breaking and ranking a whole rundown are different jobs running
        # at different speeds; only the first one belongs on this loop.
        for name, fn in (("stories", fastlane.run_fast_scan),
                         ("clips", live_monitor.run_live_cycle),
                         ("onair", onair.run_onair_cycle)):
            try:
                res = fn()
                if name == "stories" and isinstance(res, dict):
                    out["raised"] = res.get("raised", 0)
                    out["promoted"] = res.get("promoted", 0)
                    out["stories"] = res.get("raised", 0)
                else:
                    out[name] = (res.get("new_stories", res.get("ok", True))
                                 if isinstance(res, dict) else True)
            except Exception as exc:  # one dead source must not stop the others
                out[name] = f"failed: {exc}"
        return out

    result = await asyncio.get_running_loop().run_in_executor(None, _scan)
    return {"scanned": True, "last_scan": now.isoformat(),
            "next_in": ALERT_SCAN_MIN_SECONDS, **result}


# ── story tracking ────────────────────────────────────────────────────────
# Following one running story across the day it develops, which is a
# different job from ranking the last hour. See app/news/tracker.py.

@app.get("/api/track")
def track_list():
    from app.news import tracker
    return tracker.list_all()


@app.post("/api/track")
def track_start(request: Request, payload: dict = Body(...)):
    from app.news import tracker
    g = getattr(request.state, "guest", None)
    try:
        return tracker.start(
            label=payload.get("label", ""),
            query=payload.get("query", ""),
            story_id=payload.get("story_id"),
            created_by=(g["email"] if g else "editor"),
        )
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@app.get("/api/track/{tracked_id}")
def track_get(tracked_id: int):
    from app.news import tracker
    track = tracker.get(tracked_id)
    if not track:
        raise HTTPException(404, "No such tracked story")
    return track


@app.post("/api/track/{tracked_id}/check")
async def track_check(tracked_id: int):
    """Look for developments now, rather than waiting for the next scan."""
    from app.news import tracker
    return await asyncio.get_running_loop().run_in_executor(
        None, lambda: tracker.check_one(tracked_id))


@app.post("/api/track/{tracked_id}/seen")
def track_seen(tracked_id: int):
    from app.news import tracker
    tracker.mark_seen(tracked_id)
    return {"ok": True}


@app.delete("/api/track/{tracked_id}")
def track_stop(tracked_id: int):
    from app.news import tracker
    return {"ok": tracker.stop(tracked_id)}


@app.get("/api/velocity")
def velocity(limit: int = 20):
    with db.connect() as con:
        rows = con.execute(
            """SELECT v.*, s.title AS story_title FROM velocity_events v
               LEFT JOIN stories s ON s.id = v.story_id
               ORDER BY v.created_at DESC LIMIT ?""",
            (limit,),
        ).fetchall()
    return db.rows_to_dicts(rows)


@app.get("/api/briefings/latest", response_class=HTMLResponse)
def latest_briefing():
    with db.connect() as con:
        row = con.execute(
            "SELECT html FROM briefings ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if not row:
        raise HTTPException(404, "No briefings generated yet — POST /api/brief")
    return row["html"]


@app.post("/api/ingest")
async def manual_ingest():
    return await asyncio.get_running_loop().run_in_executor(
        None, lambda: ingest.run_ingest_cycle(manual=True)
    )


@app.post("/api/brief")
async def manual_brief():
    from app import briefing
    return await asyncio.get_running_loop().run_in_executor(
        None, briefing.generate_and_send
    )


def _require_cron(secret: str, request: "Request") -> None:
    """Cron endpoints are GET (so external pingers like cron-job.org and Vercel
    Cron work) and guarded by the shared CRON_SECRET. Vercel Cron sends it as
    `Authorization: Bearer <CRON_SECRET>`; external pingers use `?secret=`.
    Either is accepted. When CRON_SECRET is unset the endpoints refuse to run."""
    if not config.CRON_SECRET:
        raise HTTPException(403, "forbidden")
    auth = request.headers.get("authorization", "")
    header_secret = auth[7:] if auth.lower().startswith("bearer ") else ""
    if secret != config.CRON_SECRET and header_secret != config.CRON_SECRET:
        raise HTTPException(403, "forbidden")


@app.get("/api/cron/tick")
def cron_tick(request: Request, secret: str = ""):
    _require_cron(secret, request)
    return ingest.run_ingest_cycle()


FAST_CRON_MIN_SECONDS = 90   # floor between pinger-driven scans
_FAST_CRON_KEY = "fast_cron_last"


@app.get("/api/cron/fast")
def cron_fast(request: Request, tasks: BackgroundTasks, secret: str = ""):
    """The breaking watch, driven by an external pinger every few minutes.

    Returns immediately and scans in the background. The scan takes about six
    seconds locally but around forty from Vercel — the feeds are in India and
    the function is not — and a pinger that waits forty seconds for a reply
    will log a timeout on every run. The work still happens either way; this
    just stops the pinger's dashboard filling up with red.

    Throttled through the database rather than in memory, because each
    serverless invocation gets its own process and a per-process guard would
    not stop two overlapping pings from both running a full scan.
    """
    _require_cron(secret, request)
    from datetime import datetime, timezone
    from app import settings_store
    # Overnight pings cost real money for nothing: a scan at 3am IST finds a
    # quiet wire and a newsroom with nobody in it. The pinger can run around
    # the clock; outside working hours this is a no-op that returns at once.
    if not scheduler.in_active_window():
        return {"scanned": False, "reason": "outside active window",
                "window_ist": f"{config.ACTIVE_WINDOW_START:02d}:00-"
                              f"{config.ACTIVE_WINDOW_END:02d}:00"}
    now = datetime.now(timezone.utc)
    last = settings_store.get_setting(_FAST_CRON_KEY, "")
    try:
        age = (now - datetime.fromisoformat(last)).total_seconds() if last else None
    except ValueError:
        age = None
    if age is not None and age < FAST_CRON_MIN_SECONDS:
        return {"scanned": False, "reason": "throttled", "last_scan": last,
                "next_in": int(FAST_CRON_MIN_SECONDS - age)}
    settings_store.set_setting(_FAST_CRON_KEY, now.isoformat())
    tasks.add_task(_run_fast_scan_bg)
    return {"scanned": True, "started_at": now.isoformat(),
            "note": "scan running in background"}


def _run_fast_scan_bg() -> None:
    from app.news import fastlane
    try:
        result = fastlane.run_fast_scan()
        log.info("fast scan: raised=%s promoted=%s",
                 result.get("raised"), result.get("promoted"))
    except Exception:
        log.exception("fast scan failed")


@app.get("/api/cron/onair")
def cron_onair(request: Request, secret: str = ""):
    """Just the on-air panel: poll the live streams and log what is airing.

    Split out from /api/cron/live because the two halves do not deserve the
    same cadence. Measured 12 November: the rival-TV cycle took 8.1s and this
    1.9s, so four fifths of every run of the combined job was spent on the
    half that does not feed this panel — at 72 runs a day on a free tier whose
    whole monthly CPU allowance is four hours.
    """
    _require_cron(secret, request)
    if not scheduler.in_active_window():
        # the breaking watch has always done this; these two never did, and
        # went on polling live streams until eleven at night for a panel
        # nobody was reading
        return {"polled": False, "reason": "outside active window"}
    from app.news import onair
    return {"onair": onair.run_onair_cycle()}


@app.get("/api/cron/live")
def cron_live(request: Request, secret: str = ""):
    """Rival-TV matching plus the on-air poll. The expensive half, so this one
    runs hourly; the panel keeps its own quarter-hourly job above."""
    _require_cron(secret, request)
    if not scheduler.in_active_window():
        return {"polled": False, "reason": "outside active window"}
    from app.news import live_monitor, onair
    clips = live_monitor.run_live_cycle()
    air = onair.run_onair_cycle()
    return {"clips": clips, "onair": air}


@app.get("/api/live-coverage")
def live_coverage(hours: int = 12):
    """What each channel is airing, from its LIVE stream title, bucketed by IST
    hour (reads stored on-air log — fast, no network). POST .../refresh polls
    the live streams for the current minute."""
    from app.news import onair
    return onair.onair_hourly(hours_back=max(1, min(hours, 24)))


@app.post("/api/live-coverage/refresh")
async def live_coverage_refresh(request: Request, hours: int = 12):
    """Refresh on-air coverage, then return the hourly digest.

    Primary source is the channels' own X accounts (authoritative "we aired
    this" posts with video/photo + breaking tags), budget-throttled to protect
    the TwtAPI quota. If no TwtAPI key is set it falls back to the keyless
    YouTube-title poll. The richer stealth website scrape runs in the local
    worker, not on this request path."""
    from app.news import onair, channel_x
    loop = asyncio.get_running_loop()
    # demo guests refresh from the keyless poll only — their X allowance is
    # the metered X-desk pull, not this button
    is_guest = bool(getattr(request.state, "guest", None))
    x = ({"ok": False} if is_guest
         else await loop.run_in_executor(None, channel_x.poll_channel_x))
    if not x.get("ok"):  # no key / API error -> keyless fallback
        await loop.run_in_executor(None, onair.run_onair_cycle)
    return await loop.run_in_executor(
        None, lambda: onair.onair_hourly(hours_back=max(1, min(hours, 24)))
    )


@app.get("/api/cron/brief")
def cron_brief(request: Request, secret: str = ""):
    _require_cron(secret, request)
    from app import briefing
    return briefing.generate_and_send()


@app.post("/api/x/refresh")
async def x_refresh(request: Request):
    """Manual X-desk refresh (~3 API calls) followed by a free story re-rank,
    so fresh tweets flow straight into keywords and rankings."""
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, pipeline.manual_refresh)
    g = getattr(request.state, "guest", None)
    if g:  # tell the demo guest what is left of their allowance
        result["guest_pulls_left"] = guest.remaining(g["email"])["x"]
    if result.get("ok"):
        loop.run_in_executor(None, lambda: ingest.run_ingest_cycle(manual=True))
        result["stories_refreshing"] = True
    return result


@app.post("/api/stories/{story_id}/pick")
async def pick_story(story_id: int):
    from datetime import datetime, timezone
    with db.connect() as con:
        row = con.execute("SELECT picked FROM stories WHERE id=?", (story_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Story not found")
        picked = 0 if row["picked"] else 1
        con.execute("UPDATE stories SET picked=?, picked_at=? WHERE id=?",
                    (picked, datetime.now(timezone.utc).isoformat() if picked else None,
                     story_id))
    ingest.publish_rundown()
    if picked:
        # a picked story is handled — refresh in the background so the board
        # backfills with the next candidates
        asyncio.get_running_loop().run_in_executor(
            None, lambda: ingest.run_ingest_cycle(manual=True))
    return {"id": story_id, "picked": bool(picked), "refreshing": bool(picked)}


@app.get("/api/stories/{story_id}/pack")
def story_pack(story_id: int):
    from app.news.pack import build_pack
    pack = build_pack(story_id)
    if pack is None:
        raise HTTPException(404, "Story not found")
    return pack


@app.post("/api/stories/{story_id}/write")
async def write_article(story_id: int, format: str = "web"):
    if format not in ("web", "broadcast", "social"):
        raise HTTPException(400, "format must be one of web, broadcast, social")
    from app.news.writer import generate_article
    try:
        return await asyncio.get_running_loop().run_in_executor(
            None, lambda: generate_article(story_id, format)
        )
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.get("/api/stories/{story_id}/articles")
def story_articles(story_id: int):
    with db.connect() as con:
        rows = con.execute(
            "SELECT id, story_id, format, content, model, created_at, "
            "input_tokens, output_tokens FROM articles "
            "WHERE story_id=? AND error IS NULL ORDER BY id DESC",
            (story_id,),
        ).fetchall()
    return db.rows_to_dicts(rows)


# --------------------------------------------------------------------------
# N-Pro — AI news-script assistant (launched from Pick Story)
# --------------------------------------------------------------------------
def _npro_formats() -> dict:
    from app.npro import recipes
    out = []
    for fid in recipes.FORMAT_ORDER:
        r = recipes.RECIPES[fid]
        out.append({"id": fid, "label": r["label"], "icon": r["icon"],
                    "blurb": r["blurb"], "questions": r["questions"]})
    actions = [{"id": k, "label": v[0]} for k, v in recipes.SMART_ACTIONS.items()]
    return {"formats": out, "actions": actions}


@app.get("/api/npro/formats")
def npro_formats():
    return _npro_formats()


def _npro_story(story_id):
    from app.news.pack import build_pack
    if story_id is None:
        return None
    try:
        return build_pack(int(story_id))
    except Exception:          # a story that has aged off the board
        return None


def _ndjson(events):
    """Stream engine events to the console, one JSON object per line."""
    def gen():
        try:
            for ev in events:
                yield json.dumps(ev, ensure_ascii=False) + "\n"
        except Exception:
            logging.getLogger("npro").exception("stream failed")
            yield json.dumps({"t": "done", "ok": False,
                              "error": "Something went wrong while writing. Try again."}) + "\n"
    return StreamingResponse(gen(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store",
                                      "X-Accel-Buffering": "no"})


@app.post("/api/npro/open")
async def npro_open(payload: dict = Body(...)):
    """Open N-Pro on a picked story: pull the fresh reporting and return it
    with the format menu straight away. The written brief follows separately
    (/api/npro/brief) so the editor is never waiting on it to start a script."""
    from app.npro import engine, retrieval, schemas
    req = schemas.OpenIn.model_validate(payload)
    engine.warm()
    story = _npro_story(req.story_id)
    topic = (story or {}).get("title") or req.topic
    if not topic:
        raise HTTPException(400, "story or topic required")
    loop = asyncio.get_running_loop()
    retrieved = await loop.run_in_executor(None, lambda: retrieval.search_news(topic))
    return {
        "topic": topic,
        "story": {"id": story.get("id"), "title": story.get("title"),
                  "status": story.get("status"), "score": story.get("score")} if story else None,
        "retrieved": retrieved,
        "has_key": engine.has_key(), **_npro_formats(),
    }


@app.post("/api/npro/brief")
async def npro_brief(payload: dict = Body(...)):
    """The opening brief for a story already pulled by /open. Reads the
    reports in full, which also warms them for the script that follows."""
    from app.npro import engine, schemas
    req = schemas.BriefIn.model_validate(payload)
    if not req.topic:
        raise HTTPException(400, "topic required")
    loop = asyncio.get_running_loop()
    reports = req.reports()
    # the brief, and in parallel: pin the story to who / where / when and pull
    # earlier reporting to weigh as background, ready for whichever format
    summary, context = await asyncio.gather(
        loop.run_in_executor(None, lambda: engine.summarize(req.topic, reports)),
        loop.run_in_executor(None, lambda: engine.context_for(req.topic, reports)))
    return {"summary": summary, **context}


@app.post("/api/npro/retrieve")
async def npro_retrieve(payload: dict = Body(...)):
    """Free-form question -> fresh reporting + a producer summary."""
    from app.npro import engine, retrieval, schemas
    req = schemas.QueryIn.model_validate(payload)
    loop = asyncio.get_running_loop()
    retrieved = await loop.run_in_executor(None, lambda: retrieval.search_news(req.query))
    summary = await loop.run_in_executor(None, lambda: engine.summarize(req.query, retrieved))
    return {"topic": req.query, "summary": summary, "retrieved": retrieved}


@app.post("/api/npro/chat")
async def npro_chat(payload: dict = Body(...)):
    """Editorial Intelligence chat. Desk questions ('what should lead?', 'what's
    viral?') are answered from the live desk snapshot; topic questions also pull
    fresh reporting and unlock the production formats. A question about where a
    line came from is answered from the reports themselves, not by the model."""
    from app.npro import engine, retrieval, schemas
    req = schemas.ChatIn.model_validate(payload)
    query = req.query
    loop = asyncio.get_running_loop()

    # "where did that come from?" about the script on screen
    if engine.is_source_question(query) and (req.script or req.retrieved or req.record_id):
        story = _npro_story(req.story_id)
        found = await loop.run_in_executor(
            None, lambda: engine.source_answer(query, req.script, story,
                                               req.reports(), req.topic,
                                               req.note_dict(), req.triad_dict(),
                                               req.record_id))
        return {"mode": "trace", "answer": "", "topic": None, "retrieved": [],
                "has_key": engine.has_key(), **found}

    # "what's the latest on <keyword>" -> deterministic Google-News past-hour
    # pull: freshest 5 headlines, no LLM required.
    keyword = engine.latest_keyword(query)
    if keyword:
        items = await loop.run_in_executor(
            None, lambda: retrieval.search_news_past_hour(keyword, 5))
        widened = not items
        if widened:  # quiet hour: show today's newest instead of a dead end
            items = await loop.run_in_executor(
                None, lambda: retrieval.search_news_today(keyword, 5))
        return {"mode": "latest",
                "answer": engine.past_hour_brief(keyword, items, widened),
                "topic": keyword, "retrieved": items, "has_key": engine.has_key()}

    desk_q = engine.is_desk_question(query)
    history = [t.model_dump() for t in req.history]
    retrieved: list = []
    # What the editor typed is an instruction; what we search for is the story.
    # "Find articles on this" means the topic already in play, not those words.
    topic = "" if desk_q else engine.search_topic(query, req.topic)
    if topic:
        retrieved = await loop.run_in_executor(
            None, lambda: retrieval.search_news(topic))
    answer = await loop.run_in_executor(
        None, lambda: engine.editorial_answer(query, retrieved, topic or req.topic,
                                              history=history))
    # A new subject is a context switch, not just a new answer. The console
    # has a pinned story id, a reporter's note and a who/where/when on screen,
    # all belonging to the previous story; carrying them into the next one
    # would attach the wrong note to the wrong story and pin a script to the
    # wrong people. Say so plainly and let the console swap them as one unit.
    switched = bool(topic and req.topic and not engine.same_subject(topic, req.topic))
    return {"mode": "desk" if desk_q else "story", "answer": answer,
            "topic": None if desk_q else (topic or None), "retrieved": retrieved,
            "topic_changed": switched, "previous_topic": req.topic if switched else None,
            "has_key": engine.has_key()}


@app.post("/api/npro/context")
async def npro_context(payload: dict = Body(...)):
    """Get More Context: one fresh, non-duplicative angle."""
    from app.npro import retrieval, schemas
    req = schemas.ContextIn.model_validate(payload)
    return await asyncio.get_running_loop().run_in_executor(
        None, lambda: retrieval.more_context(
            req.topic, req.used_angles, req.seen_urls, req.seen_titles))


@app.post("/api/npro/note")
async def npro_note(payload: dict = Body(...)):
    """Take in a reporter's note in any Indian language: translate it, pin it
    to who / where / when, and find context that passes that check. Streamed."""
    from app.npro import engine, schemas
    req = schemas.NoteIn.model_validate(payload)
    return _ndjson(engine.note_events(req.text))


@app.get("/api/npro/records")
def npro_records():
    """The notebook: every script written, newest first."""
    from app.npro import ledger
    return {"records": ledger.recent(40)}


@app.get("/api/npro/records/{record_id}")
def npro_record(record_id: str):
    from app.npro import ledger
    if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{6}", record_id):
        raise HTTPException(404, "no such record")
    rec = ledger.get(record_id)
    if not rec:
        raise HTTPException(404, "no such record")
    for s in rec.get("sources") or []:      # the stored article text stays server-side
        s["excerpt"] = (s.pop("text", "") or "")[:280]
    return rec


@app.post("/api/npro/generate/stream")
async def npro_generate_stream(payload: dict = Body(...)):
    """Write a script, streamed: the real steps, then the copy as it is written,
    then the checked result."""
    from app.npro import engine, schemas
    req = schemas.GenerateIn.model_validate(payload)
    story = _npro_story(req.story_id)
    return _ndjson(engine.generate_events(story, req.format, req.params,
                                          req.reports(), req.topic,
                                          req.note_dict(), req.triad_dict()))


@app.post("/api/npro/generate")
async def npro_generate(payload: dict = Body(...)):
    from app.npro import engine, schemas
    req = schemas.GenerateIn.model_validate(payload)
    story = _npro_story(req.story_id)
    return await asyncio.get_running_loop().run_in_executor(
        None, lambda: engine.generate(story, req.format, req.params,
                                       req.reports(), req.topic,
                                       req.note_dict(), req.triad_dict()))


@app.post("/api/npro/action/stream")
async def npro_action_stream(payload: dict = Body(...)):
    from app.npro import engine, schemas
    req = schemas.ActionIn.model_validate(payload)
    story = _npro_story(req.story_id)
    return _ndjson(engine.action_events(req.action, req.content, story,
                                        req.reports(), req.format, req.topic,
                                        req.note_dict(), req.triad_dict()))


@app.post("/api/npro/action")
async def npro_action(payload: dict = Body(...)):
    from app.npro import engine, schemas
    req = schemas.ActionIn.model_validate(payload)
    story = _npro_story(req.story_id)
    return await asyncio.get_running_loop().run_in_executor(
        None, lambda: engine.smart_action(req.action, req.content, story,
                                           req.reports(), req.format, req.topic,
                                           req.note_dict(), req.triad_dict()))


@app.post("/api/npro/trace")
async def npro_trace(payload: dict = Body(...)):
    """Where a script's lines came from: each line matched against the reports
    it was written from. Shown only when someone asks."""
    from app.npro import engine, schemas
    req = schemas.TraceIn.model_validate(payload)
    if not (req.line or req.script or req.record_id):
        raise HTTPException(400, "line or script required")
    story = _npro_story(req.story_id)
    query = f'"{req.line}"' if req.line else "sources"
    return await asyncio.get_running_loop().run_in_executor(
        None, lambda: engine.source_answer(query, req.script, story,
                                           req.reports(), req.topic,
                                           req.note_dict(), req.triad_dict(),
                                           req.record_id))


@app.post("/api/npro/intelligence")
async def npro_intelligence(payload: dict = Body(...)):
    from app.npro import engine, schemas
    req = schemas.BriefIn.model_validate(payload)
    story = _npro_story(req.story_id)
    topic = (story or {}).get("title") or req.topic
    return await asyncio.get_running_loop().run_in_executor(
        None, lambda: engine.intelligence(topic, story, req.reports()))


# --------------------------------------------------------------------------
# Hyper Search — Google + YouTube + X trends, merged and scored (app/hyper.py)
# --------------------------------------------------------------------------
@app.get("/api/hyper")
def hyper_latest():
    """Last stored scan and deck — never triggers a fetch."""
    from app import hyper
    return {"scan": hyper.latest_scan(), "deck": hyper.latest_deck()}


@app.post("/api/hyper/scan")
async def hyper_scan(request: Request, force: bool = False):
    """Scan the three platforms (served from a 10-minute cache). Google and
    YouTube are free; the X trends call is billed, so only an editor's scan may
    spend it, and at most once an hour — guests reuse the stored X list."""
    from app import hyper
    is_guest = bool(getattr(request.state, "guest", None))
    return await asyncio.get_running_loop().run_in_executor(
        None, lambda: hyper.get_scan(force=force and not is_guest,
                                     spend_x=not is_guest))


@app.post("/api/hyper/deck")
async def hyper_deck(force: bool = False):
    """AI production deck over the scan + last 24h of board stories. Editor
    only: the guest gate does not list this path, so guests get 403."""
    from app import hyper
    return await asyncio.get_running_loop().run_in_executor(
        None, lambda: hyper.build_deck(force=force))


@app.get("/api/settings")
def get_settings():
    from app import settings_store
    pub = settings_store.get_public_settings()
    pub["key_configured"] = bool(settings_store.get_setting("anthropic_api_key", ""))
    return pub


@app.post("/api/settings")
def save_settings(payload: dict = Body(...)):
    from app import settings_store
    for key in ("channel_name", "voice_description", "sample_articles",
                "writer_model", "brief_recipients"):
        if key in payload and payload[key] is not None:
            settings_store.set_setting(key, str(payload[key]))
    api_key = payload.get("anthropic_api_key")
    if api_key:  # empty string means "unchanged"
        settings_store.set_setting("anthropic_api_key", str(api_key))
    return settings_store.get_public_settings()


@app.get("/api/ops")
def ops_summary():
    from datetime import datetime, timezone
    from app.news.sources import load_sources
    from app.news import live_monitor
    # portable "today" comparison: pass the ISO date from Python so SQLite and
    # Postgres share one query (created_at is stored as an ISO timestamp string)
    today_iso = datetime.now(timezone.utc).date().isoformat()
    with db.connect() as con:
        briefs_today = con.execute(
            "SELECT COUNT(*) c FROM briefings WHERE created_at >= ?", (today_iso,)
        ).fetchone()["c"]
        discarded = db.rows_to_dicts(con.execute(
            "SELECT handle, text, discard_reason, created_at FROM tweets "
            "WHERE discarded=1 ORDER BY created_at DESC LIMIT 8").fetchall())
        handles_count = con.execute("SELECT COUNT(*) c FROM handles").fetchone()["c"]
    # The board's open-time staleness check reads last_ingest. LAST_STATS is
    # in-memory, so on a cold serverless instance it is empty and every first
    # visitor would pay for a full cycle even when the database was written
    # minutes ago. Fall back to what the stories table actually says.
    last_stats = dict(ingest.LAST_STATS)
    if not last_stats.get("last_ingest"):
        from_db = ingest.last_cycle_at()
        if from_db:
            last_stats["last_ingest"] = from_db
            last_stats["source"] = "database"
    return {
        "last_ingest": last_stats,
        "news_refresh_minutes": scheduler.get_news_interval(),
        "email_enabled": config.EMAIL_ENABLED,
        "briefs_today": briefs_today,
        "handles_count": handles_count,
        "sources_total": len(load_sources(active_only=False)),
        "x_budget": pipeline.twtapi.last_status,
        "discarded_recent": discarded,
        "live_monitor": live_monitor.LAST_POLL,
    }


@app.post("/api/settings/news-refresh")
def set_news_refresh(minutes: int):
    scheduler.set_news_interval(minutes)
    return {"news_refresh_minutes": scheduler.get_news_interval()}


@app.get("/api/x/top-signals")
def x_top_signals():
    from app.x.signals import top_signals
    return top_signals()


@app.get("/api/x/status")
def x_status():
    # last_status is per-instance memory, so a cold start knows nothing about
    # the budget until someone spends a refresh finding out. The account
    # endpoint is not a billed call, so ask it once and the desk can show the
    # real position — and disable the button — before anyone clicks.
    provider = pipeline.current_provider()
    key = getattr(provider, "api_key", "")          # the sim layer has neither
    if pipeline.manual_only and key and not getattr(provider, "last_status", None):
        provider.account_status()
    return {"provider": config.X_PROVIDER, "layer": pipeline.active_layer,
            "manual_only": pipeline.manual_only,
            "key_configured": bool(key),
            "layers": [lyr.name for lyr in pipeline.layers],
            **getattr(provider, "last_status", {})}


@app.post("/api/sim/spike")
async def sim_spike():
    if pipeline.manual_only:
        raise HTTPException(409, "Spike demo only available with X_PROVIDER=sim")
    with db.connect() as con:
        row = con.execute(
            "SELECT id, title FROM stories WHERE active=1 ORDER BY score DESC LIMIT 1"
        ).fetchone()
    if not row:
        raise HTTPException(409, "No active stories to spike — POST /api/ingest first")
    info = pipeline.sim.trigger_spike(dict(row))
    return {"spiking": row["title"], **info,
            "note": "watch the ticker + story row over the next 1-2 broker ticks"}


@app.get("/", response_class=HTMLResponse)
def index(tasks: BackgroundTasks):
    # Warm the board when somebody actually arrives, rather than on a clock
    # that keeps running against an empty room. A scheduled refresh costs the
    # same at 3am with nobody watching as it does mid-demo; this costs nothing
    # until there is a reader, which is what makes the free tier's four CPU
    # hours a month survivable. Runs in the background and skips itself if the
    # board is already fresh, so the page is never held up by it.
    tasks.add_task(ingest.warm_on_visit)
    html = (config.STATIC_DIR / "index.html").read_text(encoding="utf-8")
    # Cache-bust the JS. On Vercel, deployed file mtimes are reset to a fixed
    # epoch, so mtime-based stamps never change between deploys and browsers
    # keep serving stale JS. Prefer the per-deploy git commit SHA there.
    stamp = os.getenv("VERCEL_GIT_COMMIT_SHA") or os.getenv("VERCEL_DEPLOYMENT_ID")
    if not stamp:
        js_dir = config.STATIC_DIR / "js"
        mtimes = [(config.STATIC_DIR / "index.html").stat().st_mtime]
        mtimes += [p.stat().st_mtime for p in js_dir.glob("*.js")]
        stamp = int(max(mtimes)) if mtimes else 0
    stamp = str(stamp)[:12]

    def _bust(match: "re.Match") -> str:
        name = match.group(1)
        return f'src="/static/js/{name}.js?v={stamp}"'

    html = re.sub(r'src="/static/js/([^".?]+)\.js"', _bust, html)
    # HTML must always revalidate so the freshest version stamp reaches the
    # browser; the versioned JS URLs below can then be cached safely.
    return HTMLResponse(html, headers={"Cache-Control": "no-store", "Vary": "Cookie"})


app.mount("/static", StaticFiles(directory=config.STATIC_DIR), name="static")


# Vercel serves this module directly and passes the rewritten path; restore the
# real one before routing (see app/asgi_path.py). Must stay the last statement.
from app.asgi_path import RestoreOriginalPath  # noqa: E402
app = RestoreOriginalPath(app)
