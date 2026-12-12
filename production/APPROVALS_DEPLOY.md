# Deploying DM approvals (Dec 2026)

What it is: docs/APPROVALS_API.md. Three machines take part:

| where | what |
|---|---|
| DM droplet `168.144.24.110` (`/root/dalalidesk-backend-v2`) | backend + DB (requests, outbox) + `production/approvals_outbox.py` |
| Holani & Co / plane droplet `139.59.83.206` | the assistant's OpenClaw (+91 82877 21745, member of the "DM Agency approval group") + `dm-approvals-notify.timer`, which pulls the outbox over SSH every minute and sends |
| Vercel `dm-agency-frontend` | the screens (auto-deploys from `main`) |

Group JID: `120363432026218830@g.us`. Approvers: dhruv, rajesh, priyanka (env `APPROVERS`, default = `DALALI_APPROVERS`).

## 1. DM droplet — database + backend
```bash
ssh root@168.144.24.110
cd /root/dalalidesk-backend-v2 && set -a && . ./.env && set +a
PGPASSWORD="$DB_PASSWORD" pg_dump -h localhost -U "$DB_USER" -d "$DB_NAME" -Fc > /root/backups/dm-before-approvals-$(date +%Y%m%d-%H%M%S).dump
PGPASSWORD="$DB_PASSWORD" psql -h localhost -U "$DB_USER" -d "$DB_NAME" -v ON_ERROR_STOP=1 -f migrations/2026_12_approvals.sql   # after the merge, or from the PR branch
git fetch origin && git merge --ff-only origin/main
systemctl restart dalalidesk-backend && sleep 3 && systemctl is-active dalalidesk-backend
curl -s -o /dev/null -w '%{http_code}\n' localhost:5050/api/approvals/rules   # 401 = route is there
```
The migration only adds tables/columns (idempotent). WhatsApp stays OFF (`notify_enabled=false`) until step 4.

## 2. SSH link plane -> DM (key pinned to the outbox script)
```bash
# on plane (root)
ssh-keygen -t ed25519 -N '' -C dm-outbox -f /root/.ssh/dm_outbox_ed25519
ssh-keyscan -t ed25519 168.144.24.110 >> /root/.ssh/known_hosts
cat /root/.ssh/dm_outbox_ed25519.pub
# on DM (root): append ONE line to /root/.ssh/authorized_keys
command="/root/dalalidesk-backend-v2/venv/bin/python /root/dalalidesk-backend-v2/production/approvals_outbox.py ssh",from="139.59.83.206",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty <the .pub line>
```
That key can only run `ping | claim N | sent ID | failed ID retry|final TEXT` (the script refuses anything else).

## 3. Plane — the sender
```bash
install -d -m 0755 -o root -g root /usr/local/lib/dm-approvals-notify
install -m 0755 -o root -g root dm_notify_deliver.py /usr/local/lib/dm-approvals-notify/
install -m 0644 dm-approvals-notify.service dm-approvals-notify.timer /etc/systemd/system/
/usr/bin/python3 -I /usr/local/lib/dm-approvals-notify/dm_notify_deliver.py --dry-run    # "ssh exit 0 ok"
systemctl daemon-reload && systemctl enable --now dm-approvals-notify.timer
```
Group messages need no OpenClaw change (group JIDs skip `allowFrom`).

## 4. Switch on (as Rajesh/Dhruv/Priyanka or an admin, or SQL)
```sql
UPDATE app_settings SET value = '120363432026218830@g.us' WHERE key = 'notify_group';
UPDATE app_settings SET value = 'https://dm-agency-frontend.vercel.app' WHERE key = 'frontend_base_url';
UPDATE app_settings SET value = 'true' WHERE key = 'notify_enabled';
```
Check: `production/approvals_outbox.py status` on DM; `journalctl -u dm-approvals-notify -n 20` on plane.

## 5. Private WhatsApp to staff (decisions)
Set each staff member's number in Users & access (or `users.whatsapp`). OpenClaw only DMs numbers in
`channels.whatsapp.allowFrom`, and that list ALSO lets them message the assistant. Same as GHT's
`ght-updates`: back up `/root/.openclaw/openclaw.json`, add the numbers to `allowFrom`, add a locked-down
agent `dm-updates` (one reply: "This number only sends DM Agency updates — replies here are not read.
Please contact the office."; tools allow [session_status] + the `team` agent's deny list) and one
`{channel: whatsapp, peer: direct +91…}` binding per number to it, at the FRONT of `bindings`
(`openclaw config patch`, dry-run first). Until then decisions still reach staff in the app (bell + pop-up);
their WhatsApp rows fail with an allowFrom error and are not retried.

## 6. Frontend
Merge the frontend PR into `main` of vaibhavholani/dm-agency-frontend (Vercel builds it).

## Rollback
Backend: `git reset --hard <previous sha>` on the droplet + restart (the new tables stay; harmless).
Sender: `systemctl disable --now dm-approvals-notify.timer`. WhatsApp off: `notify_enabled=false`.
DB restore only if needed: `pg_restore --clean` from the dump in /root/backups.
