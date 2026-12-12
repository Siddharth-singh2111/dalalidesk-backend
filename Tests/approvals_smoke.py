"""
Smoke test for DM approvals against a LOCAL copy of the DM database.

    BASE=http://127.0.0.1:5058 DB=dm_approvals .venv/bin/python Tests/approvals_smoke.py

Needs local passwords "test1234" for rajesh (approver), ayush (admin, not an approver)
and suraksha (staff). It changes the local database (deletes / creates entries).
NEVER point it at production.
"""
import json
import os
import subprocess
import sys

import requests

BASE = os.getenv("BASE", "http://127.0.0.1:5058")
DB = os.getenv("DB", "dm_approvals")
assert "168.144" not in BASE and DB != "postgres", "never run this against production"

failures = []


def check(cond, what, extra=None):
    print(("ok   " if cond else "FAIL ") + what + ("" if cond or extra is None else f"  -> {extra}"))
    if not cond:
        failures.append(what)


def sql(q):
    return subprocess.run(["psql", "-d", DB, "-Atc", q], capture_output=True, text=True, check=True).stdout.strip()


def login(user):
    r = requests.post(f"{BASE}/api/login", json={"username": user, "password": "test1234"}, timeout=30)
    r.raise_for_status()
    body = r.json()
    token = body.get("access_token") or body.get("token") or (body.get("data") or {}).get("access_token")
    s = requests.Session()
    s.headers["Authorization"] = f"Bearer {token}"
    return s


def J(r):
    try:
        return r.json()
    except Exception:
        return {"_text": r.text[:300]}


rajesh, ayush, staff = login("rajesh"), login("ayush"), login("suraksha")

# settings: turn WhatsApp on with a fake group so outbox rows are written
r = rajesh.put(f"{BASE}/api/approvals/settings", json={"notify_group": "120363432026218830@g.us", "notify_enabled": True,
                                                       "frontend_base_url": "https://dm.example.com"})
check(r.status_code == 200 and J(r)["notify_enabled"] is True, "approver saves settings", J(r))
r = staff.put(f"{BASE}/api/approvals/settings", json={"notify_enabled": False})
check(r.status_code == 403, "staff cannot change settings", r.status_code)
sql("UPDATE users SET whatsapp = '919999999999' WHERE username = 'suraksha'")

r = staff.get(f"{BASE}/api/approvals/rules")
check(J(r).get("is_staff") is True and J(r).get("can_approve") is False, "rules for staff", J(r))
r = rajesh.get(f"{BASE}/api/approvals/rules")
check(J(r).get("is_staff") is False and J(r).get("can_approve") is True, "rules for approver", J(r))

# ---- access ----------------------------------------------------------------
old_bill = int(sql("""select r.id from register_entry r where r.status='N' and r.created_at < now()-interval '5 days'
                      and not exists(select 1 from memo_bills mb where mb.bill_id=r.id)
                      and exists (select 1 from register_entry o where o.id<>r.id and o.supplier_id=r.supplier_id and o.party_id=r.party_id)
                      order by r.id desc limit 1"""))
fresh_bill = int(sql("select id from register_entry where status='N' order by id desc limit 1"))
sql(f"update register_entry set created_at = now() where id = {fresh_bill}")  # the copy ages; make one bill "just entered"
old_memo = int(sql("""select id from memo_entry where created_at < now()-interval '5 days'
                      and not exists (select 1 from dalali_bills b where b.memo_id=memo_entry.id) order by id desc limit 1"""))
r = staff.get(f"{BASE}/api/approvals/access", params={"record_type": "register_entry", "record_id": old_bill})
check(J(r).get("edit") == "locked" and J(r).get("delete") == "request", "staff: old bill locked + request", J(r))
r = staff.get(f"{BASE}/api/approvals/access", params={"record_type": "register_entry", "record_id": fresh_bill})
check(J(r).get("edit") == "direct" and J(r).get("delete") == "direct", "staff: fresh bill direct", J(r))
r = ayush.get(f"{BASE}/api/approvals/access", params={"record_type": "register_entry", "record_id": old_bill})
check(J(r).get("edit") == "direct" and J(r).get("delete") == "direct", "admin: old bill direct", J(r))

