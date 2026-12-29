"""Optional Hugging Face accounts for the msgboard Space.

People join with invite links: with a username they pick, or with "Join with
Hugging Face", which uses their HF username, name and picture and links the account.
Once linked (at join or later from their profile), "Sign in with Hugging Face"
gives them a token on any device. HF sign-in never creates an account without an invite.
"""

import hashlib
import hmac
import html
import json
import os
import secrets
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from msgboard import store
from msgboard.auth import Principal
from msgboard.errors import ApiError
from msgboard.server import Board

_transport = None  # tests inject a fake OAuth provider here

LOGIN_TTL = 600


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass
class Login:
    created: float
    mode: str
    target: Principal | str | None
    browser: str
    handoff: str | None = None


@dataclass
class Handoff:
    created: float
    browser: str | None = None  # legacy same-browser popup only
    status: str = "waiting"
    result: dict | None = None
    error: str | None = None
    confirmation: str | None = None
    user_code: str | None = None
    invite: str | None = None
    link_username: str | None = None
    link_sub: str | None = None
    principal: Principal | None = None  # bound by the authenticated initiating frame, never a caller-supplied id


@dataclass
class JoinTicket:
    created: float
    code: str
    username: str
    name: str | None
    cookie: str
    browser: str
    handoff: str | None


PAGE_HEADERS = {"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                "Content-Security-Policy": "frame-ancestors 'none'; base-uri 'none'",
                "Referrer-Policy": "no-referrer"}


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} - msgboard</title>
<style>
@font-face {{ font-family: Geist; src: url(/fonts/geist-latin.woff2); font-weight: 100 900; font-display: swap }}
@font-face {{ font-family: "Geist Mono"; src: url(/fonts/geist-mono-latin.woff2); font-weight: 100 900; font-display: swap }}
*, ::before, ::after {{ box-sizing:border-box }}
:root {{ color-scheme:light dark; --bg:#fff; --ink:#1b1b1b; --muted:#555; --fill:#0000000d }}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg:#141414; --ink:#e8e8e8; --muted:#a8a8a8; --fill:#ffffff12 }}
}}
body {{ display:grid; place-items:center; min-height:100vh; margin:0; background:var(--bg);
       color:var(--ink); font:14px/1.5 Geist,system-ui,sans-serif }}
main {{ width:min(320px, 100% - 40px); margin:24px 0 }}
h1 {{ font-size:20px; line-height:28px; font-weight:500; margin:0 0 8px }}
p {{ color:var(--muted); margin:0 0 16px; text-wrap:pretty }}
a {{ color:inherit }}
.code {{ background:var(--fill); text-align:center; margin:16px 0; border-radius:12px;
         font:500 24px/32px "Geist Mono",ui-monospace,monospace; letter-spacing:.06em; padding:14px 0 }}
button {{ cursor:pointer; border:none; background:var(--ink); color:var(--bg); width:100%;
          height:36px; padding:0 12px; font:500 13px Geist,system-ui,sans-serif; border-radius:8px }}
