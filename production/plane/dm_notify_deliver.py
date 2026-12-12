#!/usr/bin/python3 -I
"""
DM approvals WhatsApp sender — runs on the Holani & Co (plane) droplet, where the
assistant's OpenClaw (the number in the "DM Agency approval group") lives.

Every minute (dm-approvals-notify.timer) it asks DM's droplet for due messages
over SSH (key pinned to DM's production/approvals_outbox.py), sends each with
`openclaw message send`, and reports the result back. Stdlib only, no shell.

    dm_notify_deliver.py            # one round (what the timer runs)
    dm_notify_deliver.py --dry-run  # claim nothing; just check the SSH link + DM database answer
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

DM_HOST = os.getenv("DM_OUTBOX_HOST", "root@168.144.24.110")
SSH_KEY = os.getenv("DM_OUTBOX_KEY", "/root/.ssh/dm_outbox_ed25519")
OPENCLAW = os.getenv("DM_OPENCLAW", "/usr/bin/openclaw")
SEND_TIMEOUT = 90
BATCH = 10
SAFE_NAME = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.")


def ssh(*args, timeout=40):
    cmd = ["ssh", "-i", SSH_KEY, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=15",
           "-o", "StrictHostKeyChecking=yes", DM_HOST, " ".join(args)]
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)


def report(row_id, ok, mode="retry", error=""):
    if ok:
        ssh("sent", str(int(row_id)))
        return
    # keep the error text inside the forced command's allowed characters
    clean = "".join(ch if (ch.isalnum() or ch in " _.,:;'()-/+@#%=?!") else " " for ch in error)[:300]
    ssh("failed", str(int(row_id)), mode, clean or "send failed")


def send(row):
    target = row.get("target") or ""
    if not (target.endswith("@g.us") or (target.startswith("+") and target[1:].isdigit())):
        return False, "final", "bad target"
    cmd = [OPENCLAW, "message", "send", "--channel", "whatsapp", "--target", target, "-m", row["body"]]
    tmpdir = None
    try:
        if row.get("media_b64"):
            import base64
            name = "".join(ch for ch in (row.get("media_name") or "file.pdf") if ch in SAFE_NAME) or "file.pdf"
            tmpdir = tempfile.mkdtemp(prefix="dm-approvals-")
            path = os.path.join(tmpdir, name)
            with open(path, "wb") as fh:
                fh.write(base64.b64decode(row["media_b64"]))
            cmd += ["--media", path]
        env = {"HOME": "/root", "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}
        try:
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=SEND_TIMEOUT,
                                  env=env, start_new_session=True)
        except subprocess.TimeoutExpired:
            return False, "final", "openclaw did not answer in 90 s - may have been delivered; not retried"
        if proc.returncode == 0:
            return True, None, None
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        err = err[-1] if err else f"openclaw exit {proc.returncode}"
        # A number missing from channels.whatsapp.allowFrom is refused every time: don't retry.
        mode = "final" if "allowFrom" in err or "not allowed" in err.lower() else "retry"
        return False, mode, err
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)


def main():
    if "--dry-run" in sys.argv:
        proc = ssh("ping")
        print("ssh exit", proc.returncode, (proc.stdout or proc.stderr or "").strip()[:200])
        return 0 if proc.returncode == 0 else 1
    proc = ssh("claim", str(BATCH))
    if proc.returncode != 0:
        print("claim failed:", (proc.stderr or proc.stdout).strip()[:300], file=sys.stderr)
        return 1
    sent = failed = 0
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        ok, mode, err = send(row)
        report(row["id"], ok, mode or "retry", err or "")
        if ok:
            sent += 1
        else:
            failed += 1
            print(f"#{row['id']} -> {row.get('target')}: {err}", file=sys.stderr)
    if sent or failed:
        print(f"sent {sent}, failed {failed}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
