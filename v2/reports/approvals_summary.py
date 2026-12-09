"""
9 pm approvals summary for the DM Agency approval group (owner, 2026-12-09: same as
Global Holani Tradelink's — a 3-line WhatsApp message + a formatted PDF).

Window for day D = [D-1 21:00, D 21:00) IST, so every decision is in exactly one
summary. A day is "active" when a request was made or decided in the window;
notes alone never make a day. "Still waiting" = pending at 21:00.

    python -m hca_backend.v2.reports.approvals_summary 2026-12-09            # print the text
    python -m hca_backend.v2.reports.approvals_summary 2026-12-09 --pdf x.pdf
"""
from __future__ import annotations

import io
import os
import re
import sys
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional

from ..core import approvals as ap

FIRM = os.getenv("APPROVALS_FIRM_NAME", "DM Agency")
STATUS_WORDS = {"approved": "Approved", "rejected": "Rejected", "failed": "Approved - failed", "used": "Approved",
                "expired": "Approved", "withdrawn": "Withdrawn"}


def window(day: date):
    end = ap.IST.localize(datetime.combine(day, time(21, 0)))
    return end - timedelta(days=1), end


def window_closed(day: date) -> bool:
    return ap.now_ist() >= window(day)[1]


def _who(cur, user_id) -> str:
    p = ap.person_by_id(cur, user_id)
    return p.name if p else ""


def _label(row) -> str:
    s = row.get("summary") or {}
    if row["kind"] == "entry" and not s.get("number"):
        return f"New {ap.TYPE_WORDS[row['record_type']].lower()}"
    return ap.label_for(row["record_type"], s)


def _what(row) -> str:
    s = row.get("summary") or {}
    bits = [_label(row)]
    if s.get("date"):
        bits.append(ap.fmt_day(s["date"]))
    if s.get("amount") is not None:
        bits.append(ap.fmt_rs(s["amount"]))
    names = " -> ".join(x for x in (s.get("supplier"), s.get("party")) if x)
    if names:
        bits.append(names)
    return " | ".join(bits)


def _reason(row) -> str:
    text = ap.REASONS.get(row.get("reason_code") or "", "")
    if row.get("reason"):
        text = f"{text}: {row['reason']}" if text else row["reason"]
    original = (row.get("summary") or {}).get("original_at_request")
    if row.get("original_id") and original:
        text += f" (original: {ap.label_for(row['original_type'], original)})"
    return text


def build(day: date) -> Dict[str, Any]:
    start, end = window(day)
    with ap.tx() as cur:
        cur.execute("""SELECT * FROM approval_requests WHERE decided_at >= %s AND decided_at < %s
                        ORDER BY decided_at""", (start, end))
        decided = cur.fetchall()
        cur.execute("""SELECT * FROM approval_requests WHERE created_at >= %s AND created_at < %s""", (start, end))
        created = cur.fetchall()
        cur.execute("""SELECT * FROM approval_requests WHERE created_at < %s
                          AND (status = 'pending' OR decided_at >= %s) ORDER BY created_at""", (end, end))
        waiting = cur.fetchall()
        cur.execute("""SELECT n.*, r.kind, r.record_type, r.summary FROM request_notes n
                         JOIN approval_requests r ON r.id = n.request_id
                        WHERE n.created_at >= %s AND n.created_at < %s ORDER BY n.created_at""", (start, end))
        notes = cur.fetchall()
        out = {
            "day": day.isoformat(),
            "active": bool(decided or created),
            "decided": [{"id": r["id"], "what": _what(r), "kind": ap.KIND_LABELS[r["kind"]], "requester": _who(cur, r["requester_id"]),
                         "status": STATUS_WORDS.get(r["status"], r["status"]), "raw_status": r["status"],
                         "by": _who(cur, r["decided_by"]) if r["status"] != "withdrawn" else _who(cur, r["requester_id"]),
                         "when": ap.fmt_when(r["decided_at"]), "note": r.get("decision_note") or r.get("failure") or "",
                         "reason": _reason(r)} for r in decided],
            "created_count": len(created),
            "waiting": [{"id": r["id"], "what": _what(r), "kind": ap.KIND_LABELS[r["kind"]], "requester": _who(cur, r["requester_id"]),
                         "asked": ap.fmt_when(r["created_at"]), "reason": _reason(r)} for r in waiting],
            "notes": [{"request": _label(n), "author": _who(cur, n["author_id"]), "when": ap.fmt_when(n["created_at"]),
                       "body": n["body"]} for n in notes],
        }
    approved = sum(1 for d in out["decided"] if d["raw_status"] in ("approved", "used", "expired"))
    rejected = sum(1 for d in out["decided"] if d["raw_status"] == "rejected")
    failed = sum(1 for d in out["decided"] if d["raw_status"] == "failed")
    withdrawn = sum(1 for d in out["decided"] if d["raw_status"] == "withdrawn")
    parts = [f"{approved} approved", f"{rejected} rejected"] + ([f"{failed} failed"] if failed else []) \
        + ([f"{withdrawn} withdrawn"] if withdrawn else [])
    out["text"] = "\n".join([
        f"*Approvals - {ap.fmt_day(day)}* (till 9 pm)",
        f"New: {len(created)} | Decided: {len(out['decided'])} ({', '.join(parts)})",
        f"Still waiting: {len(out['waiting'])} - details in the PDF",
    ])
    return out


# ---- PDF ---------------------------------------------------------------------

_LATIN = re.compile(r"[^\x00-\xff]")


