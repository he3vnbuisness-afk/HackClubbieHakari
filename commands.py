import os
import queue
import re
import threading
import time
import traceback

import database as db_module
import ui

ADMINS = {"U0C7S6T72DD"} | {x.strip() for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip()}
COOLDOWNS = {"work": 60, "crime": 60, "rob": 120, "collect": 86400}
GAME_TIMEOUT = 300
LOG_CHANNEL = os.environ.get("LOG_CHANNEL", "gamblelogs")

ALIAS = {"bank": "balance", "lb": "leaderboard", "bj": "blackjack"}
PUBLIC = {"rob", "give", "roulette", "lesgamble", "roll", "rps", "ttt"}
MENTION = {"rob", "give"}
NOLOG = {"ecohelp", "audit", "admin"}

app = None
cur = threading.local()
game_history = {}
_pending_commands = []

SUFFIXES = {
    "": 1,
    "k": 10 ** 3,
    "m": 10 ** 6,
    "b": 10 ** 9,
    "t": 10 ** 12,
    "q": 10 ** 15,
    "qi": 10 ** 18,
    "z": 10 ** 21,
    "y": 10 ** 24,
}


def set_context(client=None, body=None, channel=None, url=None):
    if client is not None:
        cur.client = client
    elif app is not None:
        cur.client = app.client
    if body is not None:
        cur.channel = (body.get("channel") or {}).get("id") or getattr(cur, "channel", None)
        cur.url = body.get("response_url") or getattr(cur, "url", None)
    if channel is not None:
        cur.channel = channel
    if url is not None:
        cur.url = url


# ---------- #gamblelogs ----------
log_q = queue.Queue()
LOG_CH = LOG_CHANNEL if re.match(r"^[CG][A-Z0-9]{8,}$", LOG_CHANNEL) else "#" + LOG_CHANNEL.lstrip("#")


def log_move(uid, what, result=""):
    log_q.put(f"🧾 {ui.tag(uid)} {what}" + (f" → {result}" if result else ""))


def start_log_worker():
    def _worker():
        while True:
            text = log_q.get()
            try:
                if app is not None:
                    app.client.chat_postMessage(
                        channel=LOG_CH,
                        text=ui.render(text, False).replace("\n", " | ")[:1500],
                    )
            except Exception as e:
                print(f"Could not post to {LOG_CH}:", repr(e))
            time.sleep(1.1)

    threading.Thread(target=_worker, daemon=True).start()


# ---------- parsing & helpers ----------
def parse_amount(text, maximum):
    if not text:
        return None
    t = text.replace(",", "").strip().lower()
    if t == "all":
        return maximum
    if t == "half":
        return maximum // 2
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(qi|k|m|b|t|q|z|y)?", t)
    if not m:
        return None
    mult = SUFFIXES[m.group(2) or ""]
    return int(float(m.group(1)) * mult)


def parse_user(text):
    m = re.match(r"<@(\w+)", text or "")
    return m.group(1) if m else None


def add_usage_hint(err, usage):
    return err + usage if err.startswith(("❌", "Enter", "Type", "Bet", "You dont", "Pick", "Invalid")) else err


def check_game_rate(uid):
    if uid in ADMINS:
        return None
    uses = db_module.setting("cd_uses", 0)
    secs = db_module.setting("cd_secs", 60)
    if uses <= 0:
        return None
    now = time.time()
    h = [t for t in game_history.get(uid, []) if now - t < secs]
    if len(h) >= uses:
        return f"⏱ Slow down! Max {uses} games per {secs}s. Wait {int(secs - (now - h[0])) + 1}s."
    h.append(now)
    game_history[uid] = h
    return None


def check_bet(uid, args, game=""):
    cash, _ = db_module.get_user(uid)
    bet = parse_amount(args[0], cash) if args else None
    if not bet or bet <= 0 or bet > cash:
        return None, f"❌ Invalid bet. You have {ui.fmt(cash)} cash. (use a number, `5k`, `half` or `all`)"
    gate = check_game_rate(uid)
    if gate:
        return None, gate
    return bet, None


def wealth_factor(uid):
    c, b = db_module.get_user(uid)
    total = c + b
    for limit, f in ((100_000_000, 0.55), (10_000_000, 0.65), (1_000_000, 0.75), (100_000, 0.85)):
        if total >= limit:
            return f
    return 1.0


def scaled_win(uid, bet, mult):
    return max(1, int(bet * mult * wealth_factor(uid)))