# ---- edit lock + unlock ----------------------------------------------------
bill = requests.get  # noqa
# (not /api/get_by_id/register_entry: DM's get_from_id has no WHERE for bills and returns the first row)
bill_row = json.loads(sql(f"""select row_to_json(x) from (select id, supplier_id, party_id, to_char(register_date, 'YYYY-MM-DD') as register_date,
    amount, partial_amount, gr_amount, bill_number, status, deduction from register_entry where id={old_bill}) x"""))
r = staff.post(f"{BASE}/api/update/register_entry", json=bill_row)
check(r.status_code == 403 and J(r).get("code") == "EDIT_LOCKED", "staff edit of old bill refused", (r.status_code, J(r)))
r = staff.post(f"{BASE}/api/memo/{old_memo}/preview", json={})
check(r.status_code == 403 and J(r).get("code") == "EDIT_LOCKED", "staff memo edit preview refused", (r.status_code, J(r)))

r = staff.post(f"{BASE}/api/approvals/unlock", json={"record_type": "register_entry", "record_id": old_bill, "reason": ""})
check(r.status_code == 400, "unlock needs a reason", r.status_code)
r = staff.post(f"{BASE}/api/approvals/unlock", json={"record_type": "register_entry", "record_id": old_bill,
                                                     "reason": "Wrong amount typed"})
check(r.status_code == 201 and J(r)["status"] == "pending" and J(r)["label"].startswith("Bill No."), "unlock requested", J(r))
unlock_id = J(r)["id"]
r = staff.post(f"{BASE}/api/approvals/unlock", json={"record_type": "register_entry", "record_id": old_bill, "reason": "again"})
check(r.status_code == 409 and J(r)["code"] == "ALREADY_PENDING", "second unlock refused", J(r))
outbox = sql(f"select count(*) from notification_outbox where request_id={unlock_id} and kind='new_request' "
             f"and recipient='120363432026218830@g.us' and body like '%/approvals/{unlock_id}%'")
check(outbox == "1", "group alert queued with link", outbox)
r = ayush.post(f"{BASE}/api/approvals/{unlock_id}/approve", json={})
check(r.status_code == 403, "non-approver admin cannot approve", r.status_code)
r = staff.post(f"{BASE}/api/approvals/{unlock_id}/approve", json={})
check(r.status_code == 403, "staff cannot approve", r.status_code)
r = rajesh.get(f"{BASE}/api/approvals/{unlock_id}")
check(r.status_code == 200 and J(r).get("record") and J(r)["can_decide"], "approver reads detail with record", J(r))
r = rajesh.post(f"{BASE}/api/approvals/{unlock_id}/approve", json={"note": "ok"})
check(J(r).get("status") == "approved" and J(r).get("expires_at"), "unlock approved", J(r))
r = rajesh.post(f"{BASE}/api/approvals/{unlock_id}/approve", json={})
check(r.status_code == 409 and J(r)["code"] == "ALREADY_DECIDED", "double approve refused", J(r))
check(sql(f"select status from notification_outbox where request_id={unlock_id} and kind='new_request'") == "cancelled",
      "pending group alert cancelled on decision")
check(sql(f"select count(*) from notification_outbox where request_id={unlock_id} and kind='decision' and recipient='919999999999'") == "1",
      "requester WhatsApp queued")
# office number: every later decision goes there, naming the requester
r = rajesh.put(f"{BASE}/api/approvals/settings", json={"decision_whatsapp": "95321 51391"})
check(J(r).get("decision_whatsapp") == "919532151391", "office decision number saved", J(r))
r = staff.get(f"{BASE}/api/notifications")
check(J(r).get("unread", 0) >= 1 and "unlock approved" in J(r)["items"][0]["title"] and J(r)["items"][0]["outcome"] == "approved", "requester in-app notification", J(r))
r = staff.get(f"{BASE}/api/approvals/access", params={"record_type": "register_entry", "record_id": old_bill})
check(J(r).get("edit") == "unlocked", "access now unlocked", J(r))
r = staff.get(f"{BASE}/api/approvals/unlocked")
check(len(J(r)) == 1, "unlocked list", J(r))
r = staff.post(f"{BASE}/api/update/register_entry", json=bill_row)
check(r.status_code == 200 and J(r).get("status") != "error", "unlocked save goes through", (r.status_code, J(r)))
r = staff.get(f"{BASE}/api/approvals/access", params={"record_type": "register_entry", "record_id": old_bill})
check(J(r).get("edit") == "locked", "one save used the unlock", J(r))
r = staff.post(f"{BASE}/api/update/register_entry", json=dict(bill_row, register_date="2024-05-01"))
check(r.status_code in (403, 409), "locked again after one save", r.status_code)

