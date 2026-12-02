"""The admin web app (aiohttp, no extra web dependency). People sign in with their Work OS account
(OAuth authorization code + PKCE + client secret); every change is written to the audit log with
that person's name and email.

Two ways to run it, same code:
  * standalone: `python -m gab_faq.admin` (pages at /, listens on 127.0.0.1);
  * embedded in the bot: gab_faq.admin.embedded mounts it at /admin on the bot's own web server
    (the one that answers /health/live), HTTPS required.
ADMIN_PUBLIC_URL is the address people open (with the /admin prefix when embedded); Work OS sends
them back to ADMIN_PUBLIC_URL/auth/callback.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

import aiohttp
from aiohttp import web

from ..knowledge_store import (
    MAX_PDF_BYTES,
    NAME_RE,
    KnowledgeStore,
    StoreError,
    check_pdf,
    slugify,
    validate_document,
)
from .pdf_import import PdfImportError, draft_markdown, extract_pages_isolated

log = logging.getLogger(__name__)

STORE = web.AppKey("store", KnowledgeStore)
CONFIG = web.AppKey("config", dict)

# aiohttp applies the ROOT application's request-size limit to a mounted sub-application, so the
# server that hosts this app must be created with at least this limit (embedded.py passes it on).
MAX_REQUEST_BYTES = MAX_PDF_BYTES + 2_000_000

STATUS_LABEL = {"current": "Live", "draft": "Draft", "archived": "Archived"}
FAILED_LOGINS: dict[str, list[float]] = {}
MAX_FAILURES, FAILURE_WINDOW = 5, 60
LOOPBACK = {"127.0.0.1", "::1"}
SESSION_COOKIE, FLOW_COOKIE = "gab_admin_session", "gab_admin_oauth"
SESSION_SECONDS, FLOW_SECONDS = 8 * 3600, 600
PUBLIC_PATHS = ("/login", "/auth/callback", "/logout")
MIN_SIGNING_KEY = 32


@dataclass(frozen=True)
class OAuthConfig:
    client_id: str
    client_secret: str
    signing_key: str  # signs the session and sign-in cookies (ADMIN_SESSION_SECRET)
    public_url: str  # where people open the admin app, no trailing slash
    api_base: str  # Work OS API origin (token, userinfo)
    app_base: str  # Work OS app origin (authorize page)

    @property
    def redirect_uri(self) -> str:
        return self.public_url + "/auth/callback"


def load_oauth_config(env) -> OAuthConfig:
    """Read the sign-in settings from the environment; ValueError names what is missing or wrong
    (never a value)."""
    names = (
        "WORKOS_OAUTH_CLIENT_ID",
        "WORKOS_OAUTH_CLIENT_SECRET",
        "ADMIN_SESSION_SECRET",
        "ADMIN_PUBLIC_URL",
        "WORKOS_API_BASE",
        "WORKOS_APP_BASE",
    )
    values = {name: (env.get(name) or "").strip() for name in names}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise ValueError("Set " + ", ".join(missing) + " in the environment.")
    for name in ("ADMIN_PUBLIC_URL", "WORKOS_API_BASE", "WORKOS_APP_BASE"):
        parts = urlsplit(values[name])
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(f"{name} must be an http(s) address.")
    if len(values["ADMIN_SESSION_SECRET"]) < MIN_SIGNING_KEY:
        raise ValueError(f"ADMIN_SESSION_SECRET needs at least {MIN_SIGNING_KEY} characters.")
    return OAuthConfig(
        client_id=values["WORKOS_OAUTH_CLIENT_ID"],
        client_secret=values["WORKOS_OAUTH_CLIENT_SECRET"],
        signing_key=values["ADMIN_SESSION_SECRET"],
        public_url=values["ADMIN_PUBLIC_URL"].rstrip("/"),
        api_base=values["WORKOS_API_BASE"].rstrip("/"),
        app_base=values["WORKOS_APP_BASE"].rstrip("/"),
    )


CSS = """
:root{--bg:#f6f7f9;--card:#fff;--text:#1b1f24;--muted:#5b6670;--line:#d9dee4;--accent:#1f5fbf;
--ok:#18794e;--warn:#9a6700;--bad:#b42318}
@media (prefers-color-scheme:dark){:root{--bg:#14171a;--card:#1d2226;--text:#e6e9ec;
--muted:#9aa5af;--line:#333c43;--accent:#7aa7f0;--ok:#4cc38a;--warn:#e0a82e;--bad:#f08a80}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:15px/1.5 system-ui,Segoe UI,sans-serif}
header{display:flex;gap:16px;align-items:center;padding:12px 24px;background:var(--card);
border-bottom:1px solid var(--line)}header a{color:var(--text);text-decoration:none;
padding:2px 0;border-bottom:2px solid transparent}
header a.active{font-weight:600;border-bottom-color:var(--accent)}
header .brand{font-weight:600;border-bottom:0}
header span{margin-left:auto;color:var(--muted);font-size:13px}
main{max-width:1000px;margin:0 auto;padding:20px 16px 60px}
h1{font-size:22px;margin:8px 0 14px}h2{font-size:17px;margin:0 0 10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:16px;
margin-bottom:16px}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:8px 10px;
border-bottom:1px solid var(--line);vertical-align:top;font-size:14px}
th{color:var(--muted);font-weight:600}a{color:var(--accent)}
.badge{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;
border:1px solid var(--line)}.badge.current{color:var(--ok);border-color:var(--ok)}
.badge.draft{color:var(--warn);border-color:var(--warn)}.badge.archived{color:var(--muted)}
textarea{width:100%;min-height:420px;font:13px/1.45 ui-monospace,Consolas,monospace;
background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:6px;padding:10px}
input[type=text],input[type=file]{padding:6px;border:1px solid var(--line);border-radius:6px;
background:var(--bg);color:var(--text);max-width:100%}
button,a.button{padding:7px 14px;border-radius:6px;border:1px solid var(--accent);
background:var(--accent);color:#fff;font:inherit;cursor:pointer;text-decoration:none;
display:inline-block}
button.secondary{background:transparent;color:var(--accent)}
button.danger{background:transparent;color:var(--bad);border-color:var(--bad)}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}.muted{color:var(--muted)}
.msg{padding:10px 14px;border-radius:6px;margin-bottom:14px;border:1px solid var(--line)}
.msg.ok{border-color:var(--ok);color:var(--ok)}.msg.err{border-color:var(--bad);color:var(--bad)}
ul.problems li{color:var(--bad)}ul.warnings li{color:var(--warn)}
.note{font-size:13px;color:var(--muted)}label.check{display:flex;gap:8px;align-items:flex-start}
ol.steps{margin:0 0 0 18px;padding:0}ol.steps li{margin:4px 0}
"""


def esc(value) -> str:
    return html.escape(str(value), quote=True)


def link(request: web.Request, path: str) -> str:
    """A URL inside this app, with the mount prefix (empty when standalone, /admin embedded)."""
    return request.app[CONFIG]["prefix"] + path


def render(
    request: web.Request, title: str, body: str, tab: str = "documents", status: int = 200
) -> web.Response:
    ok, err = request.query.get("ok", ""), request.query.get("err", "")
    flash = (f'<div class="msg ok">{esc(ok)}</div>' if ok else "") + (
        f'<div class="msg err">{esc(err)}</div>' if err else ""
    )
    user = request.get("user", "")
    who = (
        f'Signed in as {esc(user)} · <a href="{link(request, "/logout")}">Sign out</a>'
        if user
        else ""
    )
    tabs = "".join(
        f'<a href="{link(request, path)}"{" class=active" if tab == name else ""}>{label}</a>'
        for name, path, label in (
            ("documents", "/", "Documents"),
            ("upload", "/upload", "Upload"),
            ("activity", "/audit", "Activity"),
        )
    )
    page = (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        '<meta name=viewport content="width=device-width,initial-scale=1">'
        f"<title>{esc(title)} - GAB knowledge</title><style>{CSS}</style></head><body>"
        f'<header><a class=brand href="{link(request, "/")}">GAB knowledge</a>{tabs}'
        f"<span>{who}</span></header>"  # who is built above from esc(user)
        f"<main>{flash}{body}</main></body></html>"
    )
    return web.Response(text=page, content_type="text/html", status=status)


def back(request: web.Request, location: str, ok: str = "", err: str = "") -> web.HTTPSeeOther:
    query = f"?ok={quote(ok)}" if ok else (f"?err={quote(err)}" if err else "")
    return web.HTTPSeeOther(link(request, location) + query)


def is_secure(request: web.Request) -> bool:
    """HTTPS (directly or as reported by the proxy that terminates it), or a loopback connection
    such as `kubectl port-forward`. Session cookies must not cross a network in clear."""
    forwarded = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    return forwarded == "https" or request.scheme == "https" or (request.remote or "") in LOOPBACK


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _now() -> float:
    return time.time()


def _mac(key: str, purpose: str, payload: str) -> str:
    return _b64(hmac.new(key.encode(), f"{purpose}.{payload}".encode(), hashlib.sha256).digest())


def sign(key: str, purpose: str, data: dict, seconds: int) -> str:
    """A tamper-proof, expiring token `payload.mac`; the purpose keeps a sign-in cookie from being
    usable as a session."""
    body = json.dumps({**data, "exp": _now() + seconds}, separators=(",", ":")).encode()
    payload = _b64(body)
    return f"{payload}.{_mac(key, purpose, payload)}"


def unsign(key: str, purpose: str, token: str | None) -> dict | None:
    payload, _, mac = (token or "").partition(".")
    if not hmac.compare_digest(mac.encode(), _mac(key, purpose, payload).encode()):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except ValueError:
        return None
    return data if isinstance(data, dict) and data.get("exp", 0) > _now() else None


def session_token(oauth: OAuthConfig, sub: str, name: str, email: str, version: int = 0) -> str:
    # `v` is the person's server-side session version: signing out bumps it (contract errata E3).
    person = {"sub": sub, "name": name, "email": email, "v": version}
    return sign(oauth.signing_key, SESSION_COOKIE, person, SESSION_SECONDS)


def person_label(person: dict) -> str:
    return f"{person['name']} <{person['email']}>" if person["name"] else person["email"]


def current_person(request: web.Request) -> dict | None:
    key = request.app[CONFIG]["oauth"].signing_key
    person = unsign(key, SESSION_COOKIE, request.cookies.get(SESSION_COOKIE))
    ok = person and all(isinstance(person.get(k), str) for k in ("sub", "name", "email"))
    return person if ok and person["sub"] and person["email"] else None


async def signed_in(request: web.Request) -> dict | None:
    """The person of a valid session cookie that was issued after their last sign-out."""
    person = current_person(request)
    if person is None:
        return None
    current = await asyncio.to_thread(request.app[STORE].session_version, person["sub"])
    return person if person.get("v", 0) == current else None


@web.middleware
async def security(request: web.Request, handler):
    config = request.app[CONFIG]
    if config.get("require_https") and not is_secure(request):
        return web.Response(status=403, text="HTTPS is required for the admin pages.")
    client = request.remote or "?"
    recent = [t for t in FAILED_LOGINS.get(client, []) if time.monotonic() - t < FAILURE_WINDOW]
    FAILED_LOGINS[client] = recent
    if len(recent) >= MAX_FAILURES:
        return web.Response(status=429, text="Too many failed sign-ins. Wait a minute.")
    try:
        if request.path[len(config["prefix"]) :] not in PUBLIC_PATHS:
            person = await signed_in(request)
            if person is None:
                raise web.HTTPSeeOther(link(request, "/login"))
            request["user"] = person_label(person)
            if request.method not in ("GET", "HEAD"):
                origin = request.headers.get("Origin", "")
                if not origin or urlsplit(origin).netloc != request.host:
                    raise web.HTTPForbidden(text="Cross-site request refused.")
        response = await handler(request)
    except web.HTTPException as error:
        response = error
    except Exception:
        log.exception("Admin page failed")
        response = web.Response(
            status=503,
            text=(
                "Something went wrong on the server (details are in the bot's log), for example "
                "the knowledge database could not be reached. The bot keeps answering from its "
                "current FAQ. Try again in a moment."
            ),
        )
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = (
        "same-origin"  # no-referrer makes Chromium send Origin: null
    )
    if not response.headers.get("Content-Security-Policy"):
        # Sign-in is a plain redirect (a link, not a form), so form-action 'self' stays.
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
            "frame-ancestors 'none'; base-uri 'none'"
        )
    if isinstance(response, web.HTTPException):
        raise response
    return response


# ---- sign in with Work OS --------------------------------------------------------------------
def _cookie_args(request: web.Request, path: str) -> dict:
    secure = request.app[CONFIG]["oauth"].public_url.startswith("https://")
    return {"path": path, "httponly": True, "secure": secure, "samesite": "Lax"}


def _flow_path(request: web.Request) -> str:
    return request.app[CONFIG]["prefix"] + "/auth"


def sign_in_failed(request: web.Request, text: str, status: int = 400, count: bool = True):
    if count:
        FAILED_LOGINS.setdefault(request.remote or "?", []).append(time.monotonic())
    page = (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        '<meta name=viewport content="width=device-width,initial-scale=1">'
        f"<title>Sign-in failed - GAB knowledge</title><style>{CSS}</style></head><body><main>"
        f"<h1>Sign-in failed</h1><div class=card><p>{esc(text)}</p>"
        f'<p><a class=button href="{link(request, "/login")}">Try again</a></p></div>'
        "</main></body></html>"
    )
    response = web.Response(text=page, content_type="text/html", status=status)
    response.del_cookie(FLOW_COOKIE, path=_flow_path(request))
    return response


async def login(request: web.Request) -> web.Response:
    oauth = request.app[CONFIG]["oauth"]
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    query = urlencode(
        {
            "response_type": "code",
            "client_id": oauth.client_id,
            "redirect_uri": oauth.redirect_uri,
            "state": state,
            "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()),
            "code_challenge_method": "S256",
            "scope": "openid profile email",
        },
        quote_via=quote,
    )
    flow = sign(oauth.signing_key, FLOW_COOKIE, {"s": state, "v": verifier}, FLOW_SECONDS)
    response = web.HTTPSeeOther(f"{oauth.app_base}/oauth/authorize?{query}")
    response.set_cookie(
        FLOW_COOKIE, flow, max_age=FLOW_SECONDS, **_cookie_args(request, _flow_path(request))
    )
    return response


async def work_os_person(oauth: OAuthConfig, code: str, verifier: str) -> dict | None:
    """Exchange the code, then read who it is. None when Work OS refuses (the HTTP status is
    logged, never a token); a network failure raises aiohttp.ClientError."""
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": oauth.redirect_uri,
        "client_id": oauth.client_id,
        "client_secret": oauth.client_secret,
        "code_verifier": verifier,
    }
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
        async with http.post(oauth.api_base + "/oauth/token", data=form) as reply:
            token = await reply.json(content_type=None) if reply.status == 200 else None
            if not isinstance(token, dict) or not isinstance(token.get("access_token"), str):
                log.warning("Work OS refused the sign-in code (HTTP %s)", reply.status)
                return None
        bearer = {"Authorization": f"Bearer {token['access_token']}"}
        async with http.get(oauth.api_base + "/oauth/userinfo", headers=bearer) as reply:
            info = await reply.json(content_type=None) if reply.status == 200 else None
            if not isinstance(info, dict) or not isinstance(info.get("sub"), str):
                log.warning("Work OS refused the userinfo request (HTTP %s)", reply.status)
                return None
            return info


def one_line(value, limit: int) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


async def callback(request: web.Request) -> web.Response:
    config = request.app[CONFIG]
    oauth = config["oauth"]
    flow = unsign(oauth.signing_key, FLOW_COOKIE, request.cookies.get(FLOW_COOKIE))
    state, code = request.query.get("state", ""), request.query.get("code", "")
    if request.query.get("error"):
        return sign_in_failed(request, "Work OS did not sign you in.", count=False)
    if not flow or not hmac.compare_digest(state.encode(), flow["s"].encode()):
        return sign_in_failed(request, "The sign-in expired or did not start here. Try again.")
    if not code:
        return sign_in_failed(request, "Work OS sent no sign-in code.")
    try:
        info = await work_os_person(oauth, code, flow["v"])
    except (aiohttp.ClientError, asyncio.TimeoutError):
        log.warning("Work OS could not be reached for sign-in")
        return sign_in_failed(request, "Work OS could not be reached.", 502, count=False)
    if info is None:
        return sign_in_failed(request, "Work OS refused the sign-in.")
    if info.get("allowed") is not True:
        msg = "Your Work OS account cannot manage this bot"
        return sign_in_failed(request, msg, 403, count=False)
    email = one_line(info.get("email"), 200)
    if not email:
        return sign_in_failed(request, "Work OS sent no email address for you.")
    version = await asyncio.to_thread(request.app[STORE].session_version, info["sub"])
    token = session_token(oauth, info["sub"], one_line(info.get("name"), 100), email, version)
    response = web.HTTPSeeOther(link(request, "/"))
    response.del_cookie(FLOW_COOKIE, path=_flow_path(request))
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_SECONDS,
        **_cookie_args(request, config["prefix"] or "/"),
    )
    return response


async def logout(request: web.Request) -> web.Response:
    person = current_person(request)
    if person is not None:
        # Ends every session of this person, including copies of the cookie (sign out everywhere).
        await asyncio.to_thread(request.app[STORE].end_sessions, person["sub"])
    response = web.HTTPSeeOther(link(request, "/login"))
    response.del_cookie(SESSION_COOKIE, path=request.app[CONFIG]["prefix"] or "/")
    return response


def store_of(request: web.Request) -> KnowledgeStore:
    return request.app[STORE]


def doc_name(request: web.Request) -> str:
    name = request.match_info["name"]
    if not NAME_RE.match(name):
        raise web.HTTPNotFound()
    return name


def short_time(stamp: str) -> str:
    return stamp.replace("T", " ").replace("Z", " UTC")


def threaded(handler):
    """Run a plain handler function in a worker thread. The embedded app shares the bot's event
    loop: a slow database call (or a 5 s reconnect during an outage) must never stall Discord, so
    only the cheap security checks run on the loop. The body is read here, asynchronously."""

    async def run(request: web.Request) -> web.StreamResponse:
        form = await request.post() if request.method == "POST" else None
        return await asyncio.to_thread(handler, request, form)

    return run


# ---- pages -----------------------------------------------------------------------------------
def index(request: web.Request, form=None) -> web.Response:
    store = store_of(request)
    docs = store.list_documents()
    rows = []
    for doc in docs:
        check = validate_document(doc.name, doc.text)  # entry count only; see doc_page for clashes
        rows.append(
            f'<tr><td><a href="{link(request, "/doc/" + doc.name)}">{esc(doc.title)}</a>'
            f'<div class="note">{esc(doc.name)}</div></td>'
            f'<td><span class="badge {esc(doc.status)}">{STATUS_LABEL[doc.status]}</span></td>'
            f"<td>{len(check.entry_ids)}</td>"
            f"<td>{'Yes' if doc.external_processing_approved else 'No'}</td>"
            f"<td>{esc(short_time(doc.updated_at))}<div class=note>{esc(doc.updated_by)}</div></td>"
            "</tr>"
        )
    table = (
        "<table><tr><th>Document</th><th>Status</th><th>Entries</th><th>Qwen allowed</th>"
        f"<th>Last change</th></tr>{''.join(rows)}</table>"
        if rows
        else '<p class="muted">No documents yet.</p>'
    )
    baked = request.app[CONFIG].get("baked_dir")
    seed = ""
    if not docs and baked and any(Path(baked).glob("*.md")):
        count = len(list(Path(baked).glob("*.md")))
        seed = (
            '<div class="card"><h2>Start from the built-in documents</h2>'
            f"<p>The bot currently answers from {count} documents built into its image. Import "
            "them here so you can manage them. Nothing changes for freelancers.</p>"
            f'<form method=post action="{link(request, "/seed")}">'
            "<button>Import built-in documents</button></form></div>"
        )
    body = (
        '<div class="row"><h1>Documents</h1>'
        f'<a class=button style="margin-left:auto" href="{link(request, "/upload")}">'
        "Upload a PDF</a></div>"
        f"{seed}"
        f'<div class="card">{table}</div>'
        '<p class="note">Live documents are what the bot answers from. It picks up a change on '
        "its next question.</p>"
    )
    return render(request, "Documents", body)


def upload_page(request: web.Request, form=None) -> web.Response:
    body = (
        "<h1>Upload</h1>"
        '<div class="card"><h2>Add a guideline or requirements document</h2>'
        '<p class="note">PDF with selectable text, up to 25 MB. A scanned image cannot be read.</p>'
        f'<form method=post action="{link(request, "/upload")}" enctype="multipart/form-data" '
        'class="row">'
        '<input type=file name=file accept="application/pdf,.pdf" required>'
        '<input type=text name=title placeholder="Title (optional)" size=30>'
        "<button>Upload and draft</button></form></div>"
        '<div class="card"><h2>What happens next</h2><ol class=steps>'
        "<li>The text is read on this server, in a separate restricted process, and drafted into "
        "numbered FAQ entries.</li>"
        "<li>The draft opens for you to review and edit. It is <b>not live</b>: the bot does not "
        "use it yet.</li>"
        "<li>When you publish, the bot answers from it on its next question. You can archive or "
        "delete it again at any time.</li></ol>"
        '<p class="note">The drafting is automatic and imperfect: check each question line and '
        "answer before publishing.</p></div>"
    )
    return render(request, "Upload", body, tab="upload")


def doc_page(request: web.Request, form=None) -> web.Response:
    store, name = store_of(request), doc_name(request)
    doc = store.get_document(name)
    if not doc:
        raise web.HTTPNotFound()
    check = store.validate(name, doc.text)
    problems = "".join(f"<li>{esc(p)}</li>" for p in check.problems)
    warnings = "".join(f"<li>{esc(w)}</li>" for w in check.warnings)
    status = (
        f'<span class="badge {esc(doc.status)}">{STATUS_LABEL[doc.status]}</span> '
        f'<span class="muted">{len(check.entry_ids)} entries'
        f" · Qwen allowed: {'yes' if doc.external_processing_approved else 'no'}"
        f" · changed {esc(short_time(doc.updated_at))} by {esc(doc.updated_by)}</span>"
    )
    pdf = (
        f' · <a href="{link(request, "/pdf/" + doc.source_sha256)}">Source PDF '
        f"({esc(doc.source_filename)})</a>"
        if doc.source_sha256
        else ""
    )
    messages = ""
    if problems:
        messages += f'<ul class="problems">{problems}</ul>'
    if warnings:
        messages += f'<ul class="warnings">{warnings}</ul>'
    if not messages:
        messages = '<p class="muted">Checks passed.</p>'
    qwen_note = (
        "Allow this document to be sent to Qwen (Alibaba Cloud, Singapore) to compose answers. "
        "Leave unticked and a question that matches this document is handed to staff instead "
        "of answered."
    )
    base = link(request, "/doc/" + name)
    actions = []
    if doc.status in ("draft", "archived"):
        actions.append(
            f'<form method=post action="{base}/publish" class="card">'
            f"<h2>{'Publish' if doc.status == 'draft' else 'Restore'}</h2>"
            f"<label class=check><input type=checkbox name=qwen value=1 "
            f"{'checked' if doc.external_processing_approved else ''}>"
            f"<span>{esc(qwen_note)}</span></label><p><button>"
            f"{'Publish to the bot' if doc.status == 'draft' else 'Restore to the bot'}"
            "</button></p></form>"
        )
    if doc.status == "current":
        flip = "0" if doc.external_processing_approved else "1"
        actions.append(
            '<div class="card"><h2>Live document</h2><div class=row>'
            f'<form method=post action="{base}/qwen">'
            f'<input type=hidden name=allow value="{flip}"><button class=secondary>'
            f"{'Stop' if flip == '0' else 'Start'} allowing Qwen</button></form>"
            f'<form method=post action="{base}/archive">'
            "<button class=secondary>Archive (take offline)</button></form></div></div>"
        )
    if doc.status != "current":
        actions.append(
            f'<form method=post action="{base}/delete" class="card">'
            "<h2>Delete permanently</h2>"
            f'<p class="note">Type <b>{esc(name)}</b> to confirm. Saved versions and the activity '
            "log are kept.</p>"
            "<div class=row><input type=text name=confirm autocomplete=off>"
            "<button class=danger>Delete</button></div></form>"
        )
    versions = store.history(name)
    version_rows = "".join(
        f"<tr><td>{esc(short_time(v['at']))}</td><td>{esc(v['by'])}</td><td>{esc(v['note'])}</td>"
        f"<td>{v['size']:,} chars</td><td>"
        f'<form method=post action="{base}/rollback">'
        f'<input type=hidden name=version value="{int(v["id"])}">'
        "<button class=secondary>Use this version</button></form></td></tr>"
        for v in versions
    )
    body = (
        f"<h1>{esc(doc.title)}</h1><p>{status}{pdf}</p>"
        f'<div class="card"><h2>Checks</h2>{messages}</div>'
        f'<form method=post action="{base}/save" class="card"><h2>Text</h2>'
        '<p class="note">Entries start on their own line like <code>A1. Question?</code> '
        "followed by the answer. Edit freely; nothing is live until it is published."
        f"{' Saving a live document updates the bot.' if doc.status == 'current' else ''}</p>"
        f"<textarea name=text spellcheck=false>{esc(doc.text)}</textarea>"
        "<p><button>Save</button></p></form>"
        f"{''.join(actions)}"
        f'<div class="card"><h2>History</h2><table><tr><th>When</th><th>Who</th><th>Change</th>'
        f"<th>Size</th><th></th></tr>{version_rows}</table></div>"
    )
    return render(request, doc.title, body)


def audit_page(request: web.Request, form=None) -> web.Response:
    rows = "".join(
        f"<tr><td>{esc(short_time(r['at']))}</td><td>{esc(r['actor'])}</td>"
        f"<td>{esc(r['action'])}</td><td>{esc(r['target'])}</td><td>{esc(r['detail'])}</td></tr>"
        for r in store_of(request).audit_log(200)
    )
    return render(
        request,
        "Activity",
        "<h1>Activity</h1><div class=card><table><tr><th>When</th><th>Who</th><th>What</th>"
        f"<th>Document</th><th>Detail</th></tr>{rows}</table></div>",
        tab="activity",
    )


def pdf_download(request: web.Request, form=None) -> web.Response:
    digest = request.match_info["sha"]
    found = store_of(request).get_pdf(digest) if re.fullmatch(r"[0-9a-f]{64}", digest) else None
    if not found:
        raise web.HTTPNotFound()
    filename, data = found
    safe = slugify(filename, "source")[:-3] + ".pdf"
    return web.Response(
        body=data,
        content_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{safe}"',
            "Content-Security-Policy": "sandbox",
        },
    )


# ---- actions ---------------------------------------------------------------------------------
def upload(request: web.Request, form=None) -> web.Response:
    file = form.get("file")
    if not isinstance(file, web.FileField):
        raise back(request, "/upload", err="Choose a PDF file first.")
    data = file.file.read(MAX_PDF_BYTES + 1)
    actor, store = request["user"], store_of(request)
    try:
        check_pdf(data)
        # One PDF at a time: each read is a short-lived process with its own memory ceiling.
        with request.app[CONFIG]["extract_lock"]:
            pages = extract_pages_isolated(data)
        digest = store.put_pdf(data, file.filename or "document.pdf", actor)
        title = str(form.get("title") or "").strip() or Path(file.filename or "document").stem
        name = store.unique_name(slugify(title))
        text = draft_markdown(title[:120], file.filename or "document.pdf", pages, store.prefixes())
        store.create_draft(
            name, text, actor, source_sha256=digest, source_filename=file.filename or ""
        )
    except (PdfImportError, StoreError) as error:
        raise back(request, "/upload", err=str(error)) from error
    raise back(request, f"/doc/{name}", ok="Draft created. Review it, then publish.")


def seed(request: web.Request, form=None) -> web.Response:
    baked = request.app[CONFIG].get("baked_dir")
    if not baked:
        raise back(request, "/", err="No built-in documents are configured.")
    imported = store_of(request).import_directory(Path(baked), request["user"])
    raise back(request, "/", ok=f"Imported {len(imported)} documents.")


def guarded(action):
    def handler(request: web.Request, form) -> web.Response:
        store, name = store_of(request), doc_name(request)
        try:
            message = action(request, store, name, form)
        except StoreError as error:
            raise back(request, f"/doc/{name}", err=str(error)) from error
        raise back(request, message[0], ok=message[1])

    return handler


def do_save(request, store, name, form):
    store.save_text(name, str(form.get("text", "")).replace("\r\n", "\n"), request["user"])
    return f"/doc/{name}", "Saved."


def do_publish(request, store, name, form):
    was = store.get_document(name)
    store.publish(name, request["user"], external_processing_approved=form.get("qwen") == "1")
    verb = "Restored" if was and was.status == "archived" else "Published"
    return f"/doc/{name}", f"{verb}. The bot uses it from its next question."


def do_qwen(request, store, name, form):
    allow = form.get("allow") == "1"
    store.set_external_approval(name, allow, request["user"])
    return f"/doc/{name}", "Qwen is now allowed." if allow else "Qwen is no longer allowed."


def do_archive(request, store, name, form):
    store.archive(name, request["user"])
    return f"/doc/{name}", "Archived. The bot no longer answers from it."


def do_delete(request, store, name, form):
    if form.get("confirm") != name:
        raise StoreError("Type the file name exactly to confirm the deletion.")
    store.delete(name, request["user"])
    return "/", f"Deleted {name}."


def do_rollback(request, store, name, form):
    try:
        version = int(form.get("version", ""))
    except ValueError as error:
        raise StoreError("Choose a version.") from error
    store.rollback(name, version, request["user"])
    return f"/doc/{name}", "Restored that version."


def create_app(
    store: KnowledgeStore,
    oauth: OAuthConfig,
    baked_dir: Path | None = None,
    prefix: str = "",
    require_https: bool = False,
) -> web.Application:
    app = web.Application(middlewares=[security], client_max_size=MAX_REQUEST_BYTES)
    app[STORE] = store
    app[CONFIG] = {
        "oauth": oauth,
        "baked_dir": baked_dir,
        "prefix": prefix.rstrip("/"),
        "require_https": require_https,
        "extract_lock": threading.Lock(),
    }
    app.add_routes(
        [
            web.get("/login", login),
            web.get("/auth/callback", callback),
            web.get("/logout", logout),
            web.get("/", threaded(index)),
            web.get("/upload", threaded(upload_page)),
            web.get("/audit", threaded(audit_page)),
            web.get("/doc/{name}", threaded(doc_page)),
            web.get("/pdf/{sha}", threaded(pdf_download)),
            web.post("/upload", threaded(upload)),
            web.post("/seed", threaded(seed)),
            web.post("/doc/{name}/save", threaded(guarded(do_save))),
            web.post("/doc/{name}/publish", threaded(guarded(do_publish))),
            web.post("/doc/{name}/qwen", threaded(guarded(do_qwen))),
            web.post("/doc/{name}/archive", threaded(guarded(do_archive))),
            web.post("/doc/{name}/delete", threaded(guarded(do_delete))),
            web.post("/doc/{name}/rollback", threaded(guarded(do_rollback))),
        ]
    )
    return app
