import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import traceback
from collections import defaultdict, deque
from contextlib import closing
from pathlib import Path

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import agent
import rag
import tools

BASE = Path(__file__).parent
DB_PATH = BASE / "users.db"

AGENCY_PASSWORD = os.getenv("AGENCY_PASSWORD", "Agency@2026")   # password of the 4 agency accounts (set it in .env)
SESSION_DAYS = 7
PBKDF2_ITERATIONS = 600_000
COOKIE = "session"
MAX_MESSAGE_CHARS = 1000
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

app = FastAPI(title="Karachi Homes Realty Assistant")
lock = threading.Lock()   # rag keeps some state in memory: one question at a time
AGENT_MODE = os.getenv("AGENT_MODE", "1") == "1"  # 0 = plain RAG answers, no tools
histories = {}            # chat_id -> list of (user_message, bot_reply) for follow-up questions
attempts = defaultdict(deque)  # rate-limit buckets: key -> timestamps


# ---------------------------------------------------------------- database
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    with closing(db()) as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'agency',
            agency_id INTEGER,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            expires_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            agency_id INTEGER,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
            role TEXT NOT NULL,
            text TEXT NOT NULL,
            cards TEXT,
            info TEXT,
            created_at INTEGER NOT NULL
        );
        """)
        ucols = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}   # upgrade older databases
        if "role" not in ucols:
            conn.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'agency'")
        if "agency_id" not in ucols:
            conn.execute("ALTER TABLE users ADD COLUMN agency_id INTEGER")
        if "agency_id" not in {r["name"] for r in conn.execute("PRAGMA table_info(chats)")}:
            conn.execute("ALTER TABLE chats ADD COLUMN agency_id INTEGER")
        conn.execute("UPDATE chats SET agency_id = user_id WHERE agency_id IS NULL")
        seed_agencies(conn)
        conn.commit()


def agency_email(name):
    return re.sub(r"[^a-z0-9]+", "", name.lower()) + "@karachihomes.pk"


def seed_agencies(conn):
    """The 4 fixed agencies (DHA, Bahria Town, Gulshan-e-Iqbal, Malir). Customers of old agencies move to DHA."""
    ids = {}
    for name in tools.AGENCY_AREAS:
        row = conn.execute("SELECT id FROM users WHERE email = ?", (agency_email(name),)).fetchone()
        if not row:
            cur = conn.execute("INSERT INTO users (name, email, password_hash, role, agency_id, created_at) VALUES (?,?,?,?,NULL,?)",
                               (name, agency_email(name), hash_password(AGENCY_PASSWORD), "agency", int(time.time())))
            ids[name] = cur.lastrowid
        else:
            ids[name] = row["id"]
    marks = ",".join("?" * len(ids))
    first = ids["DHA"]
    conn.execute(f"UPDATE users SET agency_id = ? WHERE role = 'customer' AND (agency_id IS NULL OR agency_id NOT IN ({marks}))",
                 (first, *ids.values()))
    conn.execute(f"UPDATE chats SET agency_id = ? WHERE agency_id NOT IN ({marks}) AND user_id IN "
                 "(SELECT id FROM users WHERE role = 'customer')", (first, *ids.values()))


# ---------------------------------------------------------------- passwords
def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password, stored):
    try:
        _, iterations, salt_hex, hash_hex = stored.split("$")
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), int(iterations))
    except Exception:
        return False
    return hmac.compare_digest(digest.hex(), hash_hex)


DUMMY_HASH = hash_password("dummy-password")  # keeps login timing similar for unknown emails


# ---------------------------------------------------------------- sessions
def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def start_session(conn, user_id, response):
    token = secrets.token_urlsafe(32)
    expires = int(time.time()) + SESSION_DAYS * 86400
    # only a hash of the token is stored, so a leaked database cannot be used to log in
    conn.execute("INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                 (token_hash(token), user_id, expires))
    conn.commit()
    # add secure=True when the site is served over HTTPS
    response.set_cookie(COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax",
                        secure=os.getenv("COOKIE_SECURE") == "1")   # COOKIE_SECURE=1 on the HTTPS live site


def current_user(request: Request):
    token = request.cookies.get(COOKIE)
    if not token:
        raise HTTPException(401, "Please log in.")
    with closing(db()) as conn:
        row = conn.execute(
            "SELECT u.id, u.name, u.email, u.role, u.agency_id, a.name AS agency_name FROM sessions s "
            "JOIN users u ON u.id = s.user_id LEFT JOIN users a ON a.id = u.agency_id "
            "WHERE s.token_hash = ? AND s.expires_at > ?",
            (token_hash(token), int(time.time())),
        ).fetchone()
    if not row:
        raise HTTPException(401, "Your session has expired. Please log in again.")
    return dict(row)


def agency_only(user=Depends(current_user)):
    if user["role"] != "agency":
        raise HTTPException(403, "This page is only for agency accounts.")
    return user


def customer_only(user=Depends(current_user)):
    if user["role"] != "customer":
        raise HTTPException(403, "This page is only for customer accounts.")
    return user


def owner_id(user):
    """The agency whose data this account works with: a customer's agency, or the agency itself."""
    return user["agency_id"] if user["role"] == "customer" else user["id"]