# ---- deletion request -------------------------------------------------------
r = staff.post(f"{BASE}/api/delete/register_entry", json=bill_row)
check(r.status_code == 403 and J(r).get("code") == "LATE_DELETE_NEEDS_REQUEST", "staff delete of old bill refused", J(r))
r = staff.get(f"{BASE}/api/approvals/original-candidates", params={"record_type": "register_entry", "record_id": old_bill})
cands = J(r)
check(isinstance(cands, list) and cands and all(c["record_id"] != old_bill for c in cands), "original candidates", cands)
r = staff.post(f"{BASE}/api/approvals/delete", json={"record_type": "register_entry", "record_id": old_bill, "reason_code": "double_entry"})
check(r.status_code == 400 and J(r)["code"] == "ORIGINAL_REQUIRED", "double entry needs original", J(r))
orig = cands[0]["record_id"]
r = staff.post(f"{BASE}/api/approvals/delete", json={"record_type": "register_entry", "record_id": old_bill, "reason_code": "double_entry",
                                                     "original_type": "register_entry", "original_id": orig})
check(r.status_code == 201 and J(r)["original"]["label"].startswith("Bill No."), "deletion requested", J(r))
del_id = J(r)["id"]
r = staff.post(f"{BASE}/api/approvals/{del_id}/notes", json={"body": "Typed twice by mistake"})
check(r.status_code == 201 and J(r)["mine"], "requester adds a note", J(r))
note_id = J(r)["id"]
r = rajesh.patch(f"{BASE}/api/approvals/notes/{note_id}", json={"body": "x"})
check(r.status_code == 403 and J(r)["code"] == "NOT_YOUR_NOTE", "only author edits a note", J(r))
r = rajesh.post(f"{BASE}/api/approvals/{del_id}/notes", json={"body": "Checked the register"})
check(r.status_code == 201, "approver adds a note", J(r))
r = rajesh.get(f"{BASE}/api/approvals", params={"status": "pending"})
check(any(i["id"] == del_id and i["notes_count"] == 2 for i in J(r)["items"]), "pending list shows notes count", J(r))
r = rajesh.get(f"{BASE}/api/approvals/{del_id}")
check(J(r)["original"]["number"] and J(r)["original"]["label"].startswith("Bill No.") and isinstance(J(r)["original"]["differences"], list)
      and J(r)["record"]["supplier_name"], "detail: flat record + original", J(r).get("original"))
r = rajesh.post(f"{BASE}/api/approvals/{del_id}/reject", json={})
check(r.status_code == 400 and J(r)["code"] == "NOTE_REQUIRED", "reject needs a note", J(r))
r = rajesh.post(f"{BASE}/api/approvals/{del_id}/approve", json={})
check(J(r).get("status") == "approved" and J(r)["result"]["trash_id"], "deletion approved", J(r))
check(sql(f"select count(*) from notification_outbox where request_id={del_id} and kind='decision' and recipient='919532151391' and body like '*Suraksha Paswan — %'") == "1",
      "decision went to the office number, naming the requester")
check(sql(f"select count(*) from register_entry where id={old_bill}") == "0", "bill really deleted")
trash_id = J(r)["result"]["trash_id"]
r = rajesh.get(f"{BASE}/api/trash/{trash_id}")
check(J(r).get("snapshot", {}).get("id") == old_bill and J(r)["snapshot"].get("supplier_name") and J(r).get("requested_by"), "trash keeps the copy", J(r))
r = staff.get(f"{BASE}/api/trash")
check(r.status_code == 403, "staff cannot open trash", r.status_code)
# the kept original is now protected
r = rajesh.get(f"{BASE}/api/approvals/access", params={"record_type": "register_entry", "record_id": orig})
check(r.status_code == 200, "original still there")

