"""Tools the agent can call.

Every tool gets a ctx dict. ctx["user_id"] (the agency account) is set by the server and
can never be chosen by the LLM, so one agency cannot read or change another agency's data.
"""
import json
import os
import re
import smtplib
import sqlite3
import ssl
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path

import rag

DB_PATH = Path(__file__).parent / "users.db"
PKT = timezone(timedelta(hours=5))          # Pakistan time
SLOTS = ["11:00", "13:00", "15:00", "17:00"]  # site visit slots (company policy)
NOTICE_HOURS = 24                             # visits need 24 hours notice
MAX_DAYS_AHEAD = 60
# the agency's automatic discount rules (percent). The agent can offer these without a human.
CASH_DISCOUNT, VISIT_DISCOUNT, HOT_DISCOUNT = 3.0, 1.0, 1.0
MAX_AUTO_DISCOUNT = float(os.getenv("MAX_AUTO_DISCOUNT", "5"))
MAX_EMAILS_PER_DAY = int(os.getenv("MAX_EMAILS_PER_DAY", "30"))   # per agency, protects against abuse


# ---------------------------------------------------------------- database
def _db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_tables():
    with closing(_db()) as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name TEXT, phone TEXT, email TEXT, budget_crore REAL, society TEXT,
            bedrooms INTEGER, timeline_months INTEGER, notes TEXT,
            score INTEGER, label TEXT, created_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS bookings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name TEXT, phone TEXT, visit_date TEXT, slot TEXT, property_id TEXT,
            status TEXT DEFAULT 'confirmed', created_at INTEGER,
            email TEXT, email_sent INTEGER DEFAULT 0, email_sent_at INTEGER,
            UNIQUE (user_id, visit_date, slot)
        );
        CREATE TABLE IF NOT EXISTS escalations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            reason TEXT, name TEXT, contact TEXT, created_at INTEGER,
            chat_id INTEGER, status TEXT DEFAULT 'open'
        );
        CREATE TABLE IF NOT EXISTS offers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            chat_id INTEGER, phone TEXT, price_text TEXT, offered_percent REAL,
            discount_text TEXT, final_text TEXT, conditions TEXT, created_at INTEGER
        );
        """)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(escalations)")}   # upgrade older databases
        if "chat_id" not in cols:
            conn.execute("ALTER TABLE escalations ADD COLUMN chat_id INTEGER")
        if "status" not in cols:
            conn.execute("ALTER TABLE escalations ADD COLUMN status TEXT DEFAULT 'open'")
        bcols = {r["name"] for r in conn.execute("PRAGMA table_info(bookings)")}
        for col, ddl in (("email", "TEXT"), ("email_sent", "INTEGER DEFAULT 0"), ("email_sent_at", "INTEGER")):
            if col not in bcols:
                conn.execute(f"ALTER TABLE bookings ADD COLUMN {col} {ddl}")
        for table in ("leads", "bookings", "offers", "escalations"):     # which customer account created the row
            if "customer_id" not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN customer_id INTEGER")
        conn.commit()


# ---------------------------------------------------------------- input cleaning
def _text(v, n=200):
    if v is None:
        return None
    s = " ".join(str(v).split())[:n]
    return s or None


def _num(v):
    try:
        return float(v) if v is not None and str(v).strip() != "" else None
    except (TypeError, ValueError):
        return None


def _int(v):
    x = _num(v)
    return int(x) if x is not None else None


def _phone(v):
    s = _text(v, 30)
    if not s or not re.fullmatch(r"[+\d][\d\s\-()]{5,}", s):
        return None
    return s if 7 <= len(re.sub(r"\D", "", s)) <= 15 else None


def _email(v):
    s = _text(v, 120)
    return s if s and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", s) else None


def _parse_date(v):
    try:
        return datetime.strptime(str(v).strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def _norm_slot(v):
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", str(v or "").strip().lower())
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    if not ap and 1 <= h <= 7:
        h += 12
    return f"{h:02d}:{mi:02d}"


def _free_slots(conn, user_id, day):
    taken = {r["slot"] for r in conn.execute(
        "SELECT slot FROM bookings WHERE user_id = ? AND visit_date = ? AND status = 'confirmed'",
        (user_id, day.isoformat()))}
    now = datetime.now(PKT)
    free = []
    for s in SLOTS:
        h, m = map(int, s.split(":"))
        when = datetime(day.year, day.month, day.day, h, m, tzinfo=PKT)
        if s not in taken and when >= now + timedelta(hours=NOTICE_HOURS):
            free.append(s)
    return free


def _date_error(day):
    today = datetime.now(PKT).date()
    if day is None:
        return "date must be in YYYY-MM-DD format"
    if day < today or day > today + timedelta(days=MAX_DAYS_AHEAD):
        return f"choose a date within the next {MAX_DAYS_AHEAD} days"
    return None


# ---------------------------------------------------------------- tools
def search_properties(ctx, society=None, type=None, bedrooms=None, max_price_crore=None,
                      min_price_crore=None, query=None):
    f = {}
    if society in rag.VALID_SOCIETIES:
        f["society"] = society
    if type in rag.VALID_TYPES:
        f["type"] = type
    if _int(bedrooms) is not None:
        f["bedrooms"] = _int(bedrooms)
    if _num(max_price_crore) is not None:
        f["max_price_crore"] = _num(max_price_crore)
    if _num(min_price_crore) is not None:
        f["min_price_crore"] = _num(min_price_crore)
    text = _text(query, 200) or " ".join(filter(None, [
        type, f"in {society}" if society else None,
        f"{f['bedrooms']} bedrooms" if "bedrooms" in f else None])) or "property in Karachi"
    res = rag.properties.query(query_texts=[text], n_results=rag.N_PROPERTIES, where=rag.build_where(f))
    docs, metas, ids = res["documents"][0], res["metadatas"][0], res["ids"][0]
    cards = rag.make_cards(docs, metas)
    for card, pid in zip(cards, ids):
        card["id"] = pid
    if cards:
        ctx["cards"] = cards   # the page shows these as property cards
    return {"count": len(cards), "note": "shown to the user as cards, do not list them again",
            "properties": [{"id": c["id"], "area": c["area"], "society": c["society"], "type": c["type"],
                            "size_sqyd": c["size_sqyd"], "bedrooms": c["bedrooms"], "baths": c["baths"],
                            "price": "Rs " + c["price_text"]} for c in cards]}


def search_knowledge(ctx, question):
    q = _text(question, 300)
    if not q:
        return {"error": "question is required"}
    res = rag.knowledge.query(query_texts=[q], n_results=rag.N_KNOWLEDGE)
    return {"results": [{"source": m.get("source"), "text": d}
                        for d, m in zip(res["documents"][0], res["metadatas"][0])]}


def calculate_installment(ctx, price_crore, down_payment_percent, months):
    price, pct, n = _num(price_crore), _num(down_payment_percent), _int(months)
    if price is None or not 0.01 <= price <= 1000:
        return {"error": "price_crore must be between 0.01 and 1000 (80 lakh = 0.8)"}
    if pct is None or not 0 <= pct <= 90:
        return {"error": "down_payment_percent must be between 0 and 90"}
    if n is None or not 1 <= n <= 120:
        return {"error": "months must be between 1 and 120"}
    total = round(price * 10_000_000)
    down = round(total * pct / 100)
    balance = total - down
    monthly = round(balance / n)
    return {"price": "Rs " + rag.fmt_price(total), "down_payment": "Rs " + rag.fmt_price(down),
            "down_payment_rupees": down, "balance": "Rs " + rag.fmt_price(balance),
            "months": n, "monthly_installment": "Rs " + rag.fmt_price(monthly),
            "monthly_installment_rupees": monthly}


def save_lead(ctx, name, phone=None, email=None, budget_crore=None, society=None,
              bedrooms=None, timeline_months=None, notes=None):
    name, phone, email = _text(name, 80), _phone(phone), _email(email)
    if not name or not (phone or email):
        return {"error": "need the customer's name and a valid phone number or email"}
    budget, months, beds = _num(budget_crore), _int(timeline_months), _int(bedrooms)
    soc = society if society in rag.VALID_SOCIETIES else None
    score = 2  # contact details given
    score += 2 if budget else 0
    score += 1 if soc else 0
    if months is not None:
        score += 4 if months <= 1 else 3 if months <= 3 else 2 if months <= 6 else 1
    label = "Hot" if score >= 7 else "Warm" if score >= 4 else "Cold"
    with closing(_db()) as conn:
        row = conn.execute("SELECT id FROM leads WHERE user_id = ? AND ((? IS NOT NULL AND phone = ?) "
                           "OR (? IS NOT NULL AND email = ?))", (ctx["user_id"], phone, phone, email, email)).fetchone()
        values = (name, phone, email, budget, soc, beds, months, _text(notes, 300), score, label)
        if row:
            conn.execute("UPDATE leads SET name=?, phone=?, email=?, budget_crore=?, society=?, bedrooms=?, "
                         "timeline_months=?, notes=?, score=?, label=? WHERE id = ? AND user_id = ?",
                         values + (row["id"], ctx["user_id"]))
            lead_id, updated = row["id"], True
        else:
            cur = conn.execute("INSERT INTO leads (user_id, name, phone, email, budget_crore, society, bedrooms, "
                               "timeline_months, notes, score, label, created_at, customer_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (ctx["user_id"],) + values + (int(time.time()), ctx.get("customer_id")))
            lead_id, updated = cur.lastrowid, False
        conn.commit()
    return {"lead_id": lead_id, "label": label, "score": score, "updated_existing": updated}


def check_available_slots(ctx, date):
    day = _parse_date(date)
    err = _date_error(day)
    if err:
        return {"error": err}
    with closing(_db()) as conn:
        free = _free_slots(conn, ctx["user_id"], day)
    return {"date": day.isoformat(), "weekday": day.strftime("%A"), "free_slots": free,
            "note": "visits need 24 hours notice; Sunday visits are by appointment only"}


def book_site_visit(ctx, name, phone, date, slot, property_id=None):
    name, phone = _text(name, 80), _phone(phone)
    if not name or not phone:
        return {"error": "need the customer's name and a valid phone number"}
    day = _parse_date(date)
    err = _date_error(day)
    if err:
        return {"error": err}
    s = _norm_slot(slot)
    if s not in SLOTS:
        return {"error": f"slot must be one of {SLOTS}"}
    pid = property_id if isinstance(property_id, str) and re.fullmatch(r"P\d{4}", property_id) else None
    with closing(_db()) as conn:
        free = _free_slots(conn, ctx["user_id"], day)
        if s not in free:
            return {"error": "that slot is not available (taken, or less than 24 hours away)", "free_slots": free}
        try:
            conn.execute("INSERT INTO bookings (user_id, name, phone, visit_date, slot, property_id, created_at, customer_id) "
                         "VALUES (?,?,?,?,?,?,?,?)", (ctx["user_id"], name, phone, day.isoformat(), s, pid, int(time.time()),
                                                      ctx.get("customer_id")))
            conn.commit()
        except sqlite3.IntegrityError:
            return {"error": "that slot was just taken", "free_slots": _free_slots(conn, ctx["user_id"], day)}
    return {"booked": True, "name": name, "date": day.isoformat(), "weekday": day.strftime("%A"), "slot": s}


def escalate_to_agent(ctx, reason, name=None, contact=None):
    reason = _text(reason, 300)
    if not reason:
        return {"error": "reason is required"}
    name, contact, chat_id = _text(name, 80), _text(contact, 80), ctx.get("chat_id")
    with closing(_db()) as conn:
        # a customer who already has an open request is not recorded twice
        dup = conn.execute(
            "SELECT id FROM escalations WHERE user_id = ? AND status = 'open' AND "
            "((? IS NOT NULL AND chat_id = ?) OR (? IS NOT NULL AND contact = ?) OR reason = ?)",
            (ctx["user_id"], chat_id, chat_id, contact, contact, reason)).fetchone()
        if not dup:
            conn.execute("INSERT INTO escalations (user_id, reason, name, contact, chat_id, status, created_at, customer_id) "
                         "VALUES (?,?,?,?,?,'open',?,?)", (ctx["user_id"], reason, name, contact, chat_id, int(time.time()),
                                                         ctx.get("customer_id")))
            conn.commit()
    return {"escalated": True, "already_recorded": bool(dup),
            "message": "a human agent has been notified and will reply in this same chat"}


def calculate_emi(ctx, price_crore, down_payment_percent, years, annual_rate_percent):
    """Bank financing: monthly EMI with interest (the standard reducing-balance formula)."""
    price, pct, yrs, rate = _num(price_crore), _num(down_payment_percent), _num(years), _num(annual_rate_percent)
    if price is None or not 0.01 <= price <= 1000:
        return {"error": "price_crore must be between 0.01 and 1000 (80 lakh = 0.8)"}
    if pct is None or not 0 <= pct <= 90:
        return {"error": "down_payment_percent must be between 0 and 90"}
    if yrs is None or not 1 <= yrs <= 30:
        return {"error": "years must be between 1 and 30"}
    if rate is None or not 0 <= rate <= 40:
        return {"error": "annual_rate_percent must be between 0 and 40"}
    total = round(price * 10_000_000)
    down = round(total * pct / 100)
    loan = total - down
    n = round(yrs * 12)
    r = rate / 1200
    emi = round(loan / n) if r == 0 else round(loan * r * (1 + r) ** n / ((1 + r) ** n - 1))
    payable = emi * n
    return {"price": "Rs " + rag.fmt_price(total), "down_payment": "Rs " + rag.fmt_price(down),
            "loan_amount": "Rs " + rag.fmt_price(loan), "years": yrs, "months": n, "annual_rate_percent": rate,
            "monthly_emi": "Rs " + rag.fmt_price(emi), "monthly_emi_rupees": emi,
            "total_payable": "Rs " + rag.fmt_price(payable), "total_interest": "Rs " + rag.fmt_price(payable - loan),
            "note": "estimate only: a bank's real rate, fees and approval decide the final figures"}


def _send_email(msg):
    """Gmail SMTP with an App Password (GMAIL_ADDRESS, GMAIL_APP_PASSWORD in .env)."""
    address, password = os.getenv("GMAIL_ADDRESS"), os.getenv("GMAIL_APP_PASSWORD")
    if not address or not password:
        raise RuntimeError("email is not configured")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15, context=ssl.create_default_context()) as server:
        server.login(address, password.replace(" ", ""))
        server.send_message(msg)


def _safe_name(v, n=60):
    return re.sub(r"[^\w\s.'-]", "", " ".join(str(v or "").split()))[:n].strip()


def send_confirmation(ctx, to_email, customer_phone, date, slot):
    """E-mail a visit confirmation. Fixed template, only for a real booking, one e-mail per booking."""
    email, phone, day, s = _email(to_email), _phone(customer_phone), _parse_date(date), _norm_slot(slot)
    if not email or " " in str(to_email):
        return {"error": "a valid email address is needed"}
    if not phone or day is None or s not in SLOTS:
        return {"error": "need the booking's phone number, date (YYYY-MM-DD) and slot"}
    uid = ctx["user_id"]
    with closing(_db()) as conn:
        b = conn.execute("SELECT id, name, phone, property_id, email_sent FROM bookings WHERE user_id = ? AND "
                         "visit_date = ? AND slot = ? AND status = 'confirmed'", (uid, day.isoformat(), s)).fetchone()
        if not b or _digits(b["phone"]) != _digits(phone):
            return {"error": "no confirmed booking found for that phone, date and slot"}
        if b["email_sent"]:
            return {"error": "a confirmation was already sent for this booking"}
        sent_today = conn.execute("SELECT COUNT(*) FROM bookings WHERE user_id = ? AND email_sent = 1 AND email_sent_at > ?",
                                  (uid, int(time.time()) - 86400)).fetchone()[0]
        if sent_today >= MAX_EMAILS_PER_DAY:
            return {"error": "the daily email limit was reached, no email was sent"}
        agency = _safe_name(conn.execute("SELECT name FROM users WHERE id = ?", (uid,)).fetchone()["name"]) or "Our agency"
        name = _safe_name(b["name"]) or "Customer"
        prop = f"Property: {b['property_id']}\n" if b["property_id"] else ""
        msg = EmailMessage()
        msg["From"] = formataddr((agency, os.getenv("GMAIL_ADDRESS") or "noreply@example.com"))
        msg["To"] = email
        msg["Subject"] = "Your site visit is confirmed"
        msg.set_content(f"Dear {name},\n\nYour site visit with {agency} is confirmed.\n\n"
                        f"Date: {day.strftime('%A, %d %B %Y')}\nTime: {s}\n{prop}\n"
                        "Site visits are free. Please arrive a few minutes early. If you need to change the time, "
                        "tell us at least 3 hours before the visit.\n\n"
                        f"This is an automated message from {agency}.\n")
        try:
            _send_email(msg)
        except RuntimeError:
            print("email not sent: GMAIL_ADDRESS or GMAIL_APP_PASSWORD is missing in .env")   # server log only
            return {"error": "email is not set up on this server, so no email was sent"}
        except Exception as e:
            print("email failed:", type(e).__name__)   # details stay in the server log, never in the chat
            return {"error": "the email could not be sent"}
        conn.execute("UPDATE bookings SET email = ?, email_sent = 1, email_sent_at = ? WHERE id = ? AND user_id = ?",
                     (email, int(time.time()), b["id"], uid))
        conn.commit()
    return {"sent": True, "to": email}


def _digits(v):
    return re.sub(r"\D", "", str(v or ""))


def negotiate_discount(ctx, price_crore, payment_mode, customer_phone, requested_percent=None):
    """Fixed rules decide the discount; the LLM only communicates it."""
    price, phone = _num(price_crore), _phone(customer_phone)
    mode = str(payment_mode or "").strip().lower()
    req = _num(requested_percent)
    if price is None or not 0.01 <= price <= 1000:
        return {"error": "price_crore must be between 0.01 and 1000"}
    if mode not in ("cash", "installment"):
        return {"error": "payment_mode must be cash or installment"}
    if not phone:
        return {"error": "ask the customer for a valid phone number first"}
    uid, digits = ctx["user_id"], _digits(phone)
    with closing(_db()) as conn:
        visit = any(_digits(r["phone"]) == digits for r in conn.execute(
            "SELECT phone FROM bookings WHERE user_id = ? AND status = 'confirmed' LIMIT 500", (uid,)))
        hot = any(_digits(r["phone"]) == digits for r in conn.execute(
            "SELECT phone FROM leads WHERE user_id = ? AND label = 'Hot' LIMIT 500", (uid,)))
        pct, why, unlock = 0.0, [], []
        for earned, amount, label in ((mode == "cash", CASH_DISCOUNT, "paying the full price"),
                                      (visit, VISIT_DISCOUNT, "a site visit is booked"),
                                      (hot, HOT_DISCOUNT, "ready to buy within a month")):
            if earned:
                pct += amount
                why.append(f"{label}: {amount:g}%")
            else:
                unlock.append(f"{label}: +{amount:g}%")
        allowed = min(pct, MAX_AUTO_DISCOUNT)
        offered = allowed if req is None else min(req, allowed)
        total = round(price * 10_000_000)
        discount = round(total * offered / 100)
        result = {"offered_percent": offered, "approved": req is None or req <= allowed,
                  "max_automatic_percent": allowed, "because": why, "could_unlock_more_with": unlock,
                  "needs_human": req is not None and req > MAX_AUTO_DISCOUNT,
                  "price": "Rs " + rag.fmt_price(total), "discount": "Rs " + rag.fmt_price(discount),
                  "price_after_discount": "Rs " + rag.fmt_price(total - discount),
                  "note": "conditional offer, subject to the final signed agreement"}
        if offered > 0:
            conn.execute("INSERT INTO offers (user_id, chat_id, phone, price_text, offered_percent, discount_text, "
                         "final_text, conditions, created_at, customer_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (uid, ctx.get("chat_id"), phone, result["price"], offered, result["discount"],
                          result["price_after_discount"], "; ".join(why), int(time.time()), ctx.get("customer_id")))
            conn.commit()
    return result


def dashboard(agency_id):
    """Everything one agency can see: its own leads, visits, offers, hand-overs, customers and conversations."""
    with closing(_db()) as conn:
        def rows(sql):
            return [dict(r) for r in conn.execute(sql, (agency_id,))]
        return {
            "leads": rows("SELECT label, score, name, phone, email, budget_crore, society, bedrooms, timeline_months, notes "
                          "FROM leads WHERE user_id = ? ORDER BY id DESC LIMIT 50"),
            "bookings": rows("SELECT visit_date, slot, name, phone, property_id, "
                             "CASE WHEN email_sent = 1 THEN 'email sent' ELSE '' END AS confirmation FROM bookings "
                             "WHERE user_id = ? ORDER BY visit_date, slot LIMIT 50"),
            "offers": rows("SELECT phone, price_text, offered_percent, discount_text, final_text, conditions "
                           "FROM offers WHERE user_id = ? ORDER BY id DESC LIMIT 50"),
            "escalations": rows("SELECT reason, name, contact FROM escalations WHERE user_id = ? ORDER BY id DESC LIMIT 50"),
            "customers": rows("SELECT u.name, u.email, (SELECT COUNT(*) FROM chats c WHERE c.user_id = u.id) AS chats, "
                              "datetime(u.created_at, 'unixepoch') AS joined_utc FROM users u "
                              "WHERE u.agency_id = ? AND u.role = 'customer' ORDER BY u.id DESC LIMIT 50"),
            "conversations": rows("SELECT c.id AS chat_id, u.name AS customer, "
                                  "(SELECT COUNT(*) FROM messages m WHERE m.chat_id = c.id) AS messages, "
                                  "(SELECT text FROM messages m WHERE m.chat_id = c.id AND m.role = 'user' ORDER BY m.id DESC LIMIT 1) AS last_question, "
                                  "(SELECT datetime(MAX(created_at), 'unixepoch') FROM messages m WHERE m.chat_id = c.id) AS last_active_utc "
                                  "FROM chats c JOIN users u ON u.id = c.user_id WHERE c.agency_id = ? AND u.role = 'customer' "
                                  "AND EXISTS (SELECT 1 FROM messages m WHERE m.chat_id = c.id) ORDER BY last_active_utc DESC LIMIT 50"),
        }


def conversation_thread(agency_id, chat_id):
    """An agency reads one of ITS customers' conversations (never another agency's)."""
    with closing(_db()) as conn:
        chat = conn.execute("SELECT c.id, u.name FROM chats c JOIN users u ON u.id = c.user_id "
                            "WHERE c.id = ? AND c.agency_id = ? AND u.role = 'customer'", (chat_id, agency_id)).fetchone()
        if not chat:
            return None
        msgs = conn.execute("SELECT id, role, text, datetime(created_at, 'unixepoch') AS at FROM messages "
                            "WHERE chat_id = ? ORDER BY id LIMIT 300", (chat_id,)).fetchall()
    return {"customer": chat["name"], "messages": [dict(m) for m in msgs]}


def customer_activity(customer_id, agency_id):
    """A customer sees only their own questions, visits, offers and hand-over requests."""
    with closing(_db()) as conn:
        def rows(sql):
            return [dict(r) for r in conn.execute(sql, (agency_id, customer_id))]
        return {
            "bookings": rows("SELECT visit_date, slot, property_id, CASE WHEN email_sent = 1 THEN 'email sent' ELSE '' END "
                             "AS confirmation FROM bookings WHERE user_id = ? AND customer_id = ? ORDER BY visit_date, slot LIMIT 50"),
            "offers": rows("SELECT price_text, offered_percent, discount_text, final_text, conditions FROM offers "
                           "WHERE user_id = ? AND customer_id = ? ORDER BY id DESC LIMIT 50"),
            "requests": rows("SELECT reason, status FROM escalations WHERE user_id = ? AND customer_id = ? ORDER BY id DESC LIMIT 50"),
            "questions": [dict(r) for r in conn.execute(
                "SELECT m.text AS question, datetime(m.created_at, 'unixepoch') AS asked_utc FROM messages m "
                "JOIN chats c ON c.id = m.chat_id WHERE c.user_id = ? AND m.role = 'user' ORDER BY m.id DESC LIMIT 50",
                (customer_id,))],
        }


# ---------------------------------------------------------------- human hand-over (agent inbox)
def has_open_handoff(user_id, chat_id):
    with closing(_db()) as conn:
        return conn.execute("SELECT 1 FROM escalations WHERE user_id = ? AND chat_id = ? AND status = 'open'",
                            (user_id, chat_id)).fetchone() is not None


def inbox_list(user_id):
    with closing(_db()) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, reason, name, contact, status, created_at FROM escalations "
            "WHERE user_id = ? AND chat_id IS NOT NULL ORDER BY (status = 'open') DESC, id DESC LIMIT 50", (user_id,))]


def _escalation(conn, user_id, esc_id):
    # always filtered by user_id: one agency can never open another agency's request
    return conn.execute("SELECT id, chat_id, reason, name, contact, status FROM escalations "
                        "WHERE id = ? AND user_id = ? AND chat_id IS NOT NULL", (esc_id, user_id)).fetchone()


def inbox_thread(user_id, esc_id):
    with closing(_db()) as conn:
        esc = _escalation(conn, user_id, esc_id)
        if not esc:
            return None
        rows = conn.execute("SELECT m.id, m.role, m.text FROM messages m JOIN chats c ON c.id = m.chat_id "
                            "WHERE m.chat_id = ? AND c.agency_id = ? ORDER BY m.id DESC LIMIT 200",
                            (esc["chat_id"], user_id)).fetchall()
    return {"escalation": {k: esc[k] for k in ("id", "reason", "name", "contact", "status")},
            "messages": [dict(r) for r in reversed(rows)]}


def inbox_reply(user_id, esc_id, text):
    text = _text(text, 1000)
    if not text:
        return {"error": "Please type a reply."}
    with closing(_db()) as conn:
        esc = _escalation(conn, user_id, esc_id)
        if not esc:
            return {"error": "not found"}
        if esc["status"] != "open":
            return {"error": "This request is already resolved."}
        conn.execute("INSERT INTO messages (chat_id, role, text, cards, info, created_at) VALUES (?, 'human', ?, NULL, NULL, ?)",
                     (esc["chat_id"], text, int(time.time())))
        conn.commit()
    return {"ok": True}


def inbox_resolve(user_id, esc_id):
    with closing(_db()) as conn:
        cur = conn.execute("UPDATE escalations SET status = 'resolved' WHERE id = ? AND user_id = ? AND chat_id IS NOT NULL",
                           (esc_id, user_id))
        conn.commit()
        return cur.rowcount > 0


def chat_updates(user_id, agency_id, chat_id, after_human_id):
    """New human replies in the caller's own chat, and whether a human is still handling it."""
    with closing(_db()) as conn:
        rows = conn.execute("SELECT m.id, m.text FROM messages m JOIN chats c ON c.id = m.chat_id "
                            "WHERE m.chat_id = ? AND c.user_id = ? AND m.role = 'human' AND m.id > ? ORDER BY m.id LIMIT 50",
                            (chat_id, user_id, after_human_id)).fetchall()
    return {"messages": [dict(r) for r in rows], "handoff_open": has_open_handoff(agency_id, chat_id)}


