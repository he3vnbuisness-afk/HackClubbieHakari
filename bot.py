import os
import signal
import sys
import threading

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

sys.stdout.reconfigure(line_buffering=True)

if "SLACK_BOT_TOKEN" not in os.environ or "SLACK_APP_TOKEN" not in os.environ:
    sys.exit("Missing tokens. Set SLACK_BOT_TOKEN and SLACK_APP_TOKEN first.")

import backup
import database as db_module

# 1. Restore backup before opening SQLite, then initialize tables
backup.restore_db()
db_module.init_db()

# 2. Initialize Slack app and import all modules so @cmd decorators register
app = App(token=os.environ["SLACK_BOT_TOKEN"])

import admin  # noqa: F401
import commands
import economy
import games
import help as help_module
import shop  # noqa: F401

# 3. Bind slash commands and interactive button/select handlers
commands.register_commands(app)
economy.register_economy_actions(app)
games.register_rps_action(app)
games.register_hl_action(app)
games.register_bj_actions(app)
games.register_again_action(app)
games.register_challenge_actions(app)
games.register_pvp_rps_action(app)
games.register_pvp_bj_action(app)
games.register_ttt_action(app)


@app.event("app_mention")
def on_mention(event, say):
    uid = event.get("user")
    say(
        text=help_module.INTRO,
        blocks=help_module.help_blocks(uid in commands.ADMINS),
        thread_ts=event.get("ts"),
    )


# 4. Start background backup & #gamblelogs workers, plus graceful shutdown backup
commands.start_log_worker()
threading.Thread(target=backup.backup_loop, daemon=True).start()


def _shutdown(sig, frame):
    print("Shutting down, saving backup...")
    backup.backup_db(force=True)
    sys.exit(0)


signal.signal(signal.SIGTERM, _shutdown)
signal.signal(signal.SIGINT, _shutdown)

if __name__ == "__main__":
    print("Hakari is running!")
    SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start()
