# DM approvals — API contract (Dec 2026)

Port of Global Holani Tradelink's WhatsApp approvals to DM (DalaliDesk). One table,
`approval_requests`, holds three kinds of request:

| kind | when | what approval does |
|---|---|---|
| `unlock` | Staff edit an entry more than **2 days after it was typed in** (created_at + 48 h) | opens the entry for that staff member for **24 h, one save** |
| `delete` | Staff delete an entry more than 2 days after it was typed in | deletes it (as the approver) and keeps a copy in **Trash** |
| `entry` | Staff save a memo / bill / dalali entry **dated in a previous financial year** (before 1 April of the current FY, IST). During the first 30 days of a new FY (1–30 April) the previous FY is still open | saves the entry exactly as filled, `created_by` = the staff member |

Record types: `register_entry` (bill), `memo_entry` (memo), `dalali_entry` (dalali bill). Masters are not covered.

**Who:**
- *Staff* = users whose `role` is not `admin` (today: ashishs, ashishm, deepti, suraksha, suresh). Only staff are restricted.
- *Admins* (role `admin`) save, edit and delete directly, no window.
- *Approvers* = **dhruv, rajesh, priyanka** (backend env `APPROVERS`, default = `DALALI_APPROVERS`, frontend `src/config/approvers.ts` `canApproveDalaliUser`). Only they approve / reject. Other admins can read the Approvals page but not decide.

Every new request → WhatsApp to the "DM Agency approval group" with a one-tap link `/approvals/<id>`.
Every decision → the requester gets an in-app notification (bell + pop-up) and, if `users.whatsapp` is set, a private WhatsApp.
9 pm IST → the group gets a 3-line message + PDF (decided today / still waiting / notes) on days with activity.

All responses are JSON. Errors: `{"status": "error", "code": "<CODE>", "message": "<sentence for the user>"}`.

## Refusals from the existing endpoints (staff only)

| endpoint | refusal |
|---|---|
| `POST /update/register_entry`, `PUT /api/memo/<id>`, `POST /api/memo/<id>/preview`, `POST /memo_entry/<id>/add_bills`, `PUT /api/dalali/<id>` | **403 `EDIT_LOCKED`** when the entry is older than 2 days and the user has no open unlock. Body also has `record_type`, `record_id`, `pending_request_id` (int or null). With an open unlock the save goes through and uses it up. |
| `POST /delete/register_entry`, `POST /delete/memo_entry`, `DELETE /api/memo/<id>`, `DELETE /api/dalali/<id>` | **403 `LATE_DELETE_NEEDS_REQUEST`** (older than 2 days) — offer "Request deletion". |
| `POST /add/register_entry`, `POST /add/memo_entry`, `POST /add/entry`, `POST /api/dalali/` | **409 `NEEDS_APPROVAL_PREVIOUS_FY`** when the entry date is in a closed previous FY. Body has `record_type`, `entry_date`, `fy_start`. The frontend then offers **"Send for approval"** → `POST /api/approvals/entry` with the SAME body it just tried to save. |
| staff edit that moves the date into a closed previous FY | **409 `PREVIOUS_FY_DATE`** (no request flow; just a message). |

## Endpoints — all under `/api/approvals`

### `GET /rules`
`{"is_staff": bool, "can_approve": bool, "window_hours": 48, "unlock_hours": 24, "fy_start": "2026-04-01", "previous_fy_open_until": "2026-04-30" | null, "closed_before": "2026-04-01"}`
`closed_before` = dates before this need approval for staff (null = nothing closed).

