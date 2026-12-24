"""ARLChecker: checks the Deezer ARL token from extended.conf at an interval.

On expiry it writes /config/extended/ARLStatus.txt, sends Pushover / ntfy /
Apprise notifications and can start a Telegram bot to receive a new token
(/set_token <ARL>). A new token is written back into extended.conf and the
not-found / failed-download history is cleared so everything is retried.

    lidarrmix-arlchecker                     # service loop
    lidarrmix-arlchecker --test-token ARL    # just test a token
    lidarrmix-arlchecker --new-token ARL     # write a new token into extended.conf
"""
from __future__ import annotations

import argparse
import logging
import re
import sys
from dataclasses import dataclass
from datetime import datetime

import requests

from . import config
from . import log as logsetup
from .config import Settings
from .runner import Context, Service, main as run_service

log = logging.getLogger("ARLChecker")

STATUS_FILE = config.EXTENDED_DIR / "ARLStatus.txt"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:83.0) Gecko/20100101 Firefox/110.0"
EXPIRED_MSG = ("---\U0001F6A8WARNING\U0001F6A8-----\nARL TOKEN EXPIRED\n Update arlToken in extended.conf\n"
               " You can find a new ARL at:\nhttps://rentry.org/firehawk52#deezer-arls")


class AuthError(Exception):
    pass


@dataclass
class Account:
    country: str
    offer: str
    lossless: bool
    explicit: object


def deezer_login(arl: str) -> Account:
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    r = s.post("http://www.deezer.com/ajax/gw-light.php", cookies={"arl": arl}, timeout=30,
               data={"api_token": "null", "api_version": "1.0", "input": "3", "method": "deezer.getUserData"})
    r.raise_for_status()
    data = r.json()
    if data.get("error"):
        raise ConnectionError(f"Deezer returned an error: {data['error']}")
    res = data["results"]
    if res["USER"]["USER_ID"] == 0:
        raise AuthError()
    return Account(res.get("COUNTRY"), res.get("OFFER_NAME"),
                   bool(res["USER"]["OPTIONS"]["web_sound_quality"].get("lossless")),
                   res["USER"].get("EXPLICIT_CONTENT_LEVEL"))


def check_token(arl: str) -> bool | None:
    """True = valid, False = expired/invalid, None = could not check (network/API problem)."""
    try:
        acc = deezer_login(arl.strip().strip('"'))
    except AuthError:
        log.error("ARL token is invalid or expired")
        return False
    except Exception as e:
        log.error("Could not check the ARL token (Deezer down or API changed?): %s", e)
        return None
    log.info("ARL token valid: plan=%s, country=%s, lossless=%s, explicit=%s",
             acc.offer, acc.country, "yes" if acc.lossless else "no", acc.explicit)
    return True


# --------------------------------------------------------------------------- extended.conf edits
def _replace_value(key: str, value: str) -> None:
    """Replace KEY="..." in extended.conf, keeping the rest of the line (comments) intact."""
    path = config.EXTENDED_CONF
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    pat = re.compile(rf'^(\s*{re.escape(key)}=)("[^"]*"|\'[^\']*\'|[^\s#]*)')
    for i, line in enumerate(lines):
        if pat.match(line):
            lines[i] = pat.sub(lambda m: m.group(1) + f'"{value}"', line, count=1)
            break
    else:
        lines.append(f'{key}="{value}"\n')
    path.write_text("".join(lines), encoding="utf-8")


def set_new_token(token: str, db=None) -> None:
    _replace_value("arlToken", token)
    log.info("New ARL token written to %s", config.EXTENDED_CONF)
    if db is not None:
        n1, n2 = db.clear_notfound(), db.clear_failed_downloads("deezer")
        log.info("Cleared %d not-found albums and %d failed downloads so they are retried", n1, n2)


def report_status(status: str) -> None:
    now = datetime.now().strftime("%b-%d-%Y at %H:%M:%S")
    extra = " Please update arlToken in extended.conf" if status == "EXPIRED" else ""
    STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATUS_FILE.write_text(f"{now}: ARL Token is {status}.{extra}")


