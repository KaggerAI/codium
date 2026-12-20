"""
notify.py - tell you about orders: email through Resend (already set up for invites) and, if configured, Telegram.

Settings: notify_email (where emails go) and telegram_chat_id; env TELEGRAM_BOT_TOKEN for the bot. Each message has
a key and is sent once. Every message is also written to the event log, which the admin page shows.
"""

import html
import os

import requests

from agents.trading import store


def page_url():
    base = os.getenv("KAGGER_BASE_URL") or os.getenv("APP_BASE_URL") or "https://kagger.in"
    return base.rstrip("/") + "/admin#trading"


def send(key, subject, lines, force=False):
    """lines: list of text lines. Returns the channels it went to."""
    if key and not force and store.note_sent(key):
        return []
    st = store.get_settings()
    text = "\n".join(lines) + "\n\nOpen: " + page_url()
    sent = []
    to = (st.get("notify_email") or "").strip()
    if to and os.getenv("RESEND_API_KEY"):
        try:
            import resend
            from auth.email_service import FROM_EMAIL
            resend.api_key = os.getenv("RESEND_API_KEY")
            body = "".join("<p style='margin:0 0 8px'>%s</p>" % html.escape(x) for x in lines)
            body += "<p><a href='%s' style='background:#2563eb;color:#fff;padding:10px 16px;border-radius:8px;" \
                    "text-decoration:none'>Review in Kagger</a></p>" % page_url()
            resend.Emails.send({"from": FROM_EMAIL, "to": [to], "subject": subject,
                                "html": "<div style='font-family:sans-serif;font-size:14px'>%s</div>" % body})
            sent.append("email")
        except Exception as e:
            store.log("email failed: %s" % e)
    bot, chat = os.getenv("TELEGRAM_BOT_TOKEN"), str(st.get("telegram_chat_id") or "").strip()
    if bot and chat:
        try:
            r = requests.post("https://api.telegram.org/bot%s/sendMessage" % bot,
                              json={"chat_id": chat, "text": subject + "\n\n" + text, "disable_web_page_preview": True},
                              timeout=15)
            if r.ok:
                sent.append("telegram")
            else:
                store.log("telegram failed: HTTP %d" % r.status_code)
        except Exception as e:
            store.log("telegram failed: %s" % type(e).__name__)
    store.event("notify", "%s [%s]" % (subject, ", ".join(sent) or "page only"), {"lines": lines})
    if key:
        store.mark_note(key, subject)
    return sent


def rs(x):
    return "Rs " + f"{x:,.0f}"