def pdf_text(value: Optional[str]) -> str:
    """Helvetica has no Devanagari / emoji: say so instead of printing boxes."""
    text = (value or "").replace("₹", "Rs.").replace("→", "->").replace("—", "-").replace("–", "-")
    text = text.replace("‘", "'").replace("’", "'").replace("“", '"').replace("”", '"')
    if not _LATIN.search(text):
        return text
    letters = [c for c in text if not c.isspace()]
    foreign = sum(1 for c in letters if _LATIN.match(c))
    if letters and foreign / len(letters) > 0.5:
        return "(written in Hindi - open the request to read it)"
    return _LATIN.sub("", text).strip() + " [Hindi]"


def render_pdf(data: Dict[str, Any]) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from xml.sax.saxutils import escape

    styles = getSampleStyleSheet()
    body = ParagraphStyle("b", parent=styles["Normal"], fontName="Helvetica", fontSize=8.5, leading=11, alignment=TA_LEFT)
    small = ParagraphStyle("s", parent=body, fontSize=7.5, leading=9.5, textColor=colors.HexColor("#555555"))
    head = ParagraphStyle("h", parent=body, fontName="Helvetica-Bold", fontSize=8.5, textColor=colors.white)
    h1 = ParagraphStyle("h1", parent=styles["Title"], fontName="Helvetica-Bold", fontSize=15, leading=18, spaceAfter=2)
    h2 = ParagraphStyle("h2", parent=styles["Heading2"], fontName="Helvetica-Bold", fontSize=11.5, spaceBefore=10, spaceAfter=4)

    def P(text, style=body):
        return Paragraph(escape(pdf_text(text)).replace("\n", "<br/>"), style)

    def table(header, rows, widths):
        t = Table([[Paragraph(escape(h), head) for h in header]] + rows, colWidths=widths, repeatRows=1)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1f2937")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f3f4f6")]),
            ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor("#d1d5db")),
            ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]))
        return t

    day = date.fromisoformat(data["day"])
    start, end = window(day)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=12 * mm, rightMargin=12 * mm, topMargin=12 * mm, bottomMargin=12 * mm,
                            title=f"{FIRM} approvals {data['day']}", author=FIRM)
    W = A4[0] - 24 * mm
    story = [Paragraph(escape(f"{FIRM} - Approvals summary"), h1),
             P(f"{ap.fmt_day(day)}  ·  from {ap.fmt_when(start)} to {ap.fmt_when(end)}".replace("·", "|"), small),
             Spacer(1, 4),
             P(f"New requests: {data['created_count']}    Decided: {len(data['decided'])}    Still waiting: {len(data['waiting'])}")]

    story.append(Paragraph("Decided", h2))
    if data["decided"]:
        rows = [[P(d["what"]), P(d["kind"]), P(d["requester"]), P(f"{d['status']}\n{d['by']}, {d['when']}"),
                 P((d["reason"] + ("\n" if d["reason"] and d["note"] else "") + (f"Note: {d['note']}" if d["note"] else "")) or "-")]
                for d in data["decided"]]
        story.append(table(["Entry", "Request", "Asked by", "Decision", "Reason / note"], rows,
                           [W * 0.30, W * 0.13, W * 0.13, W * 0.18, W * 0.26]))
    else:
        story.append(P("Nothing decided."))

    story.append(Paragraph("Still waiting at 9 pm", h2))
    if data["waiting"]:
        rows = [[P(w["what"]), P(w["kind"]), P(w["requester"]), P(w["asked"]), P(w["reason"] or "-")] for w in data["waiting"]]
        story.append(table(["Entry", "Request", "Asked by", "Asked", "Reason"], rows,
                           [W * 0.32, W * 0.14, W * 0.14, W * 0.14, W * 0.26]))
    else:
        story.append(P("Nothing waiting."))

    if data["notes"]:
        story.append(Paragraph("Notes", h2))
        rows = [[P(n["request"]), P(f"{n['author']}\n{n['when']}"), P(n["body"])] for n in data["notes"]]
        story.append(table(["Request", "Written by", "Note"], rows, [W * 0.22, W * 0.20, W * 0.58]))

    doc.build(story)
    return buf.getvalue()


def queue_summary(day: Optional[date] = None, force_partial: bool = False) -> str:
    """Queue the summary for the group (once per day + group). Returns what happened."""
    day = day or ap.now_ist().date()
    if not force_partial and not window_closed(day):
        return "window still open"
    with ap.tx() as cur:
        cfg = ap.settings(cur)
    group = cfg.get("notify_group")
    if not (cfg.get("notify_enabled") and cfg.get("summary_pdf") and group):
        return "switched off"
    data = build(day)
    if not data["active"]:
        return "no activity"
    with ap.tx() as cur:
        cur.execute("SELECT 1 FROM notification_outbox WHERE dedupe_key = %s", (f"summary:{day.isoformat()}:{group}",))
        if cur.fetchone():
            return "already queued"
        pdf = render_pdf(data)
        ap.enqueue(cur, "summary", group, data["text"], dedupe_key=f"summary:{day.isoformat()}:{group}",
                   media_name=f"DM-approvals-{day.isoformat()}.pdf", media=pdf)
    return "queued"


def scheduled_run() -> None:
    """APScheduler job at 21:05 IST (+ a catch-up after boot until midnight)."""
    try:
        now = ap.now_ist()
        if now.time() < time(21, 0):
            return
        print("approvals summary:", queue_summary(now.date()))
    except Exception as e:  # never take the app down
        print("approvals summary failed:", e)


if __name__ == "__main__":
    d = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else ap.now_ist().date()
    data = build(d)
    print(data["text"])
    if "--pdf" in sys.argv:
        path = sys.argv[sys.argv.index("--pdf") + 1]
        with open(path, "wb") as fh:
            fh.write(render_pdf(data))
        print("wrote", path)