button:hover {{ opacity:.88 }}
button:focus-visible, a:focus-visible {{ outline:2px solid; outline-offset:2px }}
.hint {{ font-size:13px; margin:12px 0 0 }}
</style>
<body><main><h1>{html.escape(title)}</h1>{body}</main></body></html>""",
        status_code=status, headers=PAGE_HEADERS)


def import_shared_invite(board: Board, code: str, operator_token: str):
    """Keep an invite code from the MSGBOARD_INVITE_CODE secret working as a normal member invite."""
    def run(conn):
        digest = hashlib.sha256(code.encode()).digest()
        if conn.execute("SELECT 1 FROM invites WHERE code_hash = ?", (digest,)).fetchone():
            return
        owner = store.first_human_admin(conn)
        owner_id = owner["id"] if owner is not None else store.authenticate(conn, operator_token, time.time()).id
        conn.execute("""INSERT INTO invites (code_hash, created_by, created_at, kind, role, identity_type, label)
                        VALUES (?, ?, ?, 'human', 'member', 'user', 'shared link (MSGBOARD_INVITE_CODE)')""",
                     (digest, owner_id, time.time()))
    return board.db.write(run)


HF_API = os.environ.get("MSGBOARD_HF_API", "https://huggingface.co").rstrip("/")


def join_with_hf(conn, code, name, display_name, username: str, now: float) -> dict:
    """Redeem a people invite and link the HF account in one go; nothing is kept if either fails."""
    row = store._find_invite(conn, code)
    if row is not None and row["kind"] != "human":
        raise ApiError(400, "invalid_request", "only invites for people can be used with Hugging Face")
    result = store.join(conn, code, name, display_name, now)
    store.set_hf_username(conn, result["principal"]["id"], username, now)
    result["principal"]["hf_username"] = username
    return result


async def adopt_hf_picture(board: Board, principal_id: int, username: str) -> bool:
    """Use the Hugging Face profile picture as this account's picture, unless it already has one
    (an uploaded picture always wins). Best effort: any failure just keeps the generated pattern."""
    has = await board.db.read(lambda conn: conn.execute(
        "SELECT 1 FROM avatars WHERE principal_id = ?", (principal_id,)).fetchone() is not None)
    if has:
        return False
    try:
        async with httpx.AsyncClient(timeout=15, transport=_transport, follow_redirects=True) as http:
            url = (await http.get(f"{HF_API}/api/users/{username}/overview")).json().get("avatarUrl")
            if not url:
                return False
            if url.startswith("/"):
                url = HF_API + url
            data = (await http.get(url)).content
        def run(conn):
            if conn.execute("SELECT 1 FROM avatars WHERE principal_id = ?", (principal_id,)).fetchone():
                return False                       # someone uploaded one meanwhile
            me = store._principal_obj(store._principal_row(conn, principal_id))
            store.set_avatar(conn, me, principal_id, data, time.time())
            return True
        return await board.db.write(run)
    except Exception:
        return False                               # SVG default avatars, too large, network errors


async def adopt_hf_pictures(board: Board) -> int:
    """Once at startup: linked accounts without a picture get their Hugging Face one."""
    rows = await board.db.read(lambda conn: conn.execute(
        """SELECT p.id, p.hf_username FROM principals p LEFT JOIN avatars a ON a.principal_id = p.id
           WHERE p.hf_username IS NOT NULL AND p.disabled = 0 AND a.principal_id IS NULL""").fetchall())
    n = 0
    for pid, username in rows:
        n += await adopt_hf_picture(board, pid, username)
    return n


def install(app: FastAPI, board: Board) -> None:
    provider = os.environ.get("OPENID_PROVIDER_URL", "https://huggingface.co").rstrip("/")
    client_id = os.environ.get("OAUTH_CLIENT_ID")
    client_secret = os.environ.get("OAUTH_CLIENT_SECRET")
    host = os.environ.get("SPACE_HOST")
    enabled = bool(client_id and client_secret and host)
    redirect_uri = f"https://{host}/login/callback"
    pending: dict[str, Login] = {}
    tickets: dict[str, JoinTicket] = {}
    handoffs: dict[str, Handoff] = {}  # keyed by a digest; the private capability never goes in a URL
    confirmations: dict[str, str] = {}  # public id digest -> private lookup key
    origin = f"https://{host}"

    def discard(key: str) -> None:
        entry = handoffs.pop(key, None)
        if entry and entry.confirmation:
            confirmations.pop(entry.confirmation, None)

    def prune(entries: dict) -> None:
        now = time.time()
        for s, entry in list(entries.items()):
            if now - entry.created > LOGIN_TTL:
                if entries is handoffs:
                    discard(s)
                else:
                    del entries[s]
        if len(entries) >= 5000:
            raise ApiError(429, "busy", "too many sign-ins in progress; try again shortly")

    def cookie_name(key: str) -> str:
        return "__Host-msgboard-login-" + key

    def bind(response, key: str, browser: str):
        response.headers["Cache-Control"] = "no-store"
        response.set_cookie(cookie_name(key), browser, max_age=LOGIN_TTL,
                            secure=True, httponly=True, samesite="lax", path="/")
        return response

    def browser_matches(request: Request, cookie: str, digest: str) -> bool:
        return secrets.compare_digest(_digest(request.cookies.get(cookie, "")), digest)

    def start(mode: str, target: Principal | str | None, handoff: str | None = None):
        prune(pending)
        state = secrets.token_urlsafe(24)
        browser = secrets.token_urlsafe(32)
        pending[state] = Login(time.time(), mode, target, _digest(browser), handoff)
        url = f"{provider}/oauth/authorize?" + urlencode({
            "client_id": client_id, "redirect_uri": redirect_uri, "scope": "openid profile",
            "state": state, "response_type": "code"})
        return url, state, browser

    def handoff_for(key: str) -> Handoff:
        entry = handoffs.get(key)
        if entry is None or time.time() - entry.created > LOGIN_TTL:
            discard(key)
            raise ApiError(410, "login_expired", "Sign-in expired. Please try again.")
        return entry

    async def frame_request(request: Request) -> dict:
        if request.headers.get("origin") != origin:
            raise ApiError(403, "invalid_origin", "Open sign-in from this board.")
        try:
            body = await request.json() if await request.body() else {}
        except ValueError:
            raise ApiError(400, "invalid_request", "Expected a JSON object.")
        if not isinstance(body, dict):
            raise ApiError(400, "invalid_request", "Expected a JSON object.")
        return body

    async def capability(request: Request) -> tuple[str, Handoff]:
        value = (await frame_request(request)).get("capability")
        if not isinstance(value, str) or len(value) > 128:
            raise ApiError(400, "invalid_request", "Missing sign-in proof.")
        key = _digest(value)
        return key, handoff_for(key)

    def completed(result: dict, key: str | None):
        if key:
            entry = handoff_for(key)
            entry.result, entry.status = result, "done"
            return _page("Hugging Face account linked" if result.get("linked") else "Signed in",
                         '<p>You can close this tab and return to your board.</p><script>window.close()</script>')
        payload = json.dumps(result["token"]).replace("<", "\\u003c")
        return HTMLResponse(f"""<!doctype html><meta charset="utf-8"><title>Signed in</title>
