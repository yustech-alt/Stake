"""Run once on your PC. Prints a string session for the TG_SESSION variable on Render.
Treat the output like a password. Anyone with it controls your Telegram account."""
import os

from dotenv import load_dotenv
from telethon.sessions import StringSession
from telethon.sync import TelegramClient

load_dotenv()
with TelegramClient(StringSession(), int(os.getenv("TG_API_ID")), os.getenv("TG_API_HASH")) as client:
    print(client.session.save())
