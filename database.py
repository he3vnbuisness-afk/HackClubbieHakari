import os
import sqlite3
import threading
import time

UNIT = 10 ** 18
MAX_COINS = 10 ** 27  # up to 1 octillion so quintillions (10^18) work cleanly without SQLite overflow

SEED_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "eco.db")
GH_TOKEN = (os.environ.get("GITHUB_TOKEN") or "").strip() or None
GH_REPO = (os.environ.get("GITHUB_REPO") or "").strip() or None
DB_PATH = (
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "hakari_live.db")
    if (GH_TOKEN and GH_REPO)
    else SEED_PATH
)

db = None
lock = threading.RLock()


def init_db():
    global db
    db = sqlite3.connect(DB_PATH, check_same_thread=False)
    with lock:
        db.execute(
            "CREATE TABLE IF NOT EXISTS users ("
            "uid TEXT PRIMARY KEY, "
            "cash TEXT DEFAULT '100', "
            "bank TEXT DEFAULT '0', "
            "cash_x TEXT DEFAULT '0', "
            "bank_x TEXT DEFAULT '0', "
            "name TEXT, "
            "last_seen REAL)"
        )
        db.execute("CREATE TABLE IF NOT EXISTS cooldowns (uid TEXT, action TEXT, ts REAL, PRIMARY KEY (uid, action))")
        db.execute("CREATE TABLE IF NOT EXISTS items (name TEXT PRIMARY KEY, price INTEGER, description TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS inv (uid TEXT, name TEXT, amount INTEGER, PRIMARY KEY (uid, name))")
        db.execute("CREATE TABLE IF NOT EXISTS log (ts REAL, uid TEXT, cash TEXT, bank TEXT, why TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, val TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS snap (uid TEXT PRIMARY KEY, cash TEXT, bank TEXT)")

        for col in ("cash_x TEXT DEFAULT '0'", "bank_x TEXT DEFAULT '0'", "name TEXT", "last_seen REAL"):
            try:
                db.execute(f"ALTER TABLE users ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass
        db.commit()


def read_number(val):
    if val is None or val == "":
        return 0
    try:
        return int(val)
    except (ValueError, TypeError):
        return int(float(val))


def keep_inside_limit(amount):
    return max(0, min(int(amount), MAX_COINS))


def _split_coins(total):
    total = keep_inside_limit(total)
    return str(total % UNIT), str(total // UNIT)


def get_user(uid):
    with lock:
        db.execute("INSERT OR IGNORE INTO users (uid, cash, bank, cash_x, bank_x) VALUES (?, '100', '0', '0', '0')", (uid,))
        db.commit()
        row = db.execute("SELECT cash, bank, cash_x, bank_x FROM users WHERE uid=?", (uid,)).fetchone()
        cash = read_number(row[0]) + read_number(row[2]) * UNIT
        bank = read_number(row[1]) + read_number(row[3]) * UNIT
        return cash, bank


def change_money(uid, cash=0, bank=0):
    cur_cash, cur_bank = get_user(uid)
    new_cash = keep_inside_limit(cur_cash + int(cash))
    new_bank = keep_inside_limit(cur_bank + int(bank))
    c_low, c_high = _split_coins(new_cash)
    b_low, b_high = _split_coins(new_bank)
    import sys
    why = sys._getframe(1).f_code.co_name
    with lock:
        db.execute(
            "UPDATE users SET cash=?, bank=?, cash_x=?, bank_x=? WHERE uid=?",
            (c_low, b_low, c_high, b_high, uid),
        )
        db.execute("INSERT INTO log VALUES (?,?,?,?,?)", (time.time(), uid, str(int(cash)), str(int(bank)), why))
        if (time.time() * 100) % 100 < 1:
            db.execute("DELETE FROM log WHERE ts < ?", (time.time() - 7 * 86400,))
        db.commit()


def touch(uid):
    get_user(uid)
    with lock:
        db.execute("UPDATE users SET last_seen=? WHERE uid=?", (time.time(), uid))
        db.commit()


def setting(key, default):
    with lock:
        row = db.execute("SELECT val FROM settings WHERE key=?", (key,)).fetchone()
    return type(default)(row[0]) if row else default


def set_setting(key, val):
    with lock:
        db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, str(val)))
        db.commit()


def set_name(uid, name):
    import re
    clean = re.sub(r"[*_~`<>&|]", "", name or "").strip()
    if not uid or not clean:
        return
    get_user(uid)
    with lock:
        db.execute("UPDATE users SET name=? WHERE uid=?", (clean, uid))
        db.commit()


name_cache = {}


def name_of(uid):
    if uid in name_cache:
        return name_cache[uid]
    import ui
    if ui.app is not None:
        try:
            info = ui.app.client.users_info(user=uid)["user"]
            profile = info.get("profile", {})
            import re
            n = re.sub(
                r"[*_~`<>&|]",
                "",
                profile.get("display_name") or profile.get("real_name") or info.get("name") or "",
            ).strip()
            if n:
                name_cache[uid] = n
                return n
        except Exception as e:
            print("users_info failed:", repr(e))
    with lock:
        row = db.execute("SELECT name FROM users WHERE uid=?", (uid,)).fetchone()
    return row[0] if row and row[0] else "someone"


def get_inv_amount(uid, name):
    with lock:
        row = db.execute("SELECT amount FROM inv WHERE uid=? AND name=?", (uid, name)).fetchone()
    return row[0] if row else 0


def change_inv(uid, name, delta):
    with lock:
        db.execute("INSERT OR IGNORE INTO inv VALUES (?,?,0)", (uid, name))
        db.execute("UPDATE inv SET amount=MAX(0, amount+?) WHERE uid=? AND name=?", (delta, uid, name))
        db.commit()
