"""
DM approvals (Dec 2026) — the rules and the request engine.

Port of Global Holani Tradelink's WhatsApp approvals, decided by the owner on
2026-12-09 (see docs/APPROVALS_API.md):

* Staff (users whose role is not 'admin') may edit and delete a bill / memo /
  dalali entry for 2 days after it was typed in (created_at + 48 h). After that
  an edit needs an approved *unlock* (24 h, one save) and a delete becomes a
  *deletion request* (approved = deleted by the approver, copy kept in Trash).
* Staff entries dated in a closed previous financial year (before 1 April of the
  current FY, IST; the previous FY stays open during the first 30 days of a new
  FY) are stored as an *entry request* and saved only when approved.
* Only the approvers (env APPROVERS, default DALALI_APPROVERS, default
  dhruv,rajesh,priyanka) approve or reject. Admins act directly.
* Every new request -> WhatsApp to the approval group (notification_outbox).
  Every decision -> in-app notification + private WhatsApp to the requester.

The request tables are written with plain psycopg2 on their own connection.
Approving a delete / entry runs DM's own delete / create code (which commits on
its own connections), while the request row stays locked FOR UPDATE on ours, so
two approvers can never run the same request twice.
"""
from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

import psycopg2
import pytz
from psycopg2.extras import Json, RealDictCursor

IST = pytz.timezone("Asia/Kolkata")
WINDOW = timedelta(hours=48)
UNLOCK_FOR = timedelta(hours=24)
PREVIOUS_FY_GRACE_DAYS = 30

RECORD_TYPES = ("register_entry", "memo_entry", "dalali_entry")
REASONS = {
    "double_entry": "Double entry",
    "incorrect_entry": "Incorrect entry",
    "mistake": "Entered by mistake",
    "bill_not_found": "Original bill not found",
    "other": "Other",
}
KIND_LABELS = {"unlock": "Unlock to edit", "delete": "Delete", "entry": "Previous-year entry"}
TYPE_WORDS = {"register_entry": "Bill", "memo_entry": "Memo", "dalali_entry": "Dalali bill"}
DATE_FIELDS = {"register_entry": "register_date", "memo_entry": "register_date", "dalali_entry": "register_date"}


class ApprovalError(Exception):
    """A refusal with an HTTP status, a machine code and a sentence for the user."""

    def __init__(self, status: int, code: str, message: str, **extra):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra

    def body(self) -> Dict[str, Any]:
        return {"status": "error", "code": self.code, "message": self.message, **self.extra}


# ---------------------------------------------------------------------------
# connections
# ---------------------------------------------------------------------------

def _connect():
    return psycopg2.connect(
        dbname=os.getenv("DB_NAME"), user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD"),
        host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"),
    )


@contextmanager
def tx():
    """One transaction on a private connection; yields a dict cursor."""
    conn = _connect()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SET TIME ZONE 'Asia/Kolkata'")
            yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# people
# ---------------------------------------------------------------------------

def approver_usernames() -> set:
    raw = os.getenv("APPROVERS") or os.getenv("DALALI_APPROVERS") or "dhruv,rajesh,priyanka"
    return {u.strip().lower() for u in raw.split(",") if u.strip()}


class Person:
    def __init__(self, row: Dict[str, Any]):
        self.id = int(row["id"])
        self.username = row["username"]
        self.full_name = row.get("full_name") or ""
        self.role = row.get("role") or "user"
        self.is_active = row.get("is_active", True)

    @property
    def name(self) -> str:
        return display_name(self.full_name, self.username)

    @property
    def is_staff(self) -> bool:
        return self.role != "admin"

    @property
    def can_approve(self) -> bool:
        return bool(self.is_active) and self.username.lower() in approver_usernames()

    @property
    def sees_all(self) -> bool:
        return self.role == "admin" or self.can_approve


def display_name(full_name: Optional[str], username: Optional[str]) -> str:
    if full_name and full_name.strip():
        return full_name.strip()
    if not username:
        return "Someone"
    return username[:1].upper() + username[1:]


def current_person() -> Optional[Person]:
    """The signed-in user (JWT identity = username)."""
    from flask_jwt_extended import get_jwt_identity, verify_jwt_in_request
    try:
        verify_jwt_in_request()
        username = get_jwt_identity()
    except Exception:
        return None
    if not username:
        return None
    with tx() as cur:
        cur.execute("SELECT id, username, full_name, role, is_active FROM users WHERE username = %s", (username,))
        row = cur.fetchone()
    return Person(row) if row and row.get("is_active", True) else None


def person_by_id(cur, user_id) -> Optional[Person]:
    if user_id is None:
        return None
    cur.execute("SELECT id, username, full_name, role, is_active FROM users WHERE id = %s", (user_id,))
    row = cur.fetchone()
    return Person(row) if row else None


# ---------------------------------------------------------------------------
# dates and the financial year
# ---------------------------------------------------------------------------

def now_ist() -> datetime:
    return datetime.now(IST)


def fy_start(day: date) -> date:
    return date(day.year if day.month >= 4 else day.year - 1, 4, 1)


def closed_before(today: Optional[date] = None) -> date:
    """Entry dates before this day need approval for staff."""
    today = today or now_ist().date()
    start = fy_start(today)
    if today < start + timedelta(days=PREVIOUS_FY_GRACE_DAYS):
        return date(start.year - 1, 4, 1)
    return start


def parse_day(value) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.match(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})$", text)
    if m:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    try:
        from dateutil import parser as dparser
        return dparser.parse(text).date()
    except Exception:
        return None