def user_payload(u):
    agency = u.get("agency_name") or (u["name"] if u["role"] == "agency" else None)
    return {"name": u["name"], "email": u["email"], "role": u["role"], "agency_name": agency}


# ---------------------------------------------------------------- rate limiting
def is_blocked(key, limit, window):
    now = time.time()
    q = attempts[key]
    while q and now - q[0] > window:
        q.popleft()
    return len(q) >= limit


def record(key):
    attempts[key].append(time.time())


def client_ip(request):
    return request.client.host if request.client else "unknown"


# ---------------------------------------------------------------- chats
def latest_chat_id(conn, user_id, agency_id):
    row = conn.execute("SELECT id FROM chats WHERE user_id = ? ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()
    if row:
        return row["id"]
    cur = conn.execute("INSERT INTO chats (user_id, agency_id, created_at) VALUES (?, ?, ?)",
                       (user_id, agency_id, int(time.time())))
    conn.commit()
    return cur.lastrowid


def rag_history(conn, chat_id):
    """Rebuild (user, bot) pairs from the database so follow-up questions keep working after a restart."""
    rows = conn.execute("SELECT role, text FROM messages WHERE chat_id = ? ORDER BY id", (chat_id,)).fetchall()
    pairs, pending = [], None
    for r in rows:
        if r["role"] == "user":
            pending = r["text"]
        elif pending is not None:
            pairs.append((pending, r["text"]))
            pending = None
    return pairs[-6:]


# ---------------------------------------------------------------- errors and headers
@app.exception_handler(HTTPException)
async def http_error(request, exc):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    return JSONResponse({"error": "Invalid request."}, status_code=400)


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )
    return response


# ---------------------------------------------------------------- request models
class SignupRequest(BaseModel):
    name: str
    email: str
    password: str
    role: str = "customer"           # only customers can sign up; the 4 agency accounts are created by the platform
    agency_id: int | None = None     # customers choose the agency they chat with


class LoginRequest(BaseModel):
    email: str = ""
    password: str
    role: str | None = None          # the option chosen on the landing page
    agency_id: int | None = None     # agency staff log in by choosing their agency


class ChatRequest(BaseModel):
    message: str


# ---------------------------------------------------------------- routes
@app.get("/sw.js")
def service_worker():
    """The service worker must be served from the site root so it can control the whole site."""
    return FileResponse(BASE / "static" / "sw.js", media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})


@app.get("/manifest.json")
def web_manifest():
    return FileResponse(BASE / "static" / "manifest.json", media_type="application/manifest+json")


@app.get("/")
def home():
    return FileResponse(BASE / "static" / "index.html")