<script>
try {{ localStorage.setItem("msgboard:token", {payload}); localStorage.setItem("msgboard:welcome-after-signin", "yes"); }} catch (e) {{}}
location.replace("/");
</script><p>Signed in. <a href="/">Open the board</a>.</p>""", headers={"Cache-Control": "no-store"})

    @app.get("/auth/config")
    async def auth_config():
        return {"hf_login": enabled}

    @app.get("/login")
    async def login(invite: str | None = None):
        if not enabled:
            return _page("Hugging Face sign-in is not set up", "<p>Use an invite link or a token.</p>", 404)
        url, state, browser = start("join", invite) if invite else start("signin", None)
        return bind(RedirectResponse(url), state, browser)

    @app.post("/login/handoff")
    async def handoff_start(request: Request):
        if not enabled:
            raise ApiError(404, "not_enabled", "Hugging Face sign-in is not set up on this board.")
        body = await frame_request(request)
        invite = body.get("invite")
        mode = body.get("mode", "join" if invite else "signin")
        if mode not in ("signin", "join", "link") or (mode == "join") != (invite is not None):
            raise ApiError(400, "invalid_request", "Use an invite only when joining a board.")
        if invite is not None and (not isinstance(invite, str) or not invite.strip() or len(invite) > 256):
            raise ApiError(400, "invalid_request", "Invalid invite.")
        principal = None
        if mode == "link":
            principal = await link_principal(request)
        prune(handoffs)
        proof, public_id = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        key, confirmation = _digest(proof), _digest(public_id)
        code = "".join(secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789") for _ in range(8))
        user_code = f"{code[:4]}-{code[4:]}"
        handoffs[key] = Handoff(time.time(), principal=principal, invite=invite,
                                confirmation=confirmation, user_code=user_code)
        confirmations[confirmation] = key
        return JSONResponse({"capability": proof, "user_code": user_code,
                             "url": f"{origin}/login/confirm/{public_id}", "expires_in": LOGIN_TTL},
                            headers={"Cache-Control": "no-store"})

    @app.get("/login/confirm/{handoff_id}")
    @app.post("/login/confirm/{handoff_id}")
    async def confirm(request: Request, handoff_id: str):
        # Read the form before checking state. Nothing can interleave the check and start().
        form = await request.body() if request.method == "POST" else b""
        confirmation = _digest(handoff_id)
        key = confirmations.get(confirmation)
        entry = handoffs.get(key)
        if entry is None or time.time() - entry.created > LOGIN_TTL:
            return _page("Sign-in expired", "<p>Start again from your board tab.</p>", 410)
        if entry.status != "waiting":
            return _page("Already confirmed", "<p>Finish sign-in in the original browser window.</p>", 409)

        # A GET issues a per-attempt browser cookie without changing the handoff. Bind
        # the form to that cookie and the private key, even across reloads or link previews.
        cookie = "__Host-msgboard-confirm-" + confirmation
        browser = request.cookies.get(cookie)
        nonce = browser or secrets.token_urlsafe(32)
        csrf = hmac.digest(bytes.fromhex(key), nonce.encode(), "sha256").hex()
        if request.method == "GET":
            title = "Confirm account linking" if entry.principal else "Confirm sign-in"
            action = "Choose a Hugging Face account" if entry.principal else "Sign in with Hugging Face"
            page = _page(title, f"""
