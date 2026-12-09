#!/usr/bin/env python3
"""
DM approvals — the WhatsApp outbox as seen from the sender.

DM's droplet has no WhatsApp of its own. Messages are sent by the assistant's
OpenClaw on the Holani & Co (plane) droplet, which pulls them from here over
SSH with a key that is pinned to this script (authorized_keys forced command):

    command="/root/dalalidesk-backend-v2/venv/bin/python /root/dalalidesk-backend-v2/production/approvals_outbox.py ssh",
    from="139.59.83.206",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty ssh-ed25519 AAAA... dm-outbox

So that key can only run:   ping | claim [N] | sent <id> | failed <id> <retry|final> <error text>

* claim N  -> marks up to N due rows 'sending' and prints ONE JSON line per row:
              {"id", "recipient", "target", "body", "media_name", "media_b64"}
              (target = "+<digits>" for a number, the group JID as is). Rows stuck in
              'sending' for 10 min become 'failed' first (may have been delivered: no retry).
* sent id  -> 'sent'
* failed id retry|final error -> retry after 1/5/15/60/60 min (6 tries), else 'failed'.

Local use (no ssh):  approvals_outbox.py status
"""
import base64
import json
import os
import re
import sys

import psycopg2
from psycopg2.extras import RealDictCursor

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
RETRY_MINUTES = [1, 5, 15, 60, 60]
MAX_TRIES = 6
JID = re.compile(r"[0-9]{5,24}(-[0-9]{5,24})?@g\.us")
NUMBER = re.compile(r"[0-9]{8,15}")


def _env():
    path = os.path.join(ROOT, ".env")
    values = {}
    if os.path.exists(path):
        for line in open(path):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip().strip('"').strip("'")
    return {k: os.getenv(k) or values.get(k) for k in ("DB_NAME", "DB_USER", "DB_PASSWORD", "DB_HOST", "DB_PORT")}


def connect():
    e = _env()
    return psycopg2.connect(dbname=e["DB_NAME"], user=e["DB_USER"], password=e["DB_PASSWORD"],
                            host=e["DB_HOST"] or "localhost", port=e["DB_PORT"] or 5432)


def target_for(recipient: str):
    if JID.fullmatch(recipient or ""):
        return recipient
    if NUMBER.fullmatch(recipient or ""):
        return "+" + recipient
    return None


def claim(limit: int) -> int:
    limit = max(1, min(int(limit), 20))
    conn = connect()
    try:
        with conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""UPDATE notification_outbox SET status = 'failed',
                                  last_error = 'no answer from the sender for 10 minutes — may have been delivered; not retried'
                            WHERE status = 'sending' AND claimed_at < now() - interval '10 minutes'""")
            cur.execute("""UPDATE notification_outbox SET status = 'sending', claimed_at = now(), attempts = attempts + 1
                            WHERE id IN (SELECT id FROM notification_outbox WHERE status = 'pending' AND next_try_at <= now()
                                          ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED)
                        RETURNING id, recipient, body, media_name, media""", (limit,))
            rows = cur.fetchall()
            for r in rows:
                target = target_for(r["recipient"])
                if target is None:
                    cur.execute("UPDATE notification_outbox SET status = 'failed', last_error = 'bad recipient' WHERE id = %s",
                                (r["id"],))
                    continue
                out = {"id": r["id"], "recipient": r["recipient"], "target": target, "body": r["body"],
                       "media_name": r["media_name"],
                       "media_b64": base64.b64encode(bytes(r["media"])).decode() if r["media"] is not None else None}
                print(json.dumps(out))
        return 0
    finally:
        conn.close()


def mark_sent(row_id: int) -> int:
    conn = connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute("""UPDATE notification_outbox SET status = 'sent', sent_at = now(), last_error = NULL, media = NULL
                            WHERE id = %s AND status = 'sending'""", (row_id,))
            print(json.dumps({"id": row_id, "updated": cur.rowcount}))
        return 0
    finally:
        conn.close()


def mark_failed(row_id: int, mode: str, error: str) -> int:
    error = (error or "send failed")[:500]
    conn = connect()
    try:
        with conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT attempts FROM notification_outbox WHERE id = %s AND status = 'sending' FOR UPDATE", (row_id,))
            row = cur.fetchone()
            if row is None:
                print(json.dumps({"id": row_id, "updated": 0}))
                return 0
            tries = int(row["attempts"])
            if mode == "retry" and tries < MAX_TRIES:
                wait = RETRY_MINUTES[min(tries - 1, len(RETRY_MINUTES) - 1)]
                cur.execute("""UPDATE notification_outbox SET status = 'pending', last_error = %s,
                                      next_try_at = now() + make_interval(mins => %s) WHERE id = %s""", (error, wait, row_id))
            else:
                cur.execute("UPDATE notification_outbox SET status = 'failed', last_error = %s WHERE id = %s", (error, row_id))
            print(json.dumps({"id": row_id, "updated": cur.rowcount}))
        return 0
    finally:
        conn.close()


def status() -> int:
    conn = connect()
    try:
        with conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""SELECT status, count(*) AS n, max(created_at) AS latest FROM notification_outbox GROUP BY 1 ORDER BY 1""")
            for r in cur.fetchall():
                print(f"{r['status']:10} {r['n']:5}  latest {r['latest']}")
            cur.execute("""SELECT id, kind, recipient, last_error, created_at FROM notification_outbox
                            WHERE status = 'failed' AND created_at > now() - interval '7 days' ORDER BY id DESC LIMIT 10""")
            rows = cur.fetchall()
            if rows:
                print("ATTENTION — failed in the last 7 days:")
                for r in rows:
                    print(f"  #{r['id']} {r['kind']} -> {r['recipient']}: {r['last_error']}")
        return 0
    finally:
        conn.close()


def run(argv) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    cmd = argv[0]
    if cmd == "claim" and len(argv) <= 2:
        return claim(int(argv[1]) if len(argv) == 2 and argv[1].isdigit() else 5)
    if cmd == "sent" and len(argv) == 2 and argv[1].isdigit():
        return mark_sent(int(argv[1]))
    if cmd == "failed" and len(argv) >= 3 and argv[1].isdigit() and argv[2] in ("retry", "final"):
        return mark_failed(int(argv[1]), argv[2], " ".join(argv[3:]))
    if cmd == "ping" and len(argv) == 1:
        conn = connect()
        conn.close()
        print("ok")
        return 0
    if cmd == "status" and len(argv) == 1:
        return status()
    print("refused", file=sys.stderr)
    return 2


def main() -> int:
    if len(sys.argv) == 2 and sys.argv[1] == "ssh":
        # Forced-command mode: the only input is SSH_ORIGINAL_COMMAND, split on whitespace (no shell).
        original = os.getenv("SSH_ORIGINAL_COMMAND", "")
        if len(original) > 800 or not re.fullmatch(r"[A-Za-z0-9 _.,:;'()\-/+@#%=?!]*", original):
            print("refused", file=sys.stderr)
            return 2
        args = original.split()
        if not args or args[0] not in ("claim", "sent", "failed", "ping"):
            print("refused", file=sys.stderr)
            return 2
        return run(args)
    return run(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