@app.get("/properties")
def browse(type: str | None = None, bedrooms: int | None = None, max_price: float | None = None, user=Depends(customer_only)):
    """Website search bar / featured listings: only the customer's own agency area."""
    cards = tools.browse_properties(tools.agency_societies(user["agency_name"]), type, bedrooms, max_price)
    return {"area": user["agency_name"], "cards": cards}


@app.get("/agencies")
def list_agencies():
    with closing(db()) as conn:
        marks = ",".join("?" * len(tools.AGENCY_AREAS))
        rows = conn.execute(f"SELECT id, name FROM users WHERE role = 'agency' AND name IN ({marks}) ORDER BY id",
                            tuple(tools.AGENCY_AREAS)).fetchall()
    return {"agencies": [dict(r) for r in rows]}


@app.post("/signup")
def signup(req: SignupRequest, request: Request, response: Response):
    ip_key = f"signup:{client_ip(request)}"
    if is_blocked(ip_key, 10, 3600):
        raise HTTPException(429, "Too many sign-ups from this device. Please try again later.")
    record(ip_key)

    name = " ".join(req.name.split())
    email = req.email.strip().lower()
    if req.role == "agency":
        raise HTTPException(403, "The 4 agency accounts are created by the platform. Please log in as Agency.")
    if req.role != "customer":
        raise HTTPException(400, "Please choose Customer or Agency.")
    if not 1 <= len(name) <= 60:
        raise HTTPException(400, "Please enter a name (up to 60 characters).")
    if len(email) > 254 or not EMAIL_RE.match(email):
        raise HTTPException(400, "Please enter a valid email address.")
    if not 8 <= len(req.password) <= 128:
        raise HTTPException(400, "Password must be 8 to 128 characters long.")

    pw_hash = hash_password(req.password)
    with closing(db()) as conn:
        agency_id = agency_name = None
        if req.role == "customer":
            ag = conn.execute("SELECT id, name FROM users WHERE id = ? AND role = 'agency'", (req.agency_id,)).fetchone() if req.agency_id else None
            if ag and ag["name"] not in tools.AGENCY_AREAS:
                ag = None
            if not ag:
                raise HTTPException(400, "Please choose a valid agency.")
            agency_id, agency_name = ag["id"], ag["name"]
        try:
            cur = conn.execute("INSERT INTO users (name, email, password_hash, role, agency_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                               (name, email, pw_hash, req.role, agency_id, int(time.time())))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "This email is already registered. Please log in.")
        conn.commit()
        start_session(conn, cur.lastrowid, response)
    return {"user": {"name": name, "email": email, "role": req.role, "agency_name": agency_name}}


@app.post("/login")
def login(req: LoginRequest, request: Request, response: Response):
    email = req.email.strip().lower()[:254]
    by_agency = req.role == "agency" and req.agency_id is not None
    key = f"login:{'agency' + str(req.agency_id) if by_agency else email}:{client_ip(request)}"
    if is_blocked(key, 5, 600):
        raise HTTPException(429, "Too many failed attempts. Please try again in 10 minutes.")

    with closing(db()) as conn:
        base = ("SELECT u.id, u.name, u.email, u.role, u.password_hash, a.name AS agency_name FROM users u "
                "LEFT JOIN users a ON a.id = u.agency_id WHERE ")
        if by_agency:
            row = conn.execute(base + "u.id = ? AND u.role = 'agency'", (req.agency_id,)).fetchone()
        else:
            row = conn.execute(base + "u.email = ?", (email,)).fetchone()
        ok = verify_password(req.password[:128], row["password_hash"] if row else DUMMY_HASH)
        if not row or not ok:
            record(key)
            raise HTTPException(401, "Invalid email or password.")
        if req.role and req.role != row["role"]:
            raise HTTPException(403, f"This is a {row['role']} account. Choose '{row['role'].title()}' above and log in again.")
        attempts.pop(key, None)
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (int(time.time()),))
        start_session(conn, row["id"], response)
    agency = row["agency_name"] or (row["name"] if row["role"] == "agency" else None)
    return {"user": {"name": row["name"], "email": row["email"], "role": row["role"], "agency_name": agency}}