### `GET /access?record_type=memo_entry&record_id=12`
What this user may do with one entry right now:
```json
{"edit": "direct" | "locked" | "unlocked",
 "delete": "direct" | "request" | "blocked",
 "blocked_reason": "This memo is in dalali bill No. 4." | null,
 "late_at": "2026-12-11T10:00:00+05:30",        // when the 2-day window ends / ended
 "unlock": {"request_id": 9, "expires_at": "..."} | null,  // open approved unlock
 "pending": {"id": 7, "kind": "unlock"|"delete", "created_at": "..."} | null}
```
Admins always get `direct`/`direct` (or `blocked` for delete when DM's own rules refuse it).

### `POST /unlock` `{record_type, record_id, reason}` → 201 request (see shape below)
`reason` required (1–500 chars). 409 `ALREADY_PENDING` if one is waiting, 409 `NOT_LOCKED` if the entry is still editable.

### `POST /delete` `{record_type, record_id, reason_code, reason?, original_type?, original_id?}` → 201 request
`reason_code` ∈ `double_entry` | `incorrect_entry` | `mistake` | `bill_not_found` (bills only) | `other`.
`reason` (free text) required for `other`, optional otherwise. `double_entry` REQUIRES `original_type` + `original_id` (the copy that stays). 409 `ALREADY_PENDING`, 409 `BLOCKED` (with `message`), 409 `ORIGINAL_BEING_DELETED`.

### `GET /original-candidates?record_type=&record_id=&q=`
Up to 30 entries of the same type that could be the original of a double entry: same supplier (+ same party for bills/memos), same amount first, then nearest date. `q` matches number or amount. Bills may pick any bill (any supplier) when `q` is given.
`[{"record_type","record_id","number":"2207","date":"2026-11-02","amount":12345.0,"supplier":"…","party":"…","created_by":"Suraksha Paswan","created_at":"…"}]`

### `POST /entry` `{record_type, payload}` → 201 request
`payload` = the exact JSON body of the create call. The server validates the date really is in a closed FY (else 409 `NOT_PREVIOUS_FY` — just save normally).

### `GET /?status=pending|decided|all&kind=&mine=1&q=&page=1&per_page=30`
Approvers and admins see everyone's; staff see only their own (mine is implied). `q` searches number / supplier / party / requester.
`{"items": [Request…], "total": 12, "page": 1, "per_page": 30, "pending_count": 3}`

### `GET /counts` → `{"pending": 3, "mine_pending": 1}`

### `GET /<id>` → Request + `"record"` (the live entry in its detail shape, or null if gone) + `"original"` (summary of the kept copy for double entries, with `"differences": ["amount", "date"]`) + `"notes"`.

### `POST /<id>/approve` `{note?, confirm_risks?: ["ORIGINAL_GONE"]}` → Request
409 `ALREADY_DECIDED` (body includes who/when), 409 `ORIGINAL_GONE` / `IS_KEPT_ORIGINAL` (double entry; resend with `confirm_risks`). A delete or entry that DM's own code refuses → request becomes `failed` with `failure` text (200, status `failed`).
### `POST /<id>/reject` `{note}` (note required, 1–500) → Request
### `POST /<id>/withdraw` (requester, pending only) → Request
### `POST /bulk` `{action: "approve"|"reject", ids: [..], note?}`
`{"results": [{"id": 7, "ok": true, "status": "approved"} | {"id": 8, "ok": false, "code": "BOTH_SELECTED", "message": "…"}]}`
A double entry and its original in the same batch → both skipped `BOTH_SELECTED`.

### Notes
`GET /<id>/notes` → `[Note]`, `POST /<id>/notes {body}` → Note, `PATCH /notes/<note_id> {body}`, `DELETE /notes/<note_id>`.
Read/add: approvers, admins, and the requester. Edit/delete: the author only (403 `NOT_YOUR_NOTE`).
`Note = {"id","request_id","author_id","author":"Rajesh","body","created_at","edited_at"|null,"mine":bool}`

### `GET /unlocked` → my open unlocks `[{"request_id","record_type","record_id","label":"Memo No. 552","expires_at","link":"/memo-entry/552/edit"}]`

## Request shape
```json
{"id": 7, "kind": "delete", "status": "pending" | "approved" | "rejected" | "failed" | "used" | "expired" | "withdrawn",
 "record_type": "memo_entry", "record_id": 552,
 "label": "Memo No. 552",                       // never a raw id
 "summary": {"number": "552", "date": "2026-11-02", "amount": 12345.0, "supplier": "…", "party": "…",
             "created_by": "Suraksha Paswan", "created_at": "…"},
 "reason_code": "double_entry", "reason_label": "Double entry", "reason": "…",
 "original": {"record_type", "record_id", "label": "Memo No. 548"} | null,
 "requester_id": 5, "requester": "Suraksha Paswan",
 "created_at": "…", "decided_by": "Rajesh" | null, "decided_at": "…" | null, "decision_note": "…" | null,
 "failure": "…" | null, "expires_at": "…" | null, "used_at": "…" | null,
 "result": {"record_type","record_id","label","link"} | null,   // entry: the saved entry; delete: {"trash_id"}
 "link": "/approvals/7", "record_link": "/memo-entry/552" | null,
 "notes_count": 2, "latest_note": Note | null,
 "can_decide": bool, "can_withdraw": bool}
```
For `entry` requests `record_id` is null until approved and `summary` is built from the payload; `"payload"` is included in `GET /<id>`.

## Other endpoints
- `GET /api/notifications` → `{"items": [{"id","request_id","kind":"decision","title":"Memo No. 552 — unlock approved","body":"Open until 10 Dec 3:40 pm. One save.","link":"/memo-entry/552/edit","read_at":null,"created_at"}], "unread": 1}`; `POST /api/notifications/read {ids: [..]} | {all: true}`.
- `GET /api/trash?q=&record_type=&page=` → `{"items":[{"id","record_type","label","summary","deleted_by","deleted_at","request_id","reason"}],"total"}`; `GET /api/trash/<id>` → item + `"snapshot"` (the full deleted record incl. its bills / payments). View only — no restore.
- `PUT /users/<id>` and `POST /users` accept `"whatsapp"` (digits; a 10-digit number gets "91" in front; "" clears). User objects carry `whatsapp`.
- `GET/PUT /api/approvals/settings` (approvers + admin role): `{"notify_group": "1203…@g.us", "notify_enabled": true, "requester_whatsapp": true, "summary_pdf": true, "frontend_base_url": "https://…"}`.