def cooldown_left(uid, action, start=True):
    if uid in ADMINS:
        return 0
    now = time.time()
    with db_module.lock:
        row = db_module.db.execute("SELECT ts FROM cooldowns WHERE uid=? AND action=?", (uid, action)).fetchone()
        if row and now - row[0] < COOLDOWNS[action]:
            return int(COOLDOWNS[action] - (now - row[0])) + 1
        if start:
            db_module.db.execute("INSERT OR REPLACE INTO cooldowns VALUES (?,?,?)", (uid, action, now))
            db_module.db.commit()
    return 0


def wait_text(left):
    if left >= 3600:
        return f"⏱ Wait {left // 3600}h {(left % 3600) // 60}m."
    if left >= 60:
        return f"⏱ Wait {left // 60}m {left % 60}s."
    return f"⏱ Wait {left}s."


def wait_view(action, left):
    return ui.embed(wait_text(left), ui.GREY, buttons=[ui.button("⏱ Remind me", "remind", action)], nolog=True)


# ---------- decorator & command binding ----------
def cmd(name, keep_case=False):
    def deco(fn):
        def handler(ack, respond, command):
            ack()
            cname = ALIAS.get(command["command"].lstrip("/"), name)
            uid = command["user_id"]
            tokens = (command.get("text") or "").split()
            db_module.set_name(uid, command.get("user_name"))
            db_module.touch(uid)
            for t in tokens:
                m = re.match(r"<@(\w+)\|([^>]+)>", t)
                if m:
                    db_module.set_name(m.group(1), m.group(2))
            args = tokens if keep_case else [t if t.startswith("<") else t.lower() for t in tokens]
            set_context(
                client=app.client if app else None,
                channel=command.get("channel_id"),
                url=command.get("response_url"),
            )
            if uid not in ADMINS and db_module.setting(f"ban:{uid}", 0):
                respond("🔒 You're blocked from the economy.", response_type="ephemeral")
                return
            try:
                with db_module.lock:
                    out = fn(uid, args)
            except Exception:
                traceback.print_exc()
                respond("Something broke 😅 check the terminal.", response_type="ephemeral")
                return
            nolog = False
            if isinstance(out, dict):
                nolog = out.pop("nolog", False)
                msg = ui.wire(ui.render(out, False))
                if msg.get("attachments"):
                    msg["text"] = ""
                respond(**msg)
                text = out.get("text", "")
            else:
                private = cname not in PUBLIC or out.startswith(("❌", "⏱", "🔒"))
                respond(
                    ui.render(out, cname in MENTION and not private),
                    response_type="ephemeral" if private else "in_channel",
                )
                text = out
            if cname not in NOLOG and not nolog and not text.startswith(("❌", "⏱", "🔒")):
                clean = re.sub(
                    r"<@(\w+)(\|([^>|]+))?>",
                    lambda m: "@" + (m.group(3) or db_module.name_of(m.group(1))),
                    " ".join(tokens),
                )
                log_move(uid, f"`/{cname} {clean}`".replace(" `", "`"), text.replace("*", ""))

        _pending_commands.append((name, handler))
        return fn

    return deco


reminders = set()


def register_commands(slack_app):
    global app
    app = slack_app
    ui.app = slack_app

    for name, handler in _pending_commands:
        slack_app.command("/" + name)(handler)
        for al, target in ALIAS.items():
            if target == name:
                slack_app.command("/" + al)(handler)

    @slack_app.action("show_help")
    def show_help(ack, body, respond):
        ack()
        import help as help_module
        uid = body["user"]["id"]
        respond(
            text="Hakari commands",
            blocks=help_module.help_blocks(uid in ADMINS),
            replace_original=False,
            response_type="ephemeral",
        )

    @slack_app.action("remind")
    def remind(ack, body, respond, client, action):
        ack()
        uid, act = body["user"]["id"], action["value"]
        left = cooldown_left(uid, act, start=False) if act in COOLDOWNS else 0
        if not left:
            ui.only_you(respond, f"✅ `/{act}` is ready right now!", client, body)
            return
        if (uid, act) in reminders:
            ui.only_you(respond, "⏱ You already have a reminder set for that.", client, body)
            return
        reminders.add((uid, act))
        channel = (body.get("channel") or {}).get("id")

        def fire():
            reminders.discard((uid, act))
            text = f"⏱ <@{uid}> your `/{act}` is ready!"
            try:
                client.chat_postEphemeral(channel=channel, user=uid, text=text)
            except Exception:
                try:
                    client.chat_postMessage(channel=uid, text=text)
                except Exception as e:
                    print("Reminder failed:", repr(e))

        t = threading.Timer(left, fire)
        t.daemon = True
        t.start()
        msg = f"⏱ I'll remind you in {left // 60}m {left % 60}s." if left >= 60 else f"⏱ I'll remind you in {left}s."
        ui.only_you(respond, msg, client, body)
