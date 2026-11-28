import base64
import json
import os
import shutil
import sqlite3
import sys
import time
import urllib.error
import urllib.request

import database as db_module


def _clean_repo(r):
    r = (r or "").strip()
    for p in ("https://github.com/", "http://github.com/", "github.com/"):
        if r.startswith(p):
            r = r[len(p):]
    r = r.strip("/")
    return r[:-4] if r.endswith(".git") else r


GH_TOKEN = (os.environ.get("GITHUB_TOKEN") or "").strip() or None
GH_REPO = _clean_repo(os.environ.get("GITHUB_REPO")) or None
GH_URL = f"https://api.github.com/repos/{GH_REPO}/contents/eco.db"
gh_sha = None
last_backup = None
synced = False

status = {
    "backup": "OFF (GITHUB_TOKEN / GITHUB_REPO missing: coins are NOT saved!)",
    "restore": "not tried",
    "last_save": "never",
    "last_error": "none",
}


def gh(method="GET", data=None, raw=False):
    req = urllib.request.Request(
        GH_URL,
        method=method,
        headers={
            "Authorization": f"Bearer {GH_TOKEN}",
            "User-Agent": "hakari-bot",
            "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
        },
    )
    if data is not None:
        req.data = json.dumps(data).encode()
    with urllib.request.urlopen(req, timeout=30) as r:
        body = r.read()
        return body if raw else json.loads(body)


def repo_ok():
    req = urllib.request.Request(
        f"https://api.github.com/repos/{GH_REPO}",
        headers={"Authorization": f"Bearer {GH_TOKEN}", "User-Agent": "hakari-bot"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30):
            return True
    except Exception:
        return False


def restore_db():
    global synced
    if not (GH_TOKEN and GH_REPO):
        print("!! BACKUP IS OFF: set GITHUB_TOKEN and GITHUB_REPO or coins reset on every restart !!")
        return
    status["backup"] = f"ON ({GH_REPO})"
    for f in (db_module.DB_PATH, db_module.DB_PATH + ".bak"):
        if os.path.exists(f):
            os.remove(f)
    try:
        with open(db_module.DB_PATH, "wb") as f:
            f.write(gh(raw=True))
        synced = True
        status["restore"] = "restored coins from backup"
        print("Restored coins from GitHub backup.")
    except urllib.error.HTTPError as e:
        if os.path.exists(db_module.DB_PATH):
            os.remove(db_module.DB_PATH)
        if e.code == 404 and repo_ok():
            synced = True
            if os.path.exists(db_module.SEED_PATH):
                shutil.copyfile(db_module.SEED_PATH, db_module.DB_PATH)
                status["restore"] = "no backup yet: started from the eco.db snapshot in the code repo"
                print("No backup yet: seeded from the eco.db snapshot.")
            else:
                status["restore"] = "no backup yet (first run), starting fresh"
                print("No backup yet (first run), starting fresh.")
        else:
            sys.exit(
                f"!! Could not read the coin backup (HTTP {e.code}) for GITHUB_REPO='{GH_REPO}'. "
                f"Refusing to start so coins are not overwritten."
            )
    except Exception as e:
        sys.exit(f"!! Could not read the coin backup ({e!r}). Refusing to start so coins are not overwritten.")


def backup_db(force=False):
    global gh_sha, last_backup
    if not (GH_TOKEN and GH_REPO) or not synced or db_module.db is None:
        return
    try:
        tmp_path = db_module.DB_PATH + ".bak"
        with db_module.lock:
            dst = sqlite3.connect(tmp_path)
            db_module.db.backup(dst)
            dst.close()
        with open(tmp_path, "rb") as f:
            blob = f.read()
        if blob == last_backup and not force:
            return
        payload = {"message": "backup", "content": base64.b64encode(blob).decode()}
        for _ in range(2):
            try:
                if gh_sha is None:
                    try:
                        gh_sha = gh()["sha"]
                    except urllib.error.HTTPError as e:
                        if e.code != 404:
                            raise
                if gh_sha:
                    payload["sha"] = gh_sha
                gh_sha = gh("PUT", payload)["content"]["sha"]
                last_backup = blob
                status["last_save"] = time.strftime("%H:%M:%S UTC", time.gmtime())
                return
            except urllib.error.HTTPError as e:
                if e.code in (409, 422):
                    gh_sha = None
                    payload.pop("sha", None)
                    continue
                raise
    except Exception as e:
        status["last_error"] = repr(e)
        print("Backup failed:", repr(e))


def backup_loop():
    while True:
        time.sleep(10)
        backup_db()