# ---- previous-year entry ---------------------------------------------------
sup, par = sql("select supplier_id||' '||party_id from register_entry order by id desc limit 1").split()
payload = {"supplier_id": int(sup), "party_id": int(par), "register_date": "2025-01-10", "amount": 12345, "bill_number": 987654,
           "gr_amount": 0, "deduction": 0, "status": "N", "partial_amount": 0}
r = staff.post(f"{BASE}/api/add/register_entry", json=payload)
check(r.status_code == 409 and J(r)["code"] == "NEEDS_APPROVAL_PREVIOUS_FY", "staff previous-year bill goes to approval", J(r))
check(sql("select count(*) from register_entry where bill_number=987654") == "0", "nothing saved yet")
r = staff.post(f"{BASE}/api/approvals/entry", json={"record_type": "register_entry", "payload": dict(payload, register_date="2026-12-01")})
check(r.status_code == 409 and J(r)["code"] == "NOT_PREVIOUS_FY", "current-year entry not accepted as request", J(r))
r = staff.post(f"{BASE}/api/approvals/entry", json={"record_type": "register_entry", "payload": payload})
check(r.status_code == 201 and J(r)["summary"]["number"] == "987654" and J(r)["summary"]["supplier"], "entry request sent", J(r))
entry_id = J(r)["id"]
r = rajesh.post(f"{BASE}/api/approvals/{entry_id}/approve", json={})
check(J(r).get("status") == "approved" and J(r)["result"]["record_id"], "entry approved + saved", J(r))
row = sql("select created_by||' '||register_date::date from register_entry where bill_number=987654")
check(row == sql("select id from users where username='suraksha'") + " 2025-01-10", "saved as the staff member, date kept", row)
r = ayush.post(f"{BASE}/api/add/register_entry", json=dict(payload, bill_number=987655))
check(r.status_code == 200 and J(r).get("status") == "okay", "admin saves previous-year bill directly", J(r))

# ---- bulk + withdraw -------------------------------------------------------
old2 = sql("""select string_agg(id::text, ' ') from (select r.id from register_entry r where r.status='N' and r.created_at < now()-interval '5 days'
              and not exists(select 1 from memo_bills mb where mb.bill_id=r.id) order by r.id desc limit 3) x""").split()
ids = []
for rid in old2:
    r = staff.post(f"{BASE}/api/approvals/unlock", json={"record_type": "register_entry", "record_id": int(rid), "reason": "fix"})
    if r.status_code == 201:
        ids.append(J(r)["id"])
check(len(ids) >= 2, "made unlocks for bulk", ids)
r = staff.post(f"{BASE}/api/approvals/{ids[-1]}/withdraw")
check(J(r).get("status") == "withdrawn", "requester withdraws", J(r))
r = rajesh.post(f"{BASE}/api/approvals/bulk", json={"action": "reject", "ids": ids, "note": "not needed"})
res = J(r)["results"]
check(res[0]["ok"] and not res[-1]["ok"] and res[-1]["code"] == "ALREADY_DECIDED", "bulk reject skips decided", res)
r = staff.get(f"{BASE}/api/approvals", params={"status": "decided"})
check(r.status_code == 200 and all(i["requester"] for i in J(r)["items"]), "staff sees own decided", J(r).get("total"))
r = rajesh.get(f"{BASE}/api/approvals/counts")
check("pending" in J(r), "counts", J(r))

# ---- users.whatsapp --------------------------------------------------------
uid = sql("select id from users where username='deepti'")
r = ayush.put(f"{BASE}/api/users/{uid}", json={"whatsapp": "98765 43210"})
check(r.status_code == 200 and J(r)["user"]["whatsapp"] == "919876543210", "whatsapp saved with 91", J(r))
r = ayush.put(f"{BASE}/api/users/{uid}", json={"whatsapp": "12"})
check(r.status_code == 400, "bad whatsapp refused", r.status_code)

print()
print("FAILED:" if failures else "ALL PASSED", *failures, sep="\n  ")
sys.exit(1 if failures else 0)