# ---------------------------------------------------------------- schemas for function calling
def _fn(name, description, properties, required=()):
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": list(required)}}}


def _s(d):
    return {"type": "string", "description": d}


def _n(d):
    return {"type": "number", "description": d}


TOOL_SCHEMAS = [
    _fn("search_properties", "Search the agency's real property listings. Results are shown to the user as cards.", {
        "society": {"type": "string", "enum": rag.VALID_SOCIETIES}, "type": {"type": "string", "enum": rag.VALID_TYPES},
        "bedrooms": {"type": "integer"}, "max_price_crore": _n("strict upper limit in crore"),
        "min_price_crore": _n("strict lower limit in crore"), "query": _s("optional extra search words in English")}),
    _fn("search_knowledge", "Search the agency's documents: FAQ, policy, payment plans, societies. Query in English.",
        {"question": _s("English search question")}, ["question"]),
    _fn("calculate_installment", "Exact down payment and monthly installment. Never calculate this yourself.", {
        "price_crore": _n("price in crore, 80 lakh = 0.8"), "down_payment_percent": _n("0 to 90"),
        "months": {"type": "integer", "description": "number of monthly installments"}},
        ["price_crore", "down_payment_percent", "months"]),
    _fn("save_lead", "Save an interested customer as a lead (needs name and phone or email). Returns Hot, Warm or Cold.", {
        "name": _s("customer name"), "phone": _s("phone number"), "email": _s("email"),
        "budget_crore": _n("budget in crore"), "society": {"type": "string", "enum": rag.VALID_SOCIETIES},
        "bedrooms": {"type": "integer"}, "timeline_months": {"type": "integer", "description": "months until buying, 0 = immediately"},
        "notes": _s("short note")}, ["name"]),
    _fn("check_available_slots", "List free site visit slots for a date.", {"date": _s("YYYY-MM-DD")}, ["date"]),
    _fn("book_site_visit", "Book a site visit (24 hours notice). Slots: 11:00, 13:00, 15:00, 17:00.", {
        "name": _s("customer name"), "phone": _s("phone number"), "date": _s("YYYY-MM-DD"),
        "slot": _s("11:00, 13:00, 15:00 or 17:00"), "property_id": _s("optional, like P0123")},
        ["name", "phone", "date", "slot"]),
    _fn("calculate_emi", "Monthly EMI for a bank loan / home financing with interest. Never calculate this yourself.", {
        "price_crore": _n("price in crore, 80 lakh = 0.8"), "down_payment_percent": _n("0 to 90"),
        "years": _n("loan period in years"), "annual_rate_percent": _n("yearly interest or mark-up rate in percent")},
        ["price_crore", "down_payment_percent", "years", "annual_rate_percent"]),
    _fn("send_confirmation", "E-mail the customer a visit confirmation (only for an existing booking, once).", {
        "to_email": _s("customer's email"), "customer_phone": _s("the phone number used for the booking"),
        "date": _s("YYYY-MM-DD"), "slot": _s("11:00, 13:00, 15:00 or 17:00")},
        ["to_email", "customer_phone", "date", "slot"]),
    _fn("negotiate_discount", "Discount the agency may give (fixed rules, not your choice). Offer ONLY what this returns.", {
        "price_crore": _n("price in crore"), "payment_mode": {"type": "string", "enum": ["cash", "installment"]},
        "customer_phone": _s("customer's phone number"), "requested_percent": _n("percent the customer asked for, if any")},
        ["price_crore", "payment_mode", "customer_phone"]),
    _fn("escalate_to_agent", "Hand over to a human agent (they reply in this same chat): discounts, negotiation, final price, legal or tax questions.", {
        "reason": _s("why a human is needed"), "name": _s("customer name"), "contact": _s("phone or email")}, ["reason"]),
]

TOOLS = {f.__name__: f for f in (search_properties, search_knowledge, calculate_installment, save_lead,
                                  check_available_slots, book_site_visit, negotiate_discount, escalate_to_agent,
                                  calculate_emi, send_confirmation)}
ALLOWED_ARGS = {s["function"]["name"]: set(s["function"]["parameters"]["properties"]) for s in TOOL_SCHEMAS}


def call_tool(name, arguments, ctx):
    fn = TOOLS.get(name)
    if not fn:
        return {"error": f"unknown tool {name}"}
    try:
        args = json.loads(arguments) if isinstance(arguments, str) and arguments.strip() else (arguments or {})
        if not isinstance(args, dict):
            return {"error": "arguments must be a JSON object"}
        args = {k: v for k, v in args.items() if k in ALLOWED_ARGS[name]}  # ignores anything else, e.g. user_id
        return fn(ctx, **args)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