@app.post("/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get(COOKIE)
    if token:
        with closing(db()) as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),))
            conn.commit()
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.get("/me")
def me(user=Depends(current_user)):
    return {"user": user_payload(user)}


@app.get("/history")
def get_history(user=Depends(current_user)):
    with closing(db()) as conn:
        chat_id = latest_chat_id(conn, user["id"], owner_id(user))
        rows = conn.execute("SELECT id, role, text, cards, info FROM messages WHERE chat_id = ? ORDER BY id",
                            (chat_id,)).fetchall()
    return {"messages": [
        {"id": r["id"], "role": r["role"], "text": r["text"],
         "cards": json.loads(r["cards"]) if r["cards"] else [],
         "info": json.loads(r["info"]) if r["info"] else None}
        for r in rows
    ]}


class ReplyRequest(BaseModel):
    text: str


@app.get("/updates")
def updates(after: int = 0, user=Depends(current_user)):
    with closing(db()) as conn:
        chat_id = latest_chat_id(conn, user["id"], owner_id(user))
    return tools.chat_updates(user["id"], owner_id(user), chat_id, after)


@app.get("/inbox")
def get_inbox(user=Depends(agency_only)):
    return {"items": tools.inbox_list(user["id"])}


@app.get("/inbox/{esc_id}")
def get_inbox_thread(esc_id: int, user=Depends(agency_only)):
    data = tools.inbox_thread(user["id"], esc_id)
    if not data:
        raise HTTPException(404, "Not found.")
    return data


@app.post("/inbox/{esc_id}/reply")
def post_inbox_reply(esc_id: int, req: ReplyRequest, user=Depends(agency_only)):
    result = tools.inbox_reply(user["id"], esc_id, req.text)
    if "error" in result:
        raise HTTPException(404 if result["error"] == "not found" else 400, result["error"])
    return {"ok": True}


@app.post("/inbox/{esc_id}/resolve")
def post_inbox_resolve(esc_id: int, user=Depends(agency_only)):
    if not tools.inbox_resolve(user["id"], esc_id):
        raise HTTPException(404, "Not found.")
    return {"ok": True}


class DocUpload(BaseModel):
    title: str = ""
    text: str = ""


@app.get("/agency/docs")
def agency_docs(user=Depends(agency_only)):
    return {"docs": tools.list_docs(user["id"])}


@app.post("/agency/docs")
def agency_doc_add(req: DocUpload, user=Depends(agency_only)):
    with lock:
        result = tools.add_doc(user["id"], req.title, req.text)
    if result.get("error"):
        return JSONResponse({"error": result["error"]}, status_code=400)
    return result


@app.delete("/agency/docs/{doc_id}")
def agency_doc_delete(doc_id: int, user=Depends(agency_only)):
    if not tools.delete_doc(user["id"], doc_id):
        raise HTTPException(404, "Not found.")
    return {"ok": True}


@app.get("/agency/customers")
def agency_customers(user=Depends(agency_only)):
    return {"customers": tools.customer_list(user["id"])}


@app.get("/agency/customers/{customer_id}")
def agency_customer(customer_id: int, user=Depends(agency_only)):
    data = tools.customer_thread(user["id"], customer_id)
    if not data:
        raise HTTPException(404, "Not found.")
    return data


@app.get("/conversations/{chat_id}")
def get_conversation(chat_id: int, user=Depends(agency_only)):
    data = tools.conversation_thread(user["id"], chat_id)
    if not data:
        raise HTTPException(404, "Not found.")
    return data


@app.get("/my/activity")
def my_activity(user=Depends(customer_only)):
    return tools.customer_activity(user["id"], user["agency_id"])