def rules_for(person: Person) -> Dict[str, Any]:
    today = now_ist().date()
    start = fy_start(today)
    grace_end = start + timedelta(days=PREVIOUS_FY_GRACE_DAYS - 1)
    return {
        "is_staff": person.is_staff,
        "can_approve": person.can_approve,
        "window_hours": int(WINDOW.total_seconds() // 3600),
        "unlock_hours": int(UNLOCK_FOR.total_seconds() // 3600),
        "fy_start": start.isoformat(),
        "previous_fy_open_until": grace_end.isoformat() if today <= grace_end else None,
        "closed_before": closed_before(today).isoformat(),
    }


def fmt_day(d) -> str:
    d = parse_day(d)
    return d.strftime("%-d %b %Y") if d else ""


def fmt_when(ts) -> str:
    if ts is None:
        return ""
    if ts.tzinfo is None:
        ts = IST.localize(ts)
    ts = ts.astimezone(IST)
    return ts.strftime("%-d %b, %-I:%M %p").replace("AM", "am").replace("PM", "pm")


def fmt_rs(amount) -> str:
    try:
        value = float(amount or 0)
    except (TypeError, ValueError):
        return str(amount)
    whole = int(round(value))
    s = str(abs(whole))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        head = re.sub(r"(\d)(?=(\d{2})+$)", r"\1,", head)
        s = head + "," + tail
    return ("-" if whole < 0 else "") + "Rs. " + s


def iso(ts) -> Optional[str]:
    if ts is None:
        return None
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            ts = IST.localize(ts)
        return ts.astimezone(IST).isoformat()
    return ts.isoformat() if hasattr(ts, "isoformat") else str(ts)


# ---------------------------------------------------------------------------
# records: summaries, labels, links, lateness, blockers
# ---------------------------------------------------------------------------

_SUMMARY_SQL = {
    "register_entry": """
        SELECT r.id, r.bill_number::text AS number, r.register_date AS date, r.amount, r.status,
               s.name AS supplier, p.name AS party, r.supplier_id, r.party_id,
               r.created_at, r.created_by, u.full_name AS creator_full, u.username AS creator_user,
               false AS is_out_station
          FROM register_entry r
          LEFT JOIN supplier s ON s.id = r.supplier_id
          LEFT JOIN party p ON p.id = r.party_id
          LEFT JOIN users u ON u.id = r.created_by
         WHERE r.id = %s""",
    "memo_entry": """
        SELECT m.id, m.memo_number::text AS number, m.register_date AS date, m.amount, NULL::text AS status,
               s.name AS supplier, p.name AS party, m.supplier_id, m.party_id,
               m.created_at, m.created_by, u.full_name AS creator_full, u.username AS creator_user,
               coalesce(m.is_out_station, false) AS is_out_station
          FROM memo_entry m
          LEFT JOIN supplier s ON s.id = m.supplier_id
          LEFT JOIN party p ON p.id = m.party_id
          LEFT JOIN users u ON u.id = m.created_by
         WHERE m.id = %s""",
    "dalali_entry": """
        SELECT d.id, d.dalali_number::text AS number, d.register_date AS date, d.amount, d.status,
               s.name AS supplier, NULL::text AS party, d.supplier_id, NULL::int AS party_id,
               d.created_at, d.created_by, u.full_name AS creator_full, u.username AS creator_user,
               false AS is_out_station, d.invoice_number
          FROM dalali_entry d
          LEFT JOIN supplier s ON s.id = d.supplier_id
          LEFT JOIN users u ON u.id = d.created_by
         WHERE d.id = %s""",
}


def _summary_from_row(row: Dict[str, Any]) -> Dict[str, Any]:
    number = row.get("number") or ""
    if row.get("is_out_station"):
        number = f"OS-{number}"
    out = {
        "number": number,
        "date": parse_day(row.get("date")).isoformat() if parse_day(row.get("date")) else None,
        "amount": float(row["amount"]) if row.get("amount") is not None else None,
        "supplier": row.get("supplier"),
        "party": row.get("party"),
        "supplier_id": row.get("supplier_id"),
        "party_id": row.get("party_id"),
        "status": row.get("status"),
        "created_by": display_name(row.get("creator_full"), row.get("creator_user")) if row.get("creator_user") else None,
        "created_by_id": row.get("created_by"),
        "created_at": iso(row.get("created_at")),
    }
    if row.get("invoice_number"):
        out["invoice_number"] = row["invoice_number"]
    return out


def record_summary(cur, record_type: str, record_id: int) -> Optional[Dict[str, Any]]:
    if record_type not in RECORD_TYPES or record_id is None:
        return None
    cur.execute(_SUMMARY_SQL[record_type], (record_id,))
    row = cur.fetchone()
    return _summary_from_row(row) if row else None


def label_for(record_type: str, summary: Optional[Dict[str, Any]]) -> str:
    word = TYPE_WORDS.get(record_type, "Entry")
    number = (summary or {}).get("number")
    return f"{word} No. {number}" if number else f"New {word.lower()}"


def record_link(record_type: str, record_id) -> Optional[str]:
    if record_id is None:
        return None
    return {
        "register_entry": f"/register-entry/{record_id}",
        "memo_entry": f"/memo-entry/{record_id}",
        "dalali_entry": f"/dalali-entry/{record_id}",
    }[record_type]


def edit_link(record_type: str, record_id) -> Optional[str]:
    if record_type == "memo_entry":
        return f"/memo-entry/{record_id}/edit"
    return record_link(record_type, record_id)


def _created_at(summary: Dict[str, Any]) -> Optional[datetime]:
    raw = summary.get("created_at")
    if not raw:
        return None
    return datetime.fromisoformat(raw)


def late_at(summary: Dict[str, Any]) -> Optional[datetime]:
    created = _created_at(summary)
    return created + WINDOW if created else None


def is_late(summary: Dict[str, Any]) -> bool:
    end = late_at(summary)
    return True if end is None else now_ist() >= end


def delete_blocker(cur, record_type: str, record_id: int, summary: Dict[str, Any]) -> Optional[str]:
    """Why DM's own rules would refuse this delete for anyone (None = deletable)."""
    label = label_for(record_type, summary)
    if record_type == "register_entry":
        if (summary.get("status") or "N") != "N":
            return f"{label} has been paid (fully or in part) by a memo. Delete that memo first."
        cur.execute("""SELECT DISTINCT m.memo_number, coalesce(m.is_out_station,false) AS os
                         FROM memo_bills mb JOIN memo_entry m ON m.id = mb.memo_id
                        WHERE mb.bill_id = %s ORDER BY 1""", (record_id,))
        memos = cur.fetchall()
        if memos:
            nums = ", ".join(("OS-" if r["os"] else "") + str(r["memo_number"]) for r in memos)
            return f"{label} is in Memo No. {nums}. Delete that memo first."
        return None
    if record_type == "memo_entry":
        cur.execute("""SELECT DISTINCT d.dalali_number FROM dalali_bills b JOIN dalali_entry d ON d.id = b.dalali_id
                        WHERE b.memo_id = %s ORDER BY 1""", (record_id,))
        rows = cur.fetchall()
        if rows:
            return f"{label} is in Dalali bill No. {', '.join(str(r['dalali_number']) for r in rows)}. Remove it from the dalali bill first."
        cur.execute("""SELECT memo_number, coalesce(is_out_station,false) AS os FROM memo_entry
                        WHERE parent_memo_id = %s ORDER BY 1""", (record_id,))
        rows = cur.fetchall()
        if rows:
            nums = ", ".join(("OS-" if r["os"] else "") + str(r["memo_number"]) for r in rows)
            return f"Payment Settlement Memo No. {nums} was made against {label}. Delete that settlement first."
        cur.execute("""SELECT u.memo_number, coalesce(u.is_out_station,false) AS os FROM part_payments pp
                         JOIN memo_entry u ON u.id = pp.use_memo_id
                        WHERE pp.memo_id = %s AND pp.use_memo_id IS NOT NULL""", (record_id,))
        rows = cur.fetchall()
        if rows:
            nums = ", ".join(("OS-" if r["os"] else "") + str(r["memo_number"]) for r in rows)
            return f"The part payment of {label} was used in Memo No. {nums}. Delete that memo first."
        return None
    if record_type == "dalali_entry":
        if summary.get("status") == "Approved":
            return f"{label} is Approved. Move it back to Pending first."
        return None
    return None


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------

SETTING_KEYS = ("notify_group", "notify_enabled", "requester_whatsapp", "decision_whatsapp", "summary_pdf", "frontend_base_url")
_BOOL_KEYS = {"notify_enabled", "requester_whatsapp", "summary_pdf"}
JID_RE = re.compile(r"[0-9]{5,24}(-[0-9]{5,24})?@g\.us")
NUMBER_RE = re.compile(r"[0-9]{8,15}")


def settings(cur) -> Dict[str, Any]:
    cur.execute("SELECT key, value FROM app_settings WHERE key = ANY(%s)", (list(SETTING_KEYS),))
    raw = {r["key"]: r["value"] for r in cur.fetchall()}
    out: Dict[str, Any] = {}
    for key in SETTING_KEYS:
        value = raw.get(key)
        if key in _BOOL_KEYS:
            out[key] = str(value).lower() == "true"
        else:
            out[key] = value or ""
    if not out["frontend_base_url"]:
        out["frontend_base_url"] = os.getenv("FRONTEND_BASE_URL", "")
    return out


def save_settings(person: Person, changes: Dict[str, Any]) -> Dict[str, Any]:
    if not (person.can_approve or person.role == "admin"):
        raise ApprovalError(403, "FORBIDDEN", "Only Rajesh, Dhruv, Priyanka or an admin can change these settings.")
    clean: Dict[str, str] = {}
    for key, value in (changes or {}).items():
        if key not in SETTING_KEYS:
            continue
        if key in _BOOL_KEYS:
            clean[key] = "true" if value in (True, "true", "1", 1) else "false"
        elif key == "decision_whatsapp":
            clean[key] = normalise_whatsapp(value) or ""
        elif key == "notify_group":
            value = (value or "").strip()
            if value and not JID_RE.fullmatch(value):
                raise ApprovalError(400, "BAD_GROUP", "That is not a WhatsApp group id (it ends with @g.us).")
            clean[key] = value
        elif key == "frontend_base_url":
            value = (value or "").strip().rstrip("/")
            if value and not re.fullmatch(r"https?://[A-Za-z0-9.:\-]+", value):
                raise ApprovalError(400, "BAD_URL", "The app address must look like https://example.com")
            clean[key] = value
    with tx() as cur:
        for key, value in clean.items():
            cur.execute("""INSERT INTO app_settings (key, value, updated_at, updated_by) VALUES (%s, %s, now(), %s)
                           ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now(),
                                                           updated_by = EXCLUDED.updated_by""",
                        (key, value, person.id))
        return settings(cur)


def normalise_whatsapp(raw) -> Optional[str]:
    """'' / None -> None (clear); 10 digits -> 91 + digits; else digits only (8-15)."""
    if raw is None:
        return None
    digits = re.sub(r"\D", "", str(raw))
    if not digits:
        return None
    if len(digits) == 10:
        digits = "91" + digits
    if not NUMBER_RE.fullmatch(digits):
        raise ApprovalError(400, "BAD_WHATSAPP", "A WhatsApp number needs 10 digits (or a country code and number).")
    return digits


def set_user_whatsapp(user_id: int, raw) -> Optional[str]:
    value = normalise_whatsapp(raw)
    with tx() as cur:
        cur.execute("UPDATE users SET whatsapp = %s WHERE id = %s", (value, user_id))
    return value


def whatsapp_by_user() -> Dict[int, Optional[str]]:
    with tx() as cur:
        cur.execute("SELECT id, whatsapp FROM users")
        return {int(r["id"]): r["whatsapp"] for r in cur.fetchall()}


# ---------------------------------------------------------------------------
# outbox + in-app notifications
# ---------------------------------------------------------------------------

def _base_url(cfg) -> str:
    return (cfg.get("frontend_base_url") or "").rstrip("/")


def enqueue(cur, kind: str, recipient: str, body: str, request_id: Optional[int] = None,
            dedupe_key: Optional[str] = None, media_name: Optional[str] = None, media: Optional[bytes] = None) -> bool:
    """Queue one WhatsApp message in the caller's transaction (fail-soft via a savepoint)."""
    if not recipient or not (JID_RE.fullmatch(recipient) or NUMBER_RE.fullmatch(recipient)):
        return False
    cur.execute("SAVEPOINT outbox")
    try:
        cur.execute("""INSERT INTO notification_outbox (kind, recipient, body, request_id, dedupe_key, media_name, media)
                       VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (dedupe_key) DO NOTHING""",
                    (kind, recipient, body, request_id, dedupe_key, media_name,
                     psycopg2.Binary(media) if media is not None else None))
        cur.execute("RELEASE SAVEPOINT outbox")
        return True
    except Exception:
        cur.execute("ROLLBACK TO SAVEPOINT outbox")
        return False


def _alert_group(cur, req: Dict[str, Any], requester: Person) -> None:
    cfg = settings(cur)
    group = cfg.get("notify_group")
    if not cfg.get("notify_enabled") or not group:
        return
    s = req.get("summary") or {}
    label = label_for(req["record_type"], s) if req["kind"] != "entry" else f"New {TYPE_WORDS[req['record_type']].lower()}"
    lines = [f"*Approval needed: {KIND_LABELS[req['kind']]}*"]
    head = label
    if req["kind"] == "entry" and s.get("number"):
        head = f"{TYPE_WORDS[req['record_type']]} No. {s['number']}"
    bits = [head]
    if s.get("date"):
        bits.append(fmt_day(s["date"]))
    if s.get("amount") is not None:
        bits.append(fmt_rs(s["amount"]))
    lines.append(" · ".join(bits))
    names = " -> ".join(x for x in (s.get("supplier"), s.get("party")) if x)
    if names:
        lines.append(names)
    reason = REASONS.get(req.get("reason_code") or "", "")
    if req.get("reason"):
        reason = f"{reason}: {req['reason']}" if reason else req["reason"]
    if req["kind"] == "delete" and req.get("original_label"):
        reason = f"{reason} (original: {req['original_label']})"
    lines.append(f"Asked by {requester.name}" + (f" — {reason}" if reason else ""))
    base = _base_url(cfg)
    if base:
        lines.append(f"Open: {base}/approvals/{req['id']}")
    enqueue(cur, "new_request", group, "\n".join(lines), request_id=req["id"], dedupe_key=f"new:{req['id']}:{group}")


def _tell_requester(cur, req: Dict[str, Any], decider: Optional[Person]) -> None:
    """In-app notification + private WhatsApp (if the person has a number) for a decision."""
    requester = person_by_id(cur, req["requester_id"])
    if requester is None:
        return
    s = req.get("summary") or {}
    label = label_for(req["record_type"], s)
    who = decider.name if decider else "An approver"
    status = req["status"]
    link = None
    if req["kind"] == "unlock":
        if status == "approved":
            title = f"{label}: unlock approved"
            body = f"{who} approved. You can edit it until {fmt_when(req['expires_at'])} — one save."
            link = edit_link(req["record_type"], req["record_id"])
        else:
            title = f"{label}: unlock rejected"
            body = f"{who} rejected it."
    elif req["kind"] == "delete":
        if status == "approved":
            title = f"{label}: deleted"
            body = f"{who} approved your deletion request. A copy is in Trash."
        elif status == "failed":
            title = f"{label}: could not be deleted"
            body = f"{who} approved, but it could not be deleted: {req.get('failure') or 'unknown problem'}"
        else:
            title = f"{label}: deletion rejected"
            body = f"{who} rejected it."
    else:
        word = TYPE_WORDS[req["record_type"]]
        if status == "approved":
            title = f"{word} No. {s.get('number') or ''} saved".replace("No.  ", "")
            body = f"{who} approved your previous-year {word.lower()}. It is now in the books."
            link = record_link(req["record_type"], req.get("result_id"))
        elif status == "failed":
            title = f"Previous-year {word.lower()} could not be saved"
            body = f"{who} approved, but it could not be saved: {req.get('failure') or 'unknown problem'}"
        else:
            title = f"Previous-year {word.lower()} rejected"
            body = f"{who} rejected it."
    if req.get("decision_note"):
        body += f" Note: {req['decision_note']}"
    link = link or f"/approvals/{req['id']}"
    cur.execute("""INSERT INTO user_notifications (user_id, request_id, kind, title, body, link)
                   VALUES (%s, %s, 'decision', %s, %s, %s)
                   ON CONFLICT (request_id, kind, user_id) DO UPDATE
                     SET title = EXCLUDED.title, body = EXCLUDED.body, link = EXCLUDED.link,
                         read_at = NULL, created_at = now()""",
                (requester.id, req["id"], title, body, link))
    cfg = settings(cur)
    if not (cfg.get("notify_enabled") and cfg.get("requester_whatsapp")):
        return
    # Owner 2026-12-12: every staff decision goes to ONE office WhatsApp (decision_whatsapp),
    # whoever asked; the message names the person. Without it, the requester's own number.
    office = cfg.get("decision_whatsapp")
    if office:
        number = office
        text = f"*{requester.name} — {title}*\n{body}"
    else:
        cur.execute("SELECT whatsapp FROM users WHERE id = %s", (requester.id,))
        number = (cur.fetchone() or {}).get("whatsapp")
        text = f"*{title}*\n{body}"
    if not number:
        return
    base = _base_url(cfg)
    if base:
        text += f"\nOpen: {base}{link}"
    enqueue(cur, "decision", number, text, request_id=req["id"], dedupe_key=f"decision:{req['id']}:{status}")


def _cancel_alerts(cur, request_id: int) -> None:
    cur.execute("""UPDATE notification_outbox SET status = 'cancelled', last_error = 'decided before it was sent'
                    WHERE request_id = %s AND kind = 'new_request' AND status = 'pending'""", (request_id,))


# ---------------------------------------------------------------------------
# request rows
# ---------------------------------------------------------------------------

def expire_unlocks(cur) -> None:
    cur.execute("""UPDATE approval_requests SET status = 'expired'
                    WHERE kind = 'unlock' AND status = 'approved' AND expires_at <= now()""")


def open_unlock(cur, user_id: int, record_type: str, record_id: int) -> Optional[Dict[str, Any]]:
    cur.execute("""SELECT id, expires_at FROM approval_requests
                    WHERE kind = 'unlock' AND status = 'approved' AND requester_id = %s
                      AND record_type = %s AND record_id = %s AND expires_at > now() AND used_at IS NULL
                    ORDER BY expires_at DESC LIMIT 1""", (user_id, record_type, record_id))
    return cur.fetchone()


def pending_for(cur, record_type: str, record_id: int, kind: Optional[str] = None) -> Optional[Dict[str, Any]]:
    sql = """SELECT r.id, r.kind, r.created_at, r.requester_id, u.full_name, u.username
               FROM approval_requests r JOIN users u ON u.id = r.requester_id
              WHERE r.status = 'pending' AND r.record_type = %s AND r.record_id = %s"""
    args: List[Any] = [record_type, record_id]
    if kind:
        sql += " AND r.kind = %s"
        args.append(kind)
    cur.execute(sql + " ORDER BY r.created_at LIMIT 1", args)
    return cur.fetchone()


def _insert_request(cur, **fields) -> Dict[str, Any]:
    cols = list(fields.keys())
    vals = [Json(v) if k in ("payload", "summary") and v is not None else v for k, v in fields.items()]
    cur.execute(f"INSERT INTO approval_requests ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING *",
                vals)
    return cur.fetchone()


def access(person: Person, record_type: str, record_id: int) -> Dict[str, Any]:
    if record_type not in RECORD_TYPES:
        raise ApprovalError(400, "BAD_TYPE", "Unknown entry type.")
    with tx() as cur:
        expire_unlocks(cur)
        summary = record_summary(cur, record_type, record_id)
        if summary is None:
            raise ApprovalError(404, "NOT_FOUND", "This entry no longer exists.")
        blocker = delete_blocker(cur, record_type, record_id, summary)
        late = is_late(summary)
        unlock = open_unlock(cur, person.id, record_type, record_id)
        pending = pending_for(cur, record_type, record_id)
    end = late_at(summary)
    if not person.is_staff:
        edit, delete = "direct", ("blocked" if blocker else "direct")
    else:
        edit = "direct" if not late else ("unlocked" if unlock else "locked")
        delete = "blocked" if blocker else ("direct" if not late else "request")
    return {
        "edit": edit,
        "delete": delete,
        "blocked_reason": blocker,
        "late_at": iso(end),
        "unlock": {"request_id": unlock["id"], "expires_at": iso(unlock["expires_at"])} if unlock else None,
        "pending": {"id": pending["id"], "kind": pending["kind"], "created_at": iso(pending["created_at"]),
                    "requester": display_name(pending["full_name"], pending["username"]),
                    "mine": int(pending["requester_id"]) == person.id} if pending else None,
        "label": label_for(record_type, summary),
    }


def create_unlock(person: Person, record_type: str, record_id: int, reason: str) -> Dict[str, Any]:
    reason = (reason or "").strip()
    if not reason:
        raise ApprovalError(400, "REASON_REQUIRED", "Please say why you need to edit it.")
    if len(reason) > 500:
        raise ApprovalError(400, "REASON_TOO_LONG", "Please keep the reason under 500 characters.")
    if record_type not in RECORD_TYPES:
        raise ApprovalError(400, "BAD_TYPE", "Unknown entry type.")
    with tx() as cur:
        expire_unlocks(cur)
        summary = record_summary(cur, record_type, record_id)
        if summary is None:
            raise ApprovalError(404, "NOT_FOUND", "This entry no longer exists.")
        label = label_for(record_type, summary)
        if not person.is_staff or not is_late(summary):
            raise ApprovalError(409, "NOT_LOCKED", f"{label} is not locked — you can edit it now.")
        if open_unlock(cur, person.id, record_type, record_id):
            raise ApprovalError(409, "ALREADY_UNLOCKED", f"{label} is already unlocked for you.")
        pending = pending_for(cur, record_type, record_id, "unlock")
        if pending:
            raise ApprovalError(409, "ALREADY_PENDING",
                                f"An unlock for {label} is already waiting (asked by "
                                f"{display_name(pending['full_name'], pending['username'])}).",
                                pending_request_id=pending["id"])
        row = _insert_request(cur, kind="unlock", record_type=record_type, record_id=record_id,
                              requester_id=person.id, reason=reason, summary=summary)
        _alert_group(cur, row, person)
        return serialize(cur, row, person)


def create_delete(person: Person, record_type: str, record_id: int, reason_code: str, reason: Optional[str],
                  original_type: Optional[str] = None, original_id: Optional[int] = None) -> Dict[str, Any]:
    if record_type not in RECORD_TYPES:
        raise ApprovalError(400, "BAD_TYPE", "Unknown entry type.")
    if reason_code not in REASONS:
        raise ApprovalError(400, "BAD_REASON", "Please pick a reason.")
    if reason_code == "bill_not_found" and record_type != "register_entry":
        raise ApprovalError(400, "BAD_REASON", "'Original bill not found' is only for bills.")
    reason = (reason or "").strip() or None
    if reason_code == "other" and not reason:
        raise ApprovalError(400, "REASON_REQUIRED", "Please write the reason.")
    if reason and len(reason) > 500:
        raise ApprovalError(400, "REASON_TOO_LONG", "Please keep the reason under 500 characters.")
    with tx() as cur:
        summary = record_summary(cur, record_type, record_id)
        if summary is None:
            raise ApprovalError(404, "NOT_FOUND", "This entry no longer exists.")
        label = label_for(record_type, summary)
        blocker = delete_blocker(cur, record_type, record_id, summary)
        if blocker:
            raise ApprovalError(409, "BLOCKED", blocker)
        if not person.is_staff or not is_late(summary):
            raise ApprovalError(409, "CAN_DELETE_DIRECTLY", f"You can delete {label} yourself — no request needed.")
        pending = pending_for(cur, record_type, record_id, "delete")
        if pending:
            raise ApprovalError(409, "ALREADY_PENDING", f"A deletion request for {label} is already waiting.",
                                pending_request_id=pending["id"])
        original_summary = None
        if reason_code == "double_entry":
            original_type = original_type or record_type
            if original_type != record_type or not original_id:
                raise ApprovalError(400, "ORIGINAL_REQUIRED", "Please pick the original entry this one duplicates.")
            original_id = int(original_id)
            if original_id == int(record_id):
                raise ApprovalError(400, "ORIGINAL_SAME", "The original must be a different entry.")
            original_summary = record_summary(cur, original_type, original_id)
            if original_summary is None:
                raise ApprovalError(404, "ORIGINAL_NOT_FOUND", "The original entry no longer exists.")
            if pending_for(cur, original_type, original_id, "delete"):
                raise ApprovalError(409, "ORIGINAL_BEING_DELETED",
                                    f"{label_for(original_type, original_summary)} is itself waiting to be deleted — "
                                    f"it can't be the copy that stays.")
            summary = dict(summary, original_at_request=original_summary)
        else:
            original_type, original_id = None, None
        row = _insert_request(cur, kind="delete", record_type=record_type, record_id=record_id,
                              requester_id=person.id, reason_code=reason_code, reason=reason,
                              original_type=original_type, original_id=original_id, summary=summary)
        alert = dict(row)
        if original_summary:
            alert["original_label"] = label_for(original_type, original_summary)
        _alert_group(cur, alert, person)
        return serialize(cur, row, person)


def entry_date(record_type: str, payload: Dict[str, Any]) -> Optional[date]:
    return parse_day((payload or {}).get(DATE_FIELDS[record_type]))


def needs_entry_approval(person: Optional[Person], record_type: str, payload: Dict[str, Any]) -> Optional[date]:
    """The closed-FY entry date if this staff save must go to approval, else None."""
    if person is None or not person.is_staff or record_type not in RECORD_TYPES:
        return None
    day = entry_date(record_type, payload)
    if day is None:
        return None
    return day if day < closed_before() else None


def _payload_summary(cur, record_type: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    def _int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None
    supplier_id, party_id = _int(payload.get("supplier_id")), _int(payload.get("party_id"))
    names = {}
    if supplier_id:
        cur.execute("SELECT name FROM supplier WHERE id = %s", (supplier_id,))
        names["supplier"] = (cur.fetchone() or {}).get("name")
    if party_id:
        cur.execute("SELECT name FROM party WHERE id = %s", (party_id,))
        names["party"] = (cur.fetchone() or {}).get("name")
    number_field = {"register_entry": "bill_number", "memo_entry": "memo_number", "dalali_entry": "dalali_number"}[record_type]
    number = payload.get(number_field)
    if record_type == "memo_entry" and payload.get("is_out_station") and number not in (None, ""):
        number = f"OS-{number}"
    amount = payload.get("amount")
    if record_type == "memo_entry" and amount in (None, "", 0):
        try:
            amount = sum(float(p.get("amount") or 0) for p in payload.get("payment") or payload.get("payments") or [])
        except Exception:
            amount = None
    day = entry_date(record_type, payload)
    try:
        amount = float(amount) if amount not in (None, "") else None
    except (TypeError, ValueError):
        amount = None
    return {"number": str(number) if number not in (None, "") else None, "date": day.isoformat() if day else None,
            "amount": amount, "supplier_id": supplier_id, "party_id": party_id, **names}


def create_entry(person: Person, record_type: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    if record_type not in RECORD_TYPES:
        raise ApprovalError(400, "BAD_TYPE", "Unknown entry type.")
    if not isinstance(payload, dict) or not payload:
        raise ApprovalError(400, "PAYLOAD_REQUIRED", "The entry is empty.")
    if not needs_entry_approval(person, record_type, payload):
        raise ApprovalError(409, "NOT_PREVIOUS_FY", "This entry doesn't need approval — save it normally.")
    payload = {k: v for k, v in payload.items() if k not in ("created_by", "last_updated_by", "status")} \
        if record_type == "dalali_entry" else {k: v for k, v in payload.items() if k not in ("created_by", "last_updated_by")}
    raw = json.dumps(payload, default=str)
    if len(raw) > 500_000:
        raise ApprovalError(400, "PAYLOAD_TOO_BIG", "This entry is too big to send for approval.")
    with tx() as cur:
        summary = _payload_summary(cur, record_type, payload)
        summary.update({"created_by": person.name, "created_by_id": person.id})
        row = _insert_request(cur, kind="entry", record_type=record_type, record_id=None, requester_id=person.id,
                              payload=json.loads(raw), summary=summary)
        _alert_group(cur, row, person)
        return serialize(cur, row, person)


def _lock_request(cur, request_id: int) -> Dict[str, Any]:
    cur.execute("SELECT * FROM approval_requests WHERE id = %s FOR UPDATE", (request_id,))
    row = cur.fetchone()
    if row is None:
        raise ApprovalError(404, "NOT_FOUND", "This request doesn't exist.")
    return row


def _already_decided(cur, row) -> ApprovalError:
    decider = person_by_id(cur, row.get("decided_by"))
    who = decider.name if decider else "someone"
    when = fmt_when(row.get("decided_at")) if row.get("decided_at") else ""
    words = {"approved": "approved", "rejected": "rejected", "failed": "approved (it failed)",
             "used": "approved", "expired": "approved", "withdrawn": "withdrawn"}
    return ApprovalError(409, "ALREADY_DECIDED",
                         f"Already {words.get(row['status'], row['status'])} by {who}" + (f" on {when}." if when else "."),
                         request_status=row["status"])


def _kept_original_for(cur, record_type: str, record_id: int) -> Optional[Dict[str, Any]]:
    """An approved double-entry deletion that kept this record as its original."""
    cur.execute("""SELECT id, record_type, summary FROM approval_requests
                    WHERE kind = 'delete' AND status = 'approved' AND reason_code = 'double_entry'
                      AND original_type = %s AND original_id = %s LIMIT 1""", (record_type, record_id))
    return cur.fetchone()


def delete_risks(cur, row: Dict[str, Any]) -> List[Tuple[str, str]]:
    risks: List[Tuple[str, str]] = []
    if row["kind"] != "delete":
        return risks
    if row.get("reason_code") == "double_entry" and row.get("original_id"):
        if record_summary(cur, row["original_type"], row["original_id"]) is None:
            risks.append(("ORIGINAL_GONE", "The original this entry duplicates has been deleted since — deleting this "
                                           "one too would remove both copies."))
    kept = _kept_original_for(cur, row["record_type"], row["record_id"])
    if kept:
        risks.append(("IS_KEPT_ORIGINAL", f"This entry was kept as the original when its duplicate "
                                          f"({label_for(kept['record_type'], kept['summary'])}) was deleted."))
    return risks


@contextmanager
def _acting_as(user_id: int):
    """Run DM's own v1 code with this user stamped as the actor (created_by / audit)."""
    from flask import g, has_request_context
    if not has_request_context():
        yield
        return
    before = getattr(g, "current_user_id", None)
    g.current_user_id = user_id
    try:
        yield
    finally:
        g.current_user_id = before


SNAPSHOT_CHILDREN = {
    "register_entry": [("item_entry", "register_entry_id"), ("memo_bills", "bill_id")],
    "memo_entry": [("memo_bills", "memo_id"), ("memo_payments", "memo_id"), ("part_payments", "memo_id"),
                   ("memo_dalali_payments", "memo_id")],
    "dalali_entry": [("dalali_bills", "dalali_id"), ("dalali_sender_payments", "dalali_id"),
                     ("dalali_receiver_payments", "dalali_id"), ("part_dalali", "dalali_id"), ("tds_details", "dalali_id")],
}


def snapshot(cur, record_type: str, record_id: int) -> Dict[str, Any]:
    """Everything needed to read (or rebuild by hand) the deleted entry: entry_json + raw child rows."""
    flat = entry_json(cur, record_type, record_id) or {}
    flat["_raw"] = _raw_snapshot(cur, record_type, record_id)
    return flat


def _raw_snapshot(cur, record_type: str, record_id: int) -> Dict[str, Any]:
    cur.execute(f"SELECT row_to_json(t) AS j FROM {record_type} t WHERE id = %s", (record_id,))
    main = (cur.fetchone() or {}).get("j")
    out: Dict[str, Any] = {"record": main, "children": {}}
    for table, column in SNAPSHOT_CHILDREN[record_type]:
        cur.execute(f"SELECT coalesce(json_agg(row_to_json(t) ORDER BY t.id), '[]'::json) AS j FROM {table} t WHERE {column} = %s",
                    (record_id,))
        out["children"][table] = (cur.fetchone() or {}).get("j") or []
    if record_type == "memo_entry":
        cur.execute("""SELECT coalesce(json_agg(json_build_object('bill_number', r.bill_number, 'register_date', r.register_date,
                                   'amount', r.amount, 'paid', mb.amount, 'type', mb.type) ORDER BY mb.id), '[]'::json) AS j
                         FROM memo_bills mb JOIN register_entry r ON r.id = mb.bill_id WHERE mb.memo_id = %s""", (record_id,))
        out["bills"] = (cur.fetchone() or {}).get("j") or []
    return out


def run_delete(record_type: str, record_id: int, actor_id: int) -> Optional[str]:
    """Delete with DM's own code. Returns None on success, else the refusal text."""
    try:
        with _acting_as(actor_id):
            if record_type == "register_entry":
                from hca_backend.Entities import RegisterEntry
                # NOT retrieve_from_id.get_from_id: for register_entry it has no WHERE and
                # returns the first bill in the table (found 2026-12-09).
                with tx() as cur:
                    cur.execute("""SELECT id, supplier_id, party_id, to_char(register_date, 'DD/MM/YYYY') AS register_date,
                                          floor(amount)::integer AS amount, floor(partial_amount)::integer AS partial_amount,
                                          gr_amount, bill_number, status, deduction
                                     FROM register_entry WHERE id = %s""", (record_id,))
                    data = cur.fetchone()
                if not data or int(data["id"]) != int(record_id):
                    return "It no longer exists."
                result = RegisterEntry.from_dict(dict(data)).delete()
                if isinstance(result, dict) and result.get("status") == "error":
                    return result.get("message") or "DM refused the delete."
                with tx() as cur:
                    cur.execute("SELECT 1 FROM register_entry WHERE id = %s", (record_id,))
                    if cur.fetchone():
                        return "DM's delete did not remove it."
                return None
            if record_type == "memo_entry":
                from hca_backend.v2.services.memo import MemoService
                ok, message = MemoService.delete_memo(record_id)
                return None if ok else (message or "DM refused the delete.")
            if record_type == "dalali_entry":
                from hca_backend.v2.services.dalali import DalaliService
                ok, message = DalaliService.delete_dalali_entry(record_id, actor_id)
                return None if ok else (message or "DM refused the delete.")
    except Exception as e:  # DM's code raises DataError / IntegrityError on refusals
        try:
            from hca_backend.v2.extensions import db
            db.session.rollback()
        except Exception:
            pass
        msg = getattr(e, "message", None) or (e.dict().get("message") if hasattr(e, "dict") else None) or str(e)
        return str(msg)[:500]
    return "Unknown entry type."


def run_create(record_type: str, payload: Dict[str, Any], requester_id: int) -> Tuple[Optional[int], Optional[str]]:
    """Save with DM's own create code as the requester. Returns (new id, None) or (None, refusal)."""
    payload = dict(payload)
    try:
        with _acting_as(requester_id):
            if record_type == "register_entry":
                from hca_backend.Entities import RegisterEntry
                payload["created_by"] = requester_id
                result = RegisterEntry.insert(payload)
                if result.get("status") != "okay":
                    return None, result.get("message") or "DM refused to save it."
                return _new_id(result, "register_entry", payload), None
            if record_type == "memo_entry":
                from hca_backend.Entities import MemoEntry
                result = MemoEntry.insert(payload)
                if result.get("status") != "okay":
                    return None, result.get("message") or "DM refused to save it."
                return _new_id(result, "memo_entry", payload), None
            if record_type == "dalali_entry":
                from hca_backend.v2.schemas.dalali import DalaliEntryCreate
                from hca_backend.v2.services.dalali import DalaliService
                payload["created_by"] = requester_id
                payload.pop("status", None)
                data = DalaliEntryCreate.model_validate(payload).model_dump()
                ok, result = DalaliService.create_dalali_entry(data)
                if not ok:
                    return None, str(result)
                return int(result.id), None
    except Exception as e:
        try:
            from hca_backend.v2.extensions import db
            db.session.rollback()
        except Exception:
            pass
        msg = getattr(e, "message", None) or (e.dict().get("message") if hasattr(e, "dict") else None) or str(e)
        return None, str(msg)[:500]
    return None, "Unknown entry type."


def _new_id(result: Dict[str, Any], record_type: str, payload: Dict[str, Any]) -> Optional[int]:
    for key in ("id", "memo_id", "register_entry_id"):
        if result.get(key):
            try:
                return int(result[key])
            except (TypeError, ValueError):
                pass
    data = result.get("data") if isinstance(result.get("data"), dict) else None
    if data and data.get("id"):
        return int(data["id"])
    with tx() as cur:
        if record_type == "register_entry":
            cur.execute("""SELECT id FROM register_entry WHERE bill_number = %s AND supplier_id = %s AND party_id = %s
                           ORDER BY id DESC LIMIT 1""", (payload.get("bill_number"), payload.get("supplier_id"), payload.get("party_id")))
        else:
            cur.execute("""SELECT id FROM memo_entry WHERE memo_number = %s AND supplier_id = %s
                           ORDER BY id DESC LIMIT 1""", (payload.get("memo_number"), payload.get("supplier_id")))
        row = cur.fetchone()
    return int(row["id"]) if row else None


def decide(person: Person, request_id: int, action: str, note: Optional[str] = None,
           confirm_risks: Iterable[str] = (), bulk: bool = False) -> Dict[str, Any]:
    if action not in ("approve", "reject"):
        raise ApprovalError(400, "BAD_ACTION", "Approve or reject.")
    if not person.can_approve:
        raise ApprovalError(403, "NOT_AN_APPROVER", "Only Rajesh, Dhruv or Priyanka can approve or reject requests.")
    note = (note or "").strip() or None
    if note and len(note) > 500:
        raise ApprovalError(400, "NOTE_TOO_LONG", "Please keep the note under 500 characters.")
    if action == "reject" and not note and not bulk:
        raise ApprovalError(400, "NOTE_REQUIRED", "Please say why it is rejected.")
    conn = _connect()
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SET TIME ZONE 'Asia/Kolkata'")
        # One decision at a time across ALL requests (the both-copies check needs it).
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('dm_approvals_decide'))")
        expire_unlocks(cur)
        row = _lock_request(cur, request_id)
        if row["status"] != "pending":
            raise _already_decided(cur, row)
        updates: Dict[str, Any] = {"decided_by": person.id, "decision_note": note}
        if action == "reject":
            updates["status"] = "rejected"
        elif row["kind"] == "unlock":
            if record_summary(cur, row["record_type"], row["record_id"]) is None:
                updates.update(status="failed", failure="The entry no longer exists.")
            else:
                updates.update(status="approved", expires_at=now_ist() + UNLOCK_FOR)
        elif row["kind"] == "delete":
            summary = record_summary(cur, row["record_type"], row["record_id"])
            if summary is None:
                updates.update(status="failed", failure="The entry no longer exists.")
            else:
                risks = [r for r in delete_risks(cur, row) if r[0] not in set(confirm_risks or ())]
                if risks:
                    code, message = risks[0]
                    raise ApprovalError(409, code, message, risks=[{"code": c, "message": m} for c, m in risks])
                blocker = delete_blocker(cur, row["record_type"], row["record_id"], summary)
                if blocker:
                    updates.update(status="failed", failure=blocker)
                else:
                    snap = snapshot(cur, row["record_type"], row["record_id"])
                    problem = run_delete(row["record_type"], row["record_id"], person.id)
                    if problem:
                        updates.update(status="failed", failure=problem)
                    else:
                        reason = REASONS.get(row.get("reason_code") or "", "")
                        if row.get("reason"):
                            reason = f"{reason}: {row['reason']}" if reason else row["reason"]
                        cur.execute("""INSERT INTO trash (record_type, record_id, label, summary, snapshot, deleted_by, request_id)
                                       VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                                    (row["record_type"], row["record_id"], label_for(row["record_type"], summary),
                                     Json(dict(summary, reason=reason)), Json(snap), person.id, row["id"]))
                        updates.update(status="approved", result_id=cur.fetchone()["id"])
        else:  # entry
            new_id, problem = run_create(row["record_type"], row["payload"], int(row["requester_id"]))
            if problem:
                updates.update(status="failed", failure=problem)
            else:
                updates.update(status="approved", result_id=new_id)
                if new_id:
                    fresh = record_summary(cur, row["record_type"], new_id)
                    if fresh:
                        updates["summary"] = Json(fresh)
        sets = ", ".join(f"{k} = %s" for k in updates) + ", decided_at = now()"
        cur.execute(f"UPDATE approval_requests SET {sets} WHERE id = %s RETURNING *", list(updates.values()) + [request_id])
        row = cur.fetchone()
        _cancel_alerts(cur, request_id)
        _tell_requester(cur, row, person)
        out = serialize(cur, row, person)
        conn.commit()
        return out
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def withdraw(person: Person, request_id: int) -> Dict[str, Any]:
    with tx() as cur:
        row = _lock_request(cur, request_id)
        if int(row["requester_id"]) != person.id:
            raise ApprovalError(403, "NOT_YOURS", "Only the person who asked can withdraw a request.")
        if row["status"] != "pending":
            raise _already_decided(cur, row)
        cur.execute("UPDATE approval_requests SET status = 'withdrawn', decided_at = now(), decided_by = %s WHERE id = %s RETURNING *",
                    (person.id, request_id))
        row = cur.fetchone()
        _cancel_alerts(cur, request_id)
        return serialize(cur, row, person)


def bulk(person: Person, action: str, ids: List[int], note: Optional[str]) -> Dict[str, Any]:
    if not person.can_approve:
        raise ApprovalError(403, "NOT_AN_APPROVER", "Only Rajesh, Dhruv or Priyanka can approve or reject requests.")
    ids = list(dict.fromkeys(int(i) for i in ids or []))[:200]
    if not ids:
        raise ApprovalError(400, "NOTHING_SELECTED", "Select at least one request.")
    with tx() as cur:
        cur.execute("SELECT * FROM approval_requests WHERE id = ANY(%s)", (ids,))
        rows = {int(r["id"]): r for r in cur.fetchall()}
    # A double entry and its original in the same batch: decide neither.
    deleting = {(r["record_type"], r["record_id"]) for r in rows.values() if r["kind"] == "delete"}
    both = set()
    if action == "approve":
        for r in rows.values():
            if r["kind"] == "delete" and r.get("reason_code") == "double_entry" and (r["original_type"], r["original_id"]) in deleting:
                both.add(int(r["id"]))
                for o in rows.values():
                    if o["kind"] == "delete" and (o["record_type"], o["record_id"]) == (r["original_type"], r["original_id"]):
                        both.add(int(o["id"]))
    results = []
    for rid in ids:
        if rid not in rows:
            results.append({"id": rid, "ok": False, "code": "NOT_FOUND", "message": "This request doesn't exist."})
            continue
        if rid in both:
            results.append({"id": rid, "ok": False, "code": "BOTH_SELECTED",
                            "message": "A double entry and its original were both selected — decide them one at a time."})
            continue
        try:
            out = decide(person, rid, action, note, bulk=True)
            results.append({"id": rid, "ok": out["status"] in ("approved", "rejected"), "status": out["status"],
                            **({"message": out.get("failure")} if out["status"] == "failed" else {})})
        except ApprovalError as e:
            results.append({"id": rid, "ok": False, "code": e.code, "message": e.message})
    return {"results": results}


# ---------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------

def _names(cur, ids: Iterable) -> Dict[int, str]:
    ids = [int(i) for i in set(ids) if i is not None]
    if not ids:
        return {}
    cur.execute("SELECT id, full_name, username FROM users WHERE id = ANY(%s)", (ids,))
    return {int(r["id"]): display_name(r["full_name"], r["username"]) for r in cur.fetchall()}


def _note_out(row: Dict[str, Any], names: Dict[int, str], viewer: Person) -> Dict[str, Any]:
    return {"id": row["id"], "request_id": row["request_id"], "author_id": row["author_id"],
            "author": names.get(int(row["author_id"]), "Someone"), "body": row["body"],
            "created_at": iso(row["created_at"]), "edited_at": iso(row.get("edited_at")),
            "mine": int(row["author_id"]) == viewer.id}


def serialize(cur, row: Dict[str, Any], viewer: Person, detail: bool = False) -> Dict[str, Any]:
    summary = row.get("summary") or {}
    names = _names(cur, [row.get("requester_id"), row.get("decided_by")])
    status = row["status"]
    if status == "approved" and row["kind"] == "unlock":
        if row.get("used_at"):
            status = "used"
        elif row.get("expires_at") and row["expires_at"] <= now_ist():
            status = "expired"
    record_id = row.get("record_id") if row["kind"] != "entry" else row.get("result_id")
    label = label_for(row["record_type"], summary)
    if row["kind"] == "entry" and not summary.get("number"):
        label = f"New {TYPE_WORDS[row['record_type']].lower()}"
    original = None
    if row.get("original_id"):
        osum = summary.get("original_at_request") or record_summary(cur, row["original_type"], row["original_id"]) or {}
        original = {"record_type": row["original_type"], "record_id": row["original_id"],
                    "label": label_for(row["original_type"], osum), "link": record_link(row["original_type"], row["original_id"])}
    result = None
    if status in ("approved", "used", "expired") and row.get("result_id"):
        if row["kind"] == "entry":
            result = {"record_type": row["record_type"], "record_id": row["result_id"], "label": label,
                      "link": record_link(row["record_type"], row["result_id"])}
        elif row["kind"] == "delete":
            result = {"trash_id": row["result_id"], "link": f"/trash/{row['result_id']}"}
    cur.execute("SELECT count(*) AS n FROM request_notes WHERE request_id = %s", (row["id"],))
    notes_count = int(cur.fetchone()["n"])
    latest = None
    if notes_count:
        cur.execute("SELECT * FROM request_notes WHERE request_id = %s ORDER BY created_at DESC LIMIT 1", (row["id"],))
        n = cur.fetchone()
        latest = _note_out(n, _names(cur, [n["author_id"]]), viewer)
    record_alive = bool(record_id) and record_summary(cur, row["record_type"], record_id) is not None
    out = {
        "id": row["id"], "kind": row["kind"], "kind_label": KIND_LABELS[row["kind"]], "status": status,
        "record_type": row["record_type"], "record_id": record_id, "label": label,
        "summary": {k: v for k, v in summary.items() if k != "original_at_request"},
        "reason_code": row.get("reason_code"), "reason_label": REASONS.get(row.get("reason_code") or ""),
        "reason": row.get("reason"), "original": original,
        "requester_id": row["requester_id"], "requester": names.get(int(row["requester_id"]), "Someone"),
        "created_at": iso(row["created_at"]),
        "decided_by": names.get(int(row["decided_by"])) if row.get("decided_by") else None,
        "decided_at": iso(row.get("decided_at")), "decision_note": row.get("decision_note"),
        "failure": row.get("failure"), "expires_at": iso(row.get("expires_at")), "used_at": iso(row.get("used_at")),
        "result": result, "link": f"/approvals/{row['id']}",
        "record_link": record_link(row["record_type"], record_id) if record_alive else None,
        "notes_count": notes_count, "latest_note": latest,
        "can_decide": viewer.can_approve and row["status"] == "pending",
        "can_withdraw": int(row["requester_id"]) == viewer.id and row["status"] == "pending",
    }
    if detail:
        if row["kind"] == "entry":
            out["payload"] = row.get("payload")
        out["record"] = record_detail(cur, row["record_type"], record_id) if record_id else None
        if row["kind"] == "delete" and status == "approved" and row.get("result_id"):
            cur.execute("SELECT snapshot FROM trash WHERE id = %s", (row["result_id"],))
            t = cur.fetchone()
            out["deleted_snapshot"] = t["snapshot"] if t else None
        if row.get("original_id"):
            now_sum = record_summary(cur, row["original_type"], row["original_id"])
            cur_sum = record_summary(cur, row["record_type"], row["record_id"]) or summary
            shown = now_sum or summary.get("original_at_request") or {}
            out["original"] = dict(shown, **(original or {}), summary=shown, gone=now_sum is None,
                                   differences=[k for k in ("date", "amount", "supplier", "party")
                                                if now_sum and cur_sum.get(k) != now_sum.get(k)])
            if now_sum is None:
                out["original"]["link"] = None
        if row["kind"] == "delete":
            kept = _kept_original_for(cur, row["record_type"], row["record_id"])
            out["kept_original_for"] = {"request_id": kept["id"], "label": label_for(kept["record_type"], kept["summary"])} if kept else None
            out["risks"] = [{"code": c, "message": m} for c, m in delete_risks(cur, row)] if row["status"] == "pending" else []
        cur.execute("SELECT * FROM request_notes WHERE request_id = %s ORDER BY created_at", (row["id"],))
        notes = cur.fetchall()
        nn = _names(cur, [n["author_id"] for n in notes])
        out["notes"] = [_note_out(n, nn, viewer) for n in notes]
        if row["kind"] != "entry" and record_id:
            s = record_summary(cur, row["record_type"], record_id)
            out["late_at"] = iso(late_at(s)) if s else None
    return out


def _rows(cur, sql: str, args) -> List[Dict[str, Any]]:
    cur.execute(f"SELECT coalesce(json_agg(row_to_json(x)), '[]'::json) AS j FROM ({sql}) x", args)
    return (cur.fetchone() or {}).get("j") or []


def entry_json(cur, record_type: str, record_id) -> Optional[Dict[str, Any]]:
    """The entry as one flat object with names (supplier_name, party_name, created_by_name, bank_name...)
    and its child rows — what the approval page and Trash show. None if it is gone."""
    if record_id is None or record_type not in RECORD_TYPES:
        return None
    cur.execute(f"""SELECT row_to_json(t) AS j, s.name AS supplier_name, coalesce(u.full_name, u.username) AS created_by_name
                      FROM {record_type} t LEFT JOIN supplier s ON s.id = t.supplier_id
                      LEFT JOIN users u ON u.id = t.created_by WHERE t.id = %s""", (record_id,))
    row = cur.fetchone()
    if not row:
        return None
    out = dict(row["j"])
    out["supplier_name"] = row["supplier_name"]
    out["created_by_name"] = row["created_by_name"]
    if record_type in ("register_entry", "memo_entry") and out.get("party_id"):
        cur.execute("SELECT name FROM party WHERE id = %s", (out["party_id"],))
        out["party_name"] = (cur.fetchone() or {}).get("name")
    if record_type == "register_entry":
        out["memo_bills"] = _rows(cur, """SELECT mb.id, mb.type, mb.amount, m.memo_number, coalesce(m.is_out_station,false) AS is_out_station
                                            FROM memo_bills mb JOIN memo_entry m ON m.id = mb.memo_id WHERE mb.bill_id = %s ORDER BY mb.id""",
                                  (record_id,))
        out["item_entries"] = _rows(cur, "SELECT * FROM item_entry WHERE register_entry_id = %s ORDER BY id", (record_id,))
    elif record_type == "memo_entry":
        out["memo_bills"] = _rows(cur, """SELECT mb.id, mb.bill_id, mb.type, mb.amount, r.bill_number, r.amount AS bill_amount,
                                                 r.register_date AS bill_date
                                            FROM memo_bills mb JOIN register_entry r ON r.id = mb.bill_id WHERE mb.memo_id = %s ORDER BY mb.id""",
                                  (record_id,))
        out["payment"] = _rows(cur, """SELECT mp.id, mp.amount, mp.cheque_number, mp.cheque_date, mp.payment_mode, mp.bank_id, b.name AS bank_name
                                         FROM memo_payments mp LEFT JOIN bank b ON b.id = mp.bank_id WHERE mp.memo_id = %s ORDER BY mp.id""",
                               (record_id,))
        out["part_payments"] = _rows(cur, "SELECT * FROM part_payments WHERE memo_id = %s ORDER BY id", (record_id,))
        out["memo_dalali_payments"] = _rows(cur, "SELECT * FROM memo_dalali_payments WHERE memo_id = %s ORDER BY id", (record_id,))
    elif record_type == "dalali_entry":
        out["dalali_bills"] = _rows(cur, """SELECT b.id, b.memo_id, m.memo_number, coalesce(m.is_out_station,false) AS is_out_station,
                                                   m.commision, m.amount, p.name AS party_name
                                              FROM dalali_bills b JOIN memo_entry m ON m.id = b.memo_id
                                              LEFT JOIN party p ON p.id = m.party_id WHERE b.dalali_id = %s ORDER BY m.memo_number""",
                                    (record_id,))
        out["dalali_sender_payments"] = _rows(cur, """SELECT sp.*, b.name AS bank_name FROM dalali_sender_payments sp
                                                        LEFT JOIN bank b ON b.id = sp.bank_id WHERE sp.dalali_id = %s ORDER BY sp.id""",
                                              (record_id,))
        out["dalali_receiver_payments"] = _rows(cur, """SELECT rp.*, f.name AS firm_name, fb.name AS firm_bank_name
                                                          FROM dalali_receiver_payments rp LEFT JOIN firm f ON f.id = rp.firm_id
                                                          LEFT JOIN firm_bank fb ON fb.id = rp.firm_bank_id
                                                         WHERE rp.dalali_id = %s ORDER BY rp.id""", (record_id,))
        out["part_dalali"] = _rows(cur, "SELECT * FROM part_dalali WHERE dalali_id = %s ORDER BY id", (record_id,))
        out["tds_details"] = _rows(cur, "SELECT * FROM tds_details WHERE dalali_id = %s ORDER BY id", (record_id,))
    return json.loads(json.dumps(out, default=str))


def record_detail(cur, record_type: str, record_id) -> Optional[Dict[str, Any]]:
    return entry_json(cur, record_type, record_id)


def get_request(person: Person, request_id: int) -> Dict[str, Any]:
    with tx() as cur:
        expire_unlocks(cur)
        cur.execute("SELECT * FROM approval_requests WHERE id = %s", (request_id,))
        row = cur.fetchone()
        if row is None:
            raise ApprovalError(404, "NOT_FOUND", "This request doesn't exist.")
        if not person.sees_all and int(row["requester_id"]) != person.id:
            raise ApprovalError(403, "FORBIDDEN", "This request belongs to someone else.")
        out = serialize(cur, row, person, detail=True)
        if person.can_approve and row["status"] == "pending":
            cur.execute("SELECT id FROM approval_requests WHERE status = 'pending' AND id <> %s ORDER BY created_at LIMIT 1",
                        (request_id,))
            nxt = cur.fetchone()
            out["next_pending_id"] = nxt["id"] if nxt else None
        elif person.can_approve:
            cur.execute("SELECT id FROM approval_requests WHERE status = 'pending' ORDER BY created_at LIMIT 1")
            nxt = cur.fetchone()
            out["next_pending_id"] = nxt["id"] if nxt else None
        return out


def list_requests(person: Person, status: str = "pending", kind: Optional[str] = None, mine: bool = False,
                  q: Optional[str] = None, page: int = 1, per_page: int = 30) -> Dict[str, Any]:
    page = max(1, int(page or 1))
    per_page = min(100, max(1, int(per_page or 30)))
    where, args = [], []
    if status == "pending":
        where.append("r.status = 'pending'")
    elif status == "decided":
        where.append("r.status <> 'pending'")
    if kind in KIND_LABELS:
        where.append("r.kind = %s")
        args.append(kind)
    if mine or not person.sees_all:
        where.append("r.requester_id = %s")
        args.append(person.id)
    if q and q.strip():
        term = f"%{q.strip().lower()}%"
        digits = re.sub(r"\D", "", q)
        where.append("""(lower(coalesce(r.summary->>'supplier','')) LIKE %s OR lower(coalesce(r.summary->>'party','')) LIKE %s
                          OR lower(coalesce(u.full_name, u.username)) LIKE %s OR lower(coalesce(r.reason,'')) LIKE %s
                          OR (%s <> '' AND regexp_replace(coalesce(r.summary->>'number',''), '\\D', '', 'g') = %s))""")
        args += [term, term, term, term, digits, digits]
    sql_where = ("WHERE " + " AND ".join(where)) if where else ""
    order = "r.created_at ASC" if status == "pending" else "coalesce(r.decided_at, r.created_at) DESC"
    with tx() as cur:
        expire_unlocks(cur)
        cur.execute(f"SELECT count(*) AS n FROM approval_requests r JOIN users u ON u.id = r.requester_id {sql_where}", args)
        total = int(cur.fetchone()["n"])
        cur.execute(f"""SELECT r.* FROM approval_requests r JOIN users u ON u.id = r.requester_id {sql_where}
                        ORDER BY {order} LIMIT %s OFFSET %s""", args + [per_page, (page - 1) * per_page])
        rows = cur.fetchall()
        items = [serialize(cur, r, person) for r in rows]
        counts = _counts(cur, person)
    return {"items": items, "total": total, "page": page, "per_page": per_page, "pending_count": counts["pending"]}


def _counts(cur, person: Person) -> Dict[str, int]:
    cur.execute("""SELECT count(*) FILTER (WHERE TRUE) AS all_pending,
                          count(*) FILTER (WHERE requester_id = %s) AS mine
                     FROM approval_requests WHERE status = 'pending'""", (person.id,))
    r = cur.fetchone()
    return {"pending": int(r["all_pending"]) if person.sees_all else int(r["mine"]), "mine_pending": int(r["mine"])}


def counts(person: Person) -> Dict[str, int]:
    with tx() as cur:
        return _counts(cur, person)


def original_candidates(person: Person, record_type: str, record_id: int, q: Optional[str] = None) -> List[Dict[str, Any]]:
    if record_type not in RECORD_TYPES:
        raise ApprovalError(400, "BAD_TYPE", "Unknown entry type.")
    table = record_type
    number_col = {"register_entry": "bill_number", "memo_entry": "memo_number", "dalali_entry": "dalali_number"}[record_type]
    with tx() as cur:
        me = record_summary(cur, record_type, record_id)
        if me is None:
            raise ApprovalError(404, "NOT_FOUND", "This entry no longer exists.")
        where = ["t.id <> %s"]
        args: List[Any] = [record_id]
        digits = re.sub(r"\D", "", q or "")
        any_supplier = record_type == "register_entry" and digits
        if not any_supplier:
            where.append("t.supplier_id = %s")
            args.append(me["supplier_id"])
            if record_type != "dalali_entry" and me.get("party_id"):
                where.append("t.party_id = %s")
                args.append(me["party_id"])
        if digits:
            where.append(f"(t.{number_col}::text LIKE %s OR t.amount::text LIKE %s)")
            args += [digits + "%", digits + "%"]
        cur.execute(f"""SELECT t.id FROM {table} t WHERE {' AND '.join(where)}
                        ORDER BY (t.amount = %s) DESC, abs(t.register_date::date - %s::date), t.id DESC LIMIT 30""",
                    args + [me["amount"] or 0, me["date"] or now_ist().date().isoformat()])
        ids = [r["id"] for r in cur.fetchall()]
        out = []
        for i in ids:
            s = record_summary(cur, record_type, i)
            if s:
                out.append({"record_type": record_type, "record_id": i, "label": label_for(record_type, s),
                            "number": s["number"], "date": s["date"], "amount": s["amount"], "supplier": s["supplier"],
                            "party": s["party"], "created_by": s["created_by"], "created_at": s["created_at"]})
        return out


def open_unlocks_for(person: Person) -> List[Dict[str, Any]]:
    with tx() as cur:
        expire_unlocks(cur)
        cur.execute("""SELECT * FROM approval_requests WHERE kind = 'unlock' AND status = 'approved' AND requester_id = %s
                         AND expires_at > now() AND used_at IS NULL ORDER BY expires_at""", (person.id,))
        out = []
        for r in cur.fetchall():
            s = record_summary(cur, r["record_type"], r["record_id"]) or r["summary"]
            out.append({"request_id": r["id"], "record_type": r["record_type"], "record_id": r["record_id"],
                        "label": label_for(r["record_type"], s), "summary": s, "expires_at": iso(r["expires_at"]),
                        "link": edit_link(r["record_type"], r["record_id"])})
        return out


# ---------------------------------------------------------------------------
# guards used by the existing save / delete routes
# ---------------------------------------------------------------------------

def check_edit(person: Optional[Person], record_type: str, record_id: int,
               new_date=None) -> Optional[int]:
    """Raise if this staff edit is not allowed. Returns the unlock request id to use up after a good save."""
    if person is None or not person.is_staff:
        return None
    with tx() as cur:
        expire_unlocks(cur)
        summary = record_summary(cur, record_type, record_id)
        if summary is None:
            return None  # let the route give its own 404
        label = label_for(record_type, summary)
        if new_date is not None:
            day = parse_day(new_date)
            if day and day < closed_before() and day.isoformat() != summary.get("date"):
                raise ApprovalError(409, "PREVIOUS_FY_DATE",
                                    f"{fmt_day(day)} is in a closed financial year. Ask Rajesh, Dhruv or Priyanka to change the date.")
        if not is_late(summary):
            return None
        unlock = open_unlock(cur, person.id, record_type, record_id)
        if unlock:
            return int(unlock["id"])
        pending = pending_for(cur, record_type, record_id, "unlock")
    raise ApprovalError(403, "EDIT_LOCKED",
                        f"{label} was entered more than 2 days ago, so it is locked. Ask for an unlock to edit it.",
                        record_type=record_type, record_id=record_id,
                        pending_request_id=pending["id"] if pending else None)


def use_unlock(unlock_id: Optional[int]) -> None:
    if not unlock_id:
        return
    with tx() as cur:
        cur.execute("UPDATE approval_requests SET used_at = now(), status = 'used' WHERE id = %s AND used_at IS NULL",
                    (unlock_id,))


def check_delete(person: Optional[Person], record_type: str, record_id: int) -> None:
    if person is None or not person.is_staff:
        return
    with tx() as cur:
        summary = record_summary(cur, record_type, record_id)
        if summary is None or not is_late(summary):
            return
        label = label_for(record_type, summary)
        pending = pending_for(cur, record_type, record_id, "delete")
    raise ApprovalError(403, "LATE_DELETE_NEEDS_REQUEST",
                        f"{label} was entered more than 2 days ago. Use \"Request deletion\" — Rajesh, Dhruv or Priyanka will approve it.",
                        record_type=record_type, record_id=record_id,
                        pending_request_id=pending["id"] if pending else None)


def check_create(person: Optional[Person], record_type: str, payload: Dict[str, Any]) -> None:
    day = needs_entry_approval(person, record_type, payload or {})
    if day:
        raise ApprovalError(409, "NEEDS_APPROVAL_PREVIOUS_FY",
                            f"{fmt_day(day)} is in a closed financial year. Send this entry for approval — it is saved "
                            f"once Rajesh, Dhruv or Priyanka approve it.",
                            record_type=record_type, entry_date=day.isoformat(), fy_start=fy_start(now_ist().date()).isoformat())


# ---------------------------------------------------------------------------
# notes
# ---------------------------------------------------------------------------

def _note_access(cur, person: Person, request_id: int) -> Dict[str, Any]:
    cur.execute("SELECT id, requester_id FROM approval_requests WHERE id = %s", (request_id,))
    row = cur.fetchone()
    if row is None:
        raise ApprovalError(404, "NOT_FOUND", "This request doesn't exist.")
    if not person.sees_all and int(row["requester_id"]) != person.id:
        raise ApprovalError(403, "NOTES_FORBIDDEN", "Only approvers, admins and the person who asked can see these notes.")
    return row


def list_notes(person: Person, request_id: int) -> List[Dict[str, Any]]:
    with tx() as cur:
        _note_access(cur, person, request_id)
        cur.execute("SELECT * FROM request_notes WHERE request_id = %s ORDER BY created_at", (request_id,))
        rows = cur.fetchall()
        names = _names(cur, [r["author_id"] for r in rows])
        return [_note_out(r, names, person) for r in rows]


def _clean_body(body) -> str:
    body = (body or "").strip()
    if not body:
        raise ApprovalError(400, "NOTE_EMPTY", "Write something first.")
    if len(body) > 1000:
        raise ApprovalError(400, "NOTE_TOO_LONG", "Please keep a note under 1000 characters.")
    return body


def add_note(person: Person, request_id: int, body) -> Dict[str, Any]:
    body = _clean_body(body)
    with tx() as cur:
        _note_access(cur, person, request_id)
        cur.execute("INSERT INTO request_notes (request_id, author_id, body) VALUES (%s, %s, %s) RETURNING *",
                    (request_id, person.id, body))
        return _note_out(cur.fetchone(), {person.id: person.name}, person)


def edit_note(person: Person, note_id: int, body) -> Dict[str, Any]:
    body = _clean_body(body)
    with tx() as cur:
        cur.execute("SELECT * FROM request_notes WHERE id = %s FOR UPDATE", (note_id,))
        row = cur.fetchone()
        if row is None:
            raise ApprovalError(404, "NOT_FOUND", "This note doesn't exist.")
        if int(row["author_id"]) != person.id:
            raise ApprovalError(403, "NOT_YOUR_NOTE", "Only the person who wrote a note can change it.")
        cur.execute("UPDATE request_notes SET body = %s, edited_at = now() WHERE id = %s RETURNING *", (body, note_id))
        return _note_out(cur.fetchone(), {person.id: person.name}, person)


def delete_note(person: Person, note_id: int) -> None:
    with tx() as cur:
        cur.execute("SELECT * FROM request_notes WHERE id = %s FOR UPDATE", (note_id,))
        row = cur.fetchone()
        if row is None:
            raise ApprovalError(404, "NOT_FOUND", "This note doesn't exist.")
        if int(row["author_id"]) != person.id:
            raise ApprovalError(403, "NOT_YOUR_NOTE", "Only the person who wrote a note can delete it.")
        cur.execute("DELETE FROM request_notes WHERE id = %s", (note_id,))


# ---------------------------------------------------------------------------
# in-app notifications + trash
# ---------------------------------------------------------------------------

def my_notifications(person: Person, limit: int = 30) -> Dict[str, Any]:
    with tx() as cur:
        cur.execute("""SELECT n.*, r.status AS request_status, r.kind AS request_kind FROM user_notifications n
                         LEFT JOIN approval_requests r ON r.id = n.request_id
                        WHERE n.user_id = %s ORDER BY n.created_at DESC LIMIT %s""", (person.id, limit))
        outcome = {"approved": "approved", "used": "approved", "expired": "approved", "rejected": "rejected", "failed": "failed"}
        items = [{"id": r["id"], "request_id": r["request_id"], "kind": r["kind"], "request_kind": r["request_kind"],
                  "outcome": outcome.get(r["request_status"] or ""), "title": r["title"], "body": r["body"],
                  "link": r["link"], "read_at": iso(r["read_at"]), "created_at": iso(r["created_at"])} for r in cur.fetchall()]
        cur.execute("SELECT count(*) AS n FROM user_notifications WHERE user_id = %s AND read_at IS NULL", (person.id,))
        return {"items": items, "unread": int(cur.fetchone()["n"])}


def mark_read(person: Person, ids: Optional[List[int]] = None, all_: bool = False) -> Dict[str, Any]:
    with tx() as cur:
        if all_:
            cur.execute("UPDATE user_notifications SET read_at = now() WHERE user_id = %s AND read_at IS NULL", (person.id,))
        elif ids:
            cur.execute("UPDATE user_notifications SET read_at = now() WHERE user_id = %s AND id = ANY(%s) AND read_at IS NULL",
                        (person.id, [int(i) for i in ids]))
    return my_notifications(person)


def _trash_out(cur, r: Dict[str, Any], names: Dict[int, str], detail: bool = False) -> Dict[str, Any]:
    out = {"id": r["id"], "record_type": r["record_type"], "label": r["label"], "summary": r["summary"],
           "deleted_by": names.get(int(r["deleted_by"])) if r.get("deleted_by") else None,
           "deleted_at": iso(r["deleted_at"]), "request_id": r.get("request_id"),
           "reason": (r["summary"] or {}).get("reason")}
    if detail:
        out["snapshot"] = r["snapshot"]
        if r.get("request_id"):
            cur.execute("""SELECT r.requester_id, u.full_name, u.username FROM approval_requests r JOIN users u ON u.id = r.requester_id
                            WHERE r.id = %s""", (r["request_id"],))
            q = cur.fetchone()
            out["requested_by"] = display_name(q["full_name"], q["username"]) if q else None
    return out


def list_trash(person: Person, q: Optional[str] = None, record_type: Optional[str] = None, page: int = 1,
               per_page: int = 30) -> Dict[str, Any]:
    if not person.sees_all:
        raise ApprovalError(403, "FORBIDDEN", "Only approvers and admins can open Trash.")
    where, args = [], []
    if record_type in RECORD_TYPES:
        where.append("record_type = %s")
        args.append(record_type)
    if q and q.strip():
        term = f"%{q.strip().lower()}%"
        where.append("(lower(label) LIKE %s OR lower(coalesce(summary->>'supplier','')) LIKE %s OR lower(coalesce(summary->>'party','')) LIKE %s)")
        args += [term, term, term]
    sql_where = ("WHERE " + " AND ".join(where)) if where else ""
    page = max(1, int(page or 1))
    with tx() as cur:
        cur.execute(f"SELECT count(*) AS n FROM trash {sql_where}", args)
        total = int(cur.fetchone()["n"])
        cur.execute(f"SELECT * FROM trash {sql_where} ORDER BY deleted_at DESC LIMIT %s OFFSET %s",
                    args + [per_page, (page - 1) * per_page])
        rows = cur.fetchall()
        names = _names(cur, [r["deleted_by"] for r in rows])
        return {"items": [_trash_out(cur, r, names) for r in rows], "total": total, "page": page, "per_page": per_page}


def get_trash(person: Person, trash_id: int) -> Dict[str, Any]:
    if not person.sees_all:
        raise ApprovalError(403, "FORBIDDEN", "Only approvers and admins can open Trash.")
    with tx() as cur:
        cur.execute("SELECT * FROM trash WHERE id = %s", (trash_id,))
        r = cur.fetchone()
        if r is None:
            raise ApprovalError(404, "NOT_FOUND", "Not in Trash.")
        return _trash_out(cur, r, _names(cur, [r["deleted_by"]]), detail=True)