# --------------------------------------------------------------------------- notifications
def notify_expired(s: Settings) -> None:
    if s.bool("pushoverEnable"):
        try:
            r = requests.post("https://api.pushover.net/1/messages.json", timeout=20, data={
                "token": s.str("pushoverAppAPIKey"), "user": s.str("pushoverUserKey"), "message": EXPIRED_MSG})
            ok = r.json().get("status") == 1
            log.info("Pushover notification %s", "sent" if ok else f"failed: {r.json().get('errors')}")
        except Exception as e:
            log.error("Pushover notification failed: %s", e)
    if s.bool("ntfyEnable"):
        try:
            headers = {"Authorization": f"Bearer {s.str('ntfyUserToken')}"} if s.str("ntfyUserToken") else {}
            requests.post(s.str("ntfyServerTopic"), data=EXPIRED_MSG.encode(), headers=headers, timeout=20)
            log.info("ntfy notification sent")
        except Exception as e:
            log.error("ntfy notification failed (check ntfyServerTopic / ntfyUserToken): %s", e)
    if s.bool("AppriseEnable"):
        try:
            import apprise
            ap = apprise.Apprise()
            ap.add(s.str("AppriseString"))
            ok = ap.notify(body=EXPIRED_MSG, title="ARL Checker Alert")
            log.info("Apprise notification %s", "sent" if ok else "failed, check AppriseString")
        except Exception as e:
            log.error("Apprise notification failed: %s", e)


def run_telegram_bot(s: Settings, db) -> None:
    """Blocks until a valid token was set, /cancel or /disable."""
    from telegram import Update
    from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes

    token, chat_id = s.str("telegramBotToken"), s.str("telegramUserChatID")
    if not token or not chat_id:
        log.error("telegramBotEnable is true but telegramBotToken / telegramUserChatID are not set")
        return

    async def hello(app):
        await app.bot.send_message(chat_id=chat_id, disable_web_page_preview=True, text=(
            EXPIRED_MSG.replace("Update arlToken in extended.conf", 'Update Token by running "/set_token <TOKEN>"')
            + "\n\n\n Other Commands:\n/cancel - Cancel this session\n/disable - Disable Telegram Bot"))
        log.info("Telegram bot sent the token-expired message")

    async def set_token(update: Update, context: ContextTypes.DEFAULT_TYPE):
        parts = (update.message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await update.message.reply_text("Invalid entry... please try again.")
            return
        new = parts[1].strip()
        if check_token(new):
            set_new_token(new, db)
            report_status("VALID")
            await update.message.reply_text("ARL Token Updated! \U0001F44D")
            app.stop_running()
        else:
            await update.message.reply_text("Token expired or invalid. Try another token.")

    async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text("Canceling... ARL token is still expired.")
        app.stop_running()

    async def disable(update: Update, context: ContextTypes.DEFAULT_TYPE):
        _replace_value("telegramBotEnable", "false")
        await update.message.reply_text("Disabled Telegram Bot. \U0001F614\nSet telegramBotEnable to true "
                                        "in extended.conf to re-enable.")
        app.stop_running()

    log.info("Starting Telegram bot, check Telegram and follow the instructions")
    try:
        app = ApplicationBuilder().token(token).post_init(hello).build()
        app.add_handler(CommandHandler("set_token", set_token))
        app.add_handler(CommandHandler("cancel", cancel))
        app.add_handler(CommandHandler("disable", disable))
        app.run_polling(allowed_updates=Update.ALL_TYPES)
    except Exception as e:
        msg = str(e)
        if "Chat not found" in msg or "Chat_id" in msg:
            log.error("Telegram: chat not found. Check telegramUserChatID or start a chat with your bot.")
        elif "token" in msg.lower():
            log.error("Telegram: check telegramBotToken.")
        else:
            log.error("Telegram bot error: %s", e)


# --------------------------------------------------------------------------- service
def run(ctx: Context) -> None:
    s = ctx.settings
    arl = s.str("arlToken")
    if not arl:
        log.info("No arlToken set in extended.conf (the Audio service uses the freyr fallback)")
        report_status("NOT SET")
        return
    valid = check_token(arl)
    if valid is None:
        ctx.stats.inc("check_failed")
        return
    if valid:
        report_status("VALID")
        ctx.stats.inc("valid")
        return
    report_status("EXPIRED")
    ctx.stats.inc("expired")
    log.error("ARL token expired: update arlToken in extended.conf")
    notify_expired(s)
    if s.bool("telegramBotEnable"):
        run_telegram_bot(s, ctx.db)


SERVICE = Service(
    name="ARLChecker",
    run=run,
    enabled=lambda s: s.str("dlClientSource", "deezer").lower() != "tidal",
    disabled_hint='Set dlClientSource="deezer"',
    interval_key="arlUpdateInterval",
    default_interval="24h",
    needs_lidarr=False,
)


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--test-token")
    ap.add_argument("--new-token")
    known, rest = ap.parse_known_args(argv)
    if known.test_token or known.new_token:
        logsetup.setup("ARLChecker")
        if known.test_token:
            sys.exit(0 if check_token(known.test_token) else 1)
        from .db import DB
        set_new_token(known.new_token, DB())
        return
    run_service(SERVICE, rest)


if __name__ == "__main__":
    main()