@app.get("/dashboard")
def get_dashboard(user=Depends(agency_only)):
    return tools.dashboard(user["id"])


@app.post("/new_chat")
def new_chat(user=Depends(current_user)):
    with closing(db()) as conn:
        chat_id = latest_chat_id(conn, user["id"], owner_id(user))
        count = conn.execute("SELECT COUNT(*) FROM messages WHERE chat_id = ?", (chat_id,)).fetchone()[0]
        if count:  # an empty chat is reused instead of creating another one
            conn.execute("INSERT INTO chats (user_id, agency_id, created_at) VALUES (?, ?, ?)",
                         (user["id"], owner_id(user), int(time.time())))
            conn.commit()
    return {"ok": True}


def answer_question(message, hist, user_id, chat_id=None, customer_id=None, agency_name=None):
    """Run the tool-calling agent. The agency's area limit is applied inside the tools."""
    with lock:
        if AGENT_MODE:
            result = agent.run(message, hist, user_id, chat_id, customer_id, agency_name)
            hist.append((message, result["reply"]))
            return result["reply"], result["info"], result["cards"]
        reply = rag.ask(message, hist)   # AGENT_MODE=0 only: plain RAG, not limited to the agency area
        info = dict(rag.last_stats)
        return reply, info, info.pop("cards", [])


@app.post("/chat")
def chat(req: ChatRequest, user=Depends(customer_only)):
    message = req.message.strip()
    if not message:
        raise HTTPException(400, "Empty message.")
    if len(message) > MAX_MESSAGE_CHARS:
        raise HTTPException(400, f"Message too long (maximum {MAX_MESSAGE_CHARS} characters).")

    rate_key = f"chat:{user['id']}"
    if is_blocked(rate_key, 15, 60):
        raise HTTPException(429, "You are sending messages too fast. Please wait a moment.")
    record(rate_key)

    with closing(db()) as conn:
        chat_id = latest_chat_id(conn, user["id"], owner_id(user))
        hist = histories.get(chat_id)
        if hist is None:
            hist = histories[chat_id] = rag_history(conn, chat_id)

    if tools.has_open_handoff(owner_id(user), chat_id):
        # a human agent has taken over this chat: store the customer's message for the inbox, no AI answer
        with closing(db()) as conn:
            conn.execute("INSERT INTO messages (chat_id, role, text, cards, info, created_at) VALUES (?, 'user', ?, NULL, NULL, ?)",
                         (chat_id, message, int(time.time())))
            conn.commit()
        return {"reply": None, "info": None, "cards": [], "handoff": True}

    try:
        reply, info, cards = answer_question(message, hist, owner_id(user), chat_id, user["id"], user["agency_name"])
    except Exception as e:
        traceback.print_exc()  # the full error stays in the server terminal
        low = str(e).lower()
        if "429" in low or "rate" in low or "limit" in low:
            raise HTTPException(503, "The AI service is busy or its usage limit was reached. Please try again later.")
        raise HTTPException(500, "Sorry, the assistant could not answer right now. Please try again.")

    del hist[:-20]
    now = int(time.time())
    with closing(db()) as conn:
        conn.execute("INSERT INTO messages (chat_id, role, text, cards, info, created_at) VALUES (?, 'user', ?, NULL, NULL, ?)",
                     (chat_id, message, now))
        conn.execute("INSERT INTO messages (chat_id, role, text, cards, info, created_at) VALUES (?, 'bot', ?, ?, ?, ?)",
                     (chat_id, reply, json.dumps(cards), json.dumps(info), now))
        conn.commit()
    return {"reply": reply, "info": info, "cards": cards}


app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")   # images, later the PWA files
init_db()
tools.init_tables()

if __name__ == "__main__":
    # on a host like Render the PORT variable is set and the app must listen on all interfaces
    uvicorn.run(app, host="0.0.0.0" if os.getenv("PORT") else "127.0.0.1", port=int(os.getenv("PORT", "8000")))