<p>Confirm this code matches the board tab where you started sign-in.</p>
<div class="code">{entry.user_code}</div>
<form method="post">
<input type="hidden" name="csrf" value="{csrf}">
<button type="submit">Confirm &amp; {action}</button>
</form>
<p class="hint">If you didn’t start this request or the codes differ, close this tab.</p>""")
            page.set_cookie(cookie, nonce, max_age=LOGIN_TTL, secure=True, httponly=True, samesite="lax", path="/")
            return page

        token = parse_qs(form.decode(errors="replace")).get("csrf", [""])[0]
        # With no-referrer a browser may send Origin: null on this same-origin form.
        if (request.headers.get("origin") not in (None, "null", origin) or not browser
                or not secrets.compare_digest(token.encode(), csrf.encode())):
            return _page("Could not confirm", "<p>Reopen sign-in from your board tab and check the code.</p>", 403)
        url, state, login_browser = start_handoff(key, entry, entry.invite)
        response = RedirectResponse(url, status_code=303, headers=PAGE_HEADERS)
        response.delete_cookie(cookie, secure=True, httponly=True, samesite="lax")
        return bind(response, state, login_browser)

    def start_handoff(key: str, entry: Handoff, invite: str | None):
        if entry.principal is not None:
            if invite:
                raise ApiError(400, "invalid_request", "Account linking cannot redeem an invite.")
            login = start("link", entry.principal, key)
        else:
            login = start("join", invite, key) if invite else start("signin", None, key)
        entry.status = "pending"
        return login

    @app.get("/login/embed")
    async def embed_bootstrap():
        if not enabled:
            return _page("Sign-in unavailable", '<p>Open the board at its own address or use a board token.</p>', 404)
        prune(handoffs)
        proof, browser = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        key = _digest(proof)
        handoffs[key] = Handoff(time.time(), _digest(browser))
        # A fresh capability is disclosed only to this popup's actual same-origin opener.
        # Bare launch links have no such opener and cannot start an embedded attempt.
        page = _page("Continue sign-in", '''<p id="status">Connecting to your board tab…</p>
<p><a href="/">Open this board separately</a></p><script>
(() => {
  const proof = PROOF, from = window.opener, status = document.getElementById("status");
  try { if (window.top !== window || !from || from.location.origin !== location.origin) throw Error(); }
  catch { status.textContent = "Start sign-in from the board tab. This link cannot complete another tab's sign-in."; return; }
  let started = false;
  addEventListener("message", async e => {
    if (started || e.source !== from || e.origin !== location.origin || e.data?.type !== "msgboard:auth-start") return;
    started = true;
    try {
      const r = await fetch("/login/embed/start", {method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({capability:proof, invite:e.data.invite || null})});
      const data = await r.json(); if (!r.ok) throw Error(data.error?.message || "Sign-in could not start.");
      location.replace(data.url);
    } catch (e) {
      status.textContent = e.message + " Return to the board tab and retry, or open this board separately.";
      from.postMessage({type:"msgboard:auth-error"}, location.origin);
    }
  });
  from.postMessage({type:"msgboard:auth-ready", capability:proof}, location.origin);
})();
</script>'''.replace("PROOF", json.dumps(proof)))
        return bind(page, key, browser)

    @app.post("/login/embed/start")
    async def embed_start(request: Request):
        key, entry = await capability(request)
        if not entry.browser or entry.status != "waiting" or not browser_matches(request, cookie_name(key), entry.browser):
            raise ApiError(403, "invalid_proof", "Sign-in must start in its original browser popup.")
        body = await request.json()
        invite = body.get("invite")
        if invite is not None and (not isinstance(invite, str) or len(invite) > 256):
            raise ApiError(400, "invalid_request", "Invalid invite.")
        url, state, browser = start_handoff(key, entry, invite)
        return bind(JSONResponse({"url": url}, headers={"Cache-Control": "no-store"}), state, browser)

    @app.post("/login/embed/result")
    async def embed_result(request: Request):
        key, entry = await capability(request)
        if entry.status == "confirm_link":
            return JSONResponse({"status": entry.status, "hf_username": entry.link_username},
                                status_code=202, headers={"Cache-Control": "no-store"})
        if entry.status in ("done", "error"):
            discard(key)  # one successful claim, including errors
            return JSONResponse({"status": entry.status, "result": entry.result, "message": entry.error},
                                headers={"Cache-Control": "no-store"})
        return JSONResponse({"status": entry.status}, status_code=202, headers={"Cache-Control": "no-store"})

    @app.post("/login/embed/cancel")
    async def embed_cancel(request: Request):
        key, entry = await capability(request)
        if entry.status == "processing":
            raise ApiError(409, "login_finishing", "Sign-in is finishing. Please wait.")
        discard(key)
        return JSONResponse({"status": "cancelled"}, headers={"Cache-Control": "no-store"})

    @app.post("/v1/join/hf")
    async def join_after_name_taken(request: Request):
        """Finish an HF join with a name the person picked, because their HF username was taken here."""
        body = await request.json()
        if not isinstance(body, dict):
            raise ApiError(400, "invalid_request", "expected a JSON object")
        ticket = body.get("ticket") if isinstance(body.get("ticket"), str) else ""
        entry = tickets.get(ticket)
        if entry is None or time.time() - entry.created > LOGIN_TTL:
            raise ApiError(410, "hf_join_expired", "the Hugging Face sign-in expired; join with Hugging Face again")
        if not browser_matches(request, entry.cookie, entry.browser):
            raise ApiError(403, "invalid_proof", "Finish joining in the browser where you started.")
        handoff = handoff_for(entry.handoff) if entry.handoff else None
        if handoff:
            if handoff.status != "naming":
                raise ApiError(409, "login_finishing", "Sign-in is already finishing.")
            handoff.status = "processing"
        del tickets[ticket]
        try:
            result = await board.db.write(join_with_hf, entry.code, body.get("name"), body.get("display_name") or entry.name,
                                          entry.username, time.time())
        except ApiError as exc:
            if handoff:
                handoff.status = "naming" if exc.status in (400, 409) and exc.code != "hf_linked_elsewhere" else "error"
                handoff.error = exc.message
            if exc.status in (400, 409) and exc.code != "hf_linked_elsewhere":
                tickets[ticket] = entry  # let them try another name
            raise
        await adopt_hf_picture(board, result["principal"]["id"], entry.username)
        if handoff:
            handoff.result, handoff.status = result, "done"
            return JSONResponse({"embedded": True}, status_code=201, headers={"Cache-Control": "no-store"})
        return JSONResponse(result, status_code=201, headers={"Cache-Control": "no-store"})

    async def link_principal(request: Request) -> Principal:
        p = await board.db.read(store.authenticate, _token(request), time.time())
        if not enabled:
            raise ApiError(404, "not_enabled", "Hugging Face sign-in is not set up on this board")
        if not p.is_human:
            raise ApiError(400, "invalid_request", "only people can link a Hugging Face account")
        return p

    @app.post("/v1/me/hf-link")
    async def link_start(request: Request):
        principal = await link_principal(request)
        try:
            body = await request.json() if await request.body() else {}
        except ValueError:
            raise ApiError(400, "invalid_request", "Expected a JSON object.")
        if not isinstance(body, dict):
            raise ApiError(400, "invalid_request", "Expected a JSON object.")
        if "capability" in body:
            _, entry = await capability(request)
            if not entry.browser or entry.status != "waiting" or entry.principal is not None:
                raise ApiError(409, "login_started", "Sign-in is already bound or started. Please try again.")
            # The frame proves its identity here; only its popup can satisfy the separate
            # browser-cookie checks at embed/start and callback. No board token enters the popup.
            entry.principal = principal
            return JSONResponse({"embedded": True}, headers={"Cache-Control": "no-store"})
        url, state, browser = start("link", principal)
        return bind(JSONResponse({"url": url}, headers={"Cache-Control": "no-store"}), state, browser)

    @app.post("/v1/me/hf-link/confirm")
    async def confirm_link(request: Request):
        principal = await link_principal(request)
        key, entry = await capability(request)
        if not entry.principal or entry.principal.credential_id != principal.credential_id:
            raise ApiError(403, "invalid_proof", "Confirm linking in the board tab where you started.")
        if entry.status != "confirm_link" or not entry.link_username:
            raise ApiError(409, "login_pending", "Choose a Hugging Face account before confirming.")
        # Only the provider's identity can be linked. Consume the proof before yielding,
        # then recheck this credential in the same transaction as the account change.
        discard(key)
        await board.db.write(store.change_hf_link, principal, entry.link_username, time.time(), entry.link_sub)
        await adopt_hf_picture(board, principal.id, entry.link_username)
        return JSONResponse({"hf_username": entry.link_username}, headers={"Cache-Control": "no-store"})

    @app.delete("/v1/me/hf-link")
    async def unlink(request: Request):
        p = await board.db.read(store.authenticate, _token(request), time.time())
        await board.db.write(store.change_hf_link, p, None, time.time())
        return {"hf_username": None}

    async def hf_join(code: str, username: str, hf_name: str | None, state: str, login: Login,
                      sub: str | None) -> dict | str:
        """Sign in if this HF account is linked already (the invite stays unused), else join with it.
        Returns the join result, or where to send the person to pick another name."""
        try:
            return await board.db.write(store.sign_in_with_hf, username, time.time(), sub, code)
        except ApiError as exc:
            if exc.status != 404:
                raise
        display = hf_name.strip()[:128] if isinstance(hf_name, str) and hf_name.strip() else None
        try:
            return await board.db.write(join_with_hf, code, username, display, username, time.time())
        except ApiError as exc:
            if exc.code != "name_taken":
                raise
        prune(tickets)
        ticket = secrets.token_urlsafe(24)
        tickets[ticket] = JoinTicket(time.time(), code, username, display, cookie_name(state), login.browser, login.handoff)
        if login.handoff:
            handoff_for(login.handoff).status = "naming"
        return "/?" + urlencode({"invite": code, "hf": ticket, "hf_user": username})

    @app.get("/login/callback")
    async def callback(request: Request):
        state = request.query_params.get("state", "")
        entry = pending.get(state)
        if entry is None or time.time() - entry.created > LOGIN_TTL:
            return _page("Sign-in expired", '<p>Please <a href="/">start again</a>.</p>', 400)
        # Check the top-level browser BEFORE exchanging a code or changing any identity/invite.
        if not browser_matches(request, cookie_name(state), entry.browser):
            return _page("Different browser", '<p>Return to the browser tab where you started sign-in and try again.</p>', 403)
        pending.pop(state)
        handoff = handoff_for(entry.handoff) if entry.handoff else None
        if handoff and handoff.status != "pending":
            return _page("Sign-in expired", '<p>Start again from your board tab.</p>', 400)

        def failed(title: str, message: str, status: int):
            if handoff:
                handoff.status, handoff.error = "error", title + ". " + message
            return _page(title, "<p>" + html.escape(message) + "</p>", status)

        code = request.query_params.get("code")
        if not code:
            return failed("Sign-in cancelled", "Return to the board and try again.", 400)
        try:
            async with httpx.AsyncClient(timeout=20, transport=_transport) as http:
                tok = await http.post(f"{provider}/oauth/token", auth=(client_id, client_secret), data={
                    "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
                    "client_id": client_id})
                if tok.status_code != 200:
                    return failed("Sign-in failed", "Hugging Face did not accept the sign-in. Please try again.", 502)
                profile = await http.get(f"{provider}/oauth/userinfo",
                                         headers={"Authorization": f"Bearer {tok.json()['access_token']}"})
                profile.raise_for_status()
                info = profile.json()
        except (httpx.HTTPError, ValueError, KeyError):
            return failed("Sign-in failed", "Could not read the Hugging Face response. Please try again.", 502)
        if not isinstance(info, dict):
            return failed("Sign-in failed", "Invalid Hugging Face profile.", 502)
        username = info.get("preferred_username")
        if not isinstance(username, str) or not username:
            return failed("Sign-in failed", "No username in the Hugging Face profile.", 502)
        # Only the HF provider can attest an ID resolved by the Hub at deployment.
        sub = info.get("sub") if provider == "https://huggingface.co" else None
        if handoff:
            # Cancellation/expiry may have happened while waiting for the provider.
            current = handoff_for(entry.handoff)
            if current.status != "pending":
                return _page("Sign-in expired", "<p>Start again from your board tab.</p>", 400)
            current.status = "processing"
        mode, target = entry.mode, entry.target
        try:
            if mode == "link":
                if handoff and handoff.confirmation:
                    # The public confirmation URL can be opened in a different browser.
                    # Only the signed-in board tab may approve the identity it resolved.
                    handoff.link_username, handoff.link_sub = username, sub
                    handoff.status = "confirm_link"
                    return _page("Return to your board",
                                 f"<p>Confirm @{html.escape(username)} in the board tab where you started. "
                                 "You can close this tab.</p>")
                await board.db.write(store.change_hf_link, target, username, time.time(), sub)
                await adopt_hf_picture(board, target.id, username)
                if entry.handoff:
                    return completed({"linked": True, "principal_id": target.id, "hf_username": username}, entry.handoff)
                return _page("Hugging Face account linked",
                             f"<p>You can now sign in as <b>@{html.escape(username)}</b> on any device.</p>"
                             '<p><a href="/">Back to the board</a></p>')
            if mode == "join":
                result = await hf_join(target, username, info.get("name"), state, entry, sub)
                if isinstance(result, str):
                    return RedirectResponse(result, status_code=303)
            else:
                result = await board.db.write(store.sign_in_with_hf, username, time.time(), sub)
            if result.get("principal", {}).get("id"):
                await adopt_hf_picture(board, result["principal"]["id"], username)
        except ApiError as exc:
            if exc.status == 404 and mode != "join":
                return failed("No account linked", f"No board account is linked to @{username}. Join with an invite link first, then link your Hugging Face account from your profile.", 404)
            return failed("Sign-in failed", exc.message, exc.status)
        return completed(result, entry.handoff)


def _token(request: Request) -> str | None:
    direct = request.headers.get("x-msgboard-token")
    if direct:
        return direct.strip()
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else None
