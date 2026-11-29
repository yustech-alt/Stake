import asyncio
import base64
import csv
import datetime as dt
import hmac
import html
import json
import math
import os
import random
import re
import sys
import time
import uuid
from urllib.parse import parse_qs
from pathlib import Path

import httpx
from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon.sessions import StringSession

load_dotenv()


def env(key, default=""):
    return os.getenv(key, default)


API_ID = int(env("TG_API_ID", "0"))
API_HASH = env("TG_API_HASH")
SESSION = env("TG_SESSION")
CHANNEL = env("CHANNEL", "BLESSED GENIUS")
MINES_TRIGGER = env("TRIGGER", "STAKE MINES SIGNAL").lower()
CRASH_TRIGGER = env("CRASH_TRIGGER", "STAKE SIGNAL DROP").lower()
GO_PHRASE = env("GO_PHRASE", "get in now").lower()
ROW_ORIGIN = env("ROW_ORIGIN", "bottom").lower()  # the channel video counts rows from the bottom
PENDING_TTL = 30 * 60  # seconds an announced signal waits for its live call
TOKEN = env("STAKE_TOKEN")
CURRENCY = env("CURRENCY", "usdt")
BET = float(env("BET_AMOUNT", "0.1"))
CRASH_BET = float(env("CRASH_BET", "0.0001"))
MAX_BET = float(env("MAX_BET", "0.5"))
CRASH_MAX_CASHOUT = float(env("CRASH_MAX_CASHOUT", "3"))
DAILY_LOSS_LIMIT = float(env("DAILY_LOSS_LIMIT", "1"))
MAX_BETS_PER_DAY = int(env("MAX_BETS_PER_DAY", "10"))
DRY_RUN = env("DRY_RUN", "true").lower() != "false"
SEEN = {"at": None, "started": time.time()}
DASHBOARD_KEY = env("DASHBOARD_KEY")  # password for the web dashboard. Empty means the dashboard is off.

STATE = Path(env("STATE_PATH", "state.json"))
LOG = Path(env("LOG_PATH", "trades.csv"))
ENDPOINTS = Path("endpoints.json")
BASE = "https://stake.com"
GRAPHQL = "/_api/v1/graphql"
MINES_READY = ENDPOINTS.exists() and "REPLACE_WITH" not in ENDPOINTS.read_text()

CRASH_MUTATION = """mutation MultiplayerCrashBet($amount: Float!, $currency: CurrencyEnum!, $cashoutAt: Float!) {
  multiplayerCrashBet(amount: $amount, currency: $currency, cashoutAt: $cashoutAt) {
    __typename
    id
    gameId
    amount
    cashoutAt
    result
  }
}"""

# ---------- signal parsing ----------
ORD = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3,
       "fourth": 4, "4th": 4, "fifth": 5, "5th": 5}
ORD_PAT = r"(first|second|third|fourth|fifth|[1-5](?:st|nd|rd|th))"


def parse_mines(text):
    count = re.search(r"(\d+)\s*mines", text, re.I)
    row = re.search(ORD_PAT + r"\s+row", text, re.I)
    box = re.search(ORD_PAT + r"\s+box", text, re.I)
    if not (count and row and box):
        return None
    mines = int(count[1])
    if not 1 <= mines <= 24:
        return None
    r, b = ORD[row[1].lower()], ORD[box[1].lower()]
    top_row = 5 - r if ROW_ORIGIN == "bottom" else r - 1  # tiles number 0 to 24 from the top left
    return {"mines": mines, "tiles": [top_row * 5 + (b - 1)], "row": r, "box": b}


def parse_crash(text):
    m = re.search(r"auto\s*cash\s*-?\s*out:?\s*([\d.]+)\s*x", text, re.I)
    if not m:
        return None
    cashout = float(m[1])
    if not 1.01 <= cashout <= CRASH_MAX_CASHOUT:
        return None
    return {"cashout": cashout}


def describe(game, params, amount):
    if game == "crash":
        return f"{amount} {CURRENCY}, auto cash out at {params['cashout']}x"
    return (f"{amount} {CURRENCY}, {params['mines']} mines, row {params['row']} from the {ROW_ORIGIN}, "
            f"box {params['box']} (tile {params['tiles'][0]}), then cash out")


# ---------- risk advice (advice only, nothing here changes the limits) ----------
ASSUME_CASHOUT = 1.3
ASSUME_MINES = 5
CMD_BAL = re.compile(r"^balance\s+(\d+(?:\.\d+)?)$")
CMD_RISK = re.compile(r"^risk(?:\s+(\d+(?:\.\d+)?))?(?:\s+(\d+(?:\.\d+)?))?(?:\s+(\d+(?:\.\d+)?))?$")


def trim(x):
    return f"{x:,.4f}".rstrip("0").rstrip(".")


def plain(x):
    return f"{x:.6f}".rstrip("0").rstrip(".") or "0"


def simulate(bet, stop_amt, n, cash=ASSUME_CASHOUT, mines=ASSUME_MINES, runs=4000):
    rnd = random.Random(7)
    p_crash = min(0.99 / cash, 0.99)
    p_mines = (25 - mines) / 25
    mult = 0.99 * 25 / (25 - mines)
    results, hit = [], 0
    for _ in range(runs):
        pnl = 0.0
        for k in range(n):
            if pnl <= -stop_amt:
                break
            if k % 2 == 0:
                pnl += bet * (cash - 1) if rnd.random() < p_crash else -bet
            else:
                pnl += bet * (mult - 1) if rnd.random() < p_mines else -bet
        hit += pnl <= -stop_amt
        results.append(pnl)
    results.sort()
    return {"mean": sum(results) / runs, "hit": hit / runs,
            "up": sum(x > 0 for x in results) / runs, "p5": results[int(runs * 0.05)]}


def advice(balance, bet_pct=0.5, stop_pct=5.0, n=None):
    n = n or MAX_BETS_PER_DAY
    bet, stop_amt = balance * bet_pct / 100, balance * stop_pct / 100
    r = simulate(bet, stop_amt, n)
    lines = [
        f"Risk advice for {trim(balance)} {CURRENCY.upper()}",
        f"Bet: {trim(bet)} per signal ({bet_pct}% of balance)",
        f"Daily stop: {trim(stop_amt)} ({stop_pct}% of balance)",
        f"Bets per day: {n}",
        f"Average day: {r['mean']:+.4f}",
        f"Chance you hit the stop: {r['hit'] * 100:.0f}%",
        f"Chance you end the day up: {r['up'] * 100:.0f}%",
        f"Bad day (1 in 20): {r['p5']:+.4f}",
        f"Settings: BET_AMOUNT={plain(bet)} CRASH_BET={plain(bet)} MAX_BET={plain(bet * 2)} "
        f"DAILY_LOSS_LIMIT={plain(stop_amt)} MAX_BETS_PER_DAY={n}",
        f"Now set: bet {trim(BET)}, crash bet {trim(CRASH_BET)}, daily stop {trim(DAILY_LOSS_LIMIT)}.",
    ]
    if max(BET, CRASH_BET) > bet:
        lines.append("Your current bet is above this advice.")
    lines.append(f"Assumes Crash at {ASSUME_CASHOUT}x and {ASSUME_MINES}-mine Mines, alternating. "
                 "Advice only. The bot does not change its own limits.")
    return "\n".join(lines)


def risk_line(amount):
    state = load_state()
    bal = state.get("balance")
    if not bal:
        return ""
    return (f" Risk: bet is {amount / bal * 100:.2f}% of balance. "
            f"Day {state['pnl']:+.4f} against a stop of -{trim(DAILY_LOSS_LIMIT)}.")


def liveness():
    """Return (minutes since the last channel message as text, hours since the bot started)."""
    at = SEEN["at"]
    last = "none since start" if at is None else f"{(time.time() - at) / 60:.0f} min ago"
    return last, (time.time() - SEEN["started"]) / 3600


# ---------- trade log, paper play and report ----------
LOG_FIELDS = ["ts_utc", "source", "game", "cashout", "mines", "tile", "amount", "result", "pnl"]


def win_prob(game, params):
    """Return (chance a bet wins, payout multiplier) from the game's real odds."""
    if game == "crash":
        return min(0.99 / params["cashout"], 0.99), params["cashout"]
    k, m = len(params["tiles"]), params["mines"]
    p = math.comb(25 - m, k) / math.comb(25, k)
    return p, 0.99 / p


def paper_outcome(game, params, amount):
    p, mult = win_prob(game, params)
    if random.random() < p:
        return "win", amount * (mult - 1)
    return "loss", -amount


def log_trade(source, game, params, amount, result, pnl):
    new = not LOG.exists()
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(LOG_FIELDS)
        w.writerow([dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), source, game,
                    params.get("cashout", ""), params.get("mines", ""),
                    params["tiles"][0] if "tiles" in params else "", amount, result,
                    "" if pnl is None else round(pnl, 8)])


def wilson_low(wins, n, z=1.96):
    if n == 0:
        return 0.0
    p = wins / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (centre - margin) / (1 + z * z / n)


def report():
    if not LOG.exists():
        return "No trades logged yet."
    rows = list(csv.DictReader(LOG.open()))
    lines = []
    for source in ("live", "paper"):
        for game in ("crash", "mines"):
            sel = [r for r in rows if r["source"] == source and r["game"] == game and r["result"] in ("win", "loss")]
            if not sel:
                continue
            n, wins = len(sel), sum(r["result"] == "win" for r in sel)
            pnl = sum(float(r["pnl"]) for r in sel)
            be = 0.0
            for r in sel:
                params = ({"cashout": float(r["cashout"])} if game == "crash"
                          else {"mines": int(r["mines"]), "tiles": [0]})
                be += 1 / win_prob(game, params)[1]
            be /= n
            low = wilson_low(wins, n)
            verdict = ("too few bets to judge" if n < 100
                       else "win rate is above break-even" if low > be else "no proof of an edge")
            lines.append(f"{source} {game}: {n} bets, {wins} wins ({wins / n * 100:.0f}%), "
                         f"break-even {be * 100:.0f}%, 95% lower bound {low * 100:.0f}%, "
                         f"P&L {pnl:+.4f}. {verdict}.")
    pending = sum(r["source"] == "live" and r["result"] == "pending" for r in rows)
    if pending:
        lines.append(f"{pending} live Crash bets have no result recorded yet.")
    if any(r["source"] == "paper" for r in rows):
        lines.append("Paper rows are simulated from the odds. They test the bot, not the signals.")
    return "\n".join(lines) or "No finished trades yet."


# ---------- announced signals waiting for the live call ----------
def arm(pending, msg_id, game, params, now):
    pending[msg_id] = {"game": game, "params": params, "at": now}


def take(pending, reply_id, now):
    for key in [k for k, v in pending.items() if now - v["at"] > PENDING_TTL]:
        pending.pop(key)
    return pending.pop(reply_id, None) if reply_id else None


# ---------- state ----------
def load_state():
    today = dt.date.today().isoformat()
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    if state.get("day") != today:
        state = {"day": today, "pnl": 0.0, "bets": 0, "paused": state.get("paused", False),
                 "balance": state.get("balance"), "paper_bets": state.get("paper_bets", 0),
                 "paper_pnl": state.get("paper_pnl", 0.0)}
    return state


def save_state(state):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state))


def fill(obj, ctx):
    """Replace exact "{key}" strings with typed values from ctx."""
    if isinstance(obj, str) and obj.startswith("{") and obj.endswith("}"):
        return ctx[obj[1:-1]]
    if isinstance(obj, list):
        return [fill(x, ctx) for x in obj]
    if isinstance(obj, dict):
        return {k: fill(v, ctx) for k, v in obj.items()}
    return obj


# ---------- Stake ----------
class Stake:
    def __init__(self):
        self.ep = json.loads(ENDPOINTS.read_text()) if MINES_READY else {}
        self.http = httpx.AsyncClient(
            base_url=BASE,
            timeout=15,
            headers={
                "x-access-token": TOKEN,
                "content-type": "application/json",
                "user-agent": "Mozilla/5.0",
            },
        )

    async def _post(self, path, payload):
        resp = await self.http.post(path, json=payload)
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if body.get("errors"):
            err = body["errors"][0]
            raise RuntimeError(err.get("message") or err.get("errorType") or "stake error")
        resp.raise_for_status()
        return body

    async def call(self, name, ctx):
        spec = self.ep[name]
        body = await self._post(spec["path"], fill(spec["body"], ctx))
        data = body.get("data") or body
        return next(iter(data.values()))

    async def crash_bet(self, amount, cashout):
        variables = {"amount": amount, "currency": CURRENCY, "cashoutAt": cashout}
        body = await self._post(GRAPHQL, {"query": CRASH_MUTATION, "variables": variables})
        return body["data"]["multiplayerCrashBet"]

    async def play_mines(self, amount, mines, tiles):
        base = {"amount": amount, "currency": CURRENCY, "mines": mines, "identifier": uuid.uuid4().hex}
        game = await self.call("start", base)
        for tile in tiles:
            if not game.get("active", True):
                break
            game = await self.call("reveal", {**base, "tile": tile, "id": game.get("id")})
        if game.get("active", True):
            game = await self.call("cashout", {**base, "id": game.get("id")})
        return float(game.get("payout") or 0) - amount


# ---------- runtime ----------
async def notify(client, text):
    print(text)
    await client.send_message("me", text)


async def find_channel(client):
    async for dialog in client.iter_dialogs():
        if CHANNEL.lower() in (dialog.name or "").lower():
            return dialog.entity
    sys.exit(f"Channel not found: {CHANNEL}")


# ---------- web dashboard (password protected) ----------
CSS = """
:root{--bg:#eef1f4;--card:#fff;--ink:#14202b;--mut:#5d6b78;--line:#d5dce3;--acc:#0e7c86;--bad:#b3402f}
@media (prefers-color-scheme:dark){:root{--bg:#0f171d;--card:#17222b;--ink:#e6edf2;--mut:#92a1ad;--line:#26343f;--acc:#4fc3cc;--bad:#e8806f}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,sans-serif}
main{max-width:820px;margin:0 auto;padding:20px 16px 48px}h1{font-size:26px;margin:0 0 4px}h2{font-size:17px;margin:26px 0 8px}
.sub{color:var(--mut);margin:0 0 16px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));border-top:1px solid var(--line);border-bottom:1px solid var(--line)}
.grid div{padding:12px 10px 12px 0}.grid b{display:block;font-size:22px}.grid span{color:var(--mut);font-size:14px}
pre{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px;overflow-x:auto;font:13px/1.5 ui-monospace,Consolas,monospace;white-space:pre-wrap}
form{display:inline-flex;gap:8px;margin:0 8px 8px 0}input{font:inherit;padding:8px 10px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--ink);width:150px}
button{font:inherit;font-weight:600;padding:8px 14px;border:0;border-radius:6px;background:var(--ink);color:var(--bg);cursor:pointer}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{text-align:left;padding:6px 10px 6px 0;border-bottom:1px solid var(--line);white-space:nowrap}th{color:var(--mut);font-weight:600}
.wrap{overflow-x:auto}.bad{color:var(--bad)}.ok{color:var(--acc)}
"""


def csrf_token():
    return hmac.new(DASHBOARD_KEY.encode(), b"csrf", "sha256").hexdigest()[:32]


def authorized(headers):
    if not DASHBOARD_KEY:
        return False
    auth = headers.get("authorization", "")
    if not auth.lower().startswith("basic "):
        return False
    try:
        password = base64.b64decode(auth[6:]).decode().partition(":")[2]
    except Exception:
        return False
    return hmac.compare_digest(password.encode(), DASHBOARD_KEY.encode())


def recent_trades(limit=20):
    if not LOG.exists():
        return []
    with LOG.open() as f:
        return list(csv.DictReader(f))[-limit:][::-1]


def dashboard_html():
    e = html.escape
    state = load_state()
    bal = state.get("balance")
    paused = state["paused"]
    tok = csrf_token()
    mode = "PAPER (dry run)" if DRY_RUN else "LIVE"
    cols = ("ts_utc", "source", "game", "cashout", "mines", "tile", "amount", "result", "pnl")
    rows = "".join(
        "<tr>" + "".join(
            f"<td>{e((r.get(k) or '')[:16].replace('T', ' ') if k == 'ts_utc' else str(r.get(k) or ''))}</td>"
            for k in cols) + "</tr>"
        for r in recent_trades())
    advice_text = advice(bal) if bal else "Save a balance to see bet and stop advice."
    settings = (f"channel={CHANNEL}\nbet={trim(BET)}  crash bet={trim(CRASH_BET)}  max bet={trim(MAX_BET)}\n"
                f"daily stop={trim(DAILY_LOSS_LIMIT)}  max bets per day={MAX_BETS_PER_DAY}  currency={CURRENCY}")
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta http-equiv="refresh" content="30">
<title>Stake signal bot</title><style>{CSS}</style></head><body><main>
<h1>Stake signal bot</h1><p class="sub">Updated {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC. The page refreshes every 30 seconds.</p>
<div class="grid">
<div><b class="{'bad' if not DRY_RUN else 'ok'}">{e(mode)}</b><span>Mode (set by DRY_RUN on Render)</span></div>
<div><b class="{'bad' if paused else 'ok'}">{'Paused' if paused else 'Running'}</b><span>Bot state</span></div>
<div><b>{state['bets']}</b><span>Bets today</span></div>
<div><b>{state['pnl']:+.4f}</b><span>Result today</span></div>
<div><b>{state.get('paper_pnl', 0.0):+.4f}</b><span>Paper total over {state.get('paper_bets', 0)} bets</span></div>
<div><b>{e(trim(bal)) if bal else 'not set'}</b><span>Balance you entered</span></div>
<div><b>{e(liveness()[0])}</b><span>Last channel message. Up {liveness()[1]:.1f}h</span></div>
</div>
<h2>Controls</h2>
<form method="post" action="/action"><input type="hidden" name="t" value="{tok}">
<button name="action" value="{'go' if paused else 'stop'}">{'Resume bot' if paused else 'Pause bot'}</button></form>
<form method="post" action="/action"><input type="hidden" name="t" value="{tok}">
<input name="value" inputmode="decimal" placeholder="Balance"><button name="action" value="balance">Save balance</button></form>
<p class="sub">Going live is not a button. Change DRY_RUN on Render and redeploy.</p>
<h2>Risk advice</h2><pre>{e(advice_text)}</pre>
<h2>Report</h2><pre>{e(report())}</pre>
<h2>Settings</h2><pre>{e(settings)}</pre>
<h2>Last 20 trades</h2><div class="wrap"><table><thead><tr>{''.join(f'<th>{c}</th>' for c in cols)}</tr></thead>
<tbody>{rows or '<tr><td>No trades yet.</td></tr>'}</tbody></table></div>
</main></body></html>"""


REASONS = {200: "OK", 303: "See Other", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found", 405: "Method Not Allowed"}


async def respond(writer, status, body, ctype="text/html; charset=utf-8", extra=""):
    data = body.encode()
    head = (f"HTTP/1.1 {status} {REASONS[status]}\r\nContent-Type: {ctype}\r\nContent-Length: {len(data)}\r\n"
            f"Cache-Control: no-store\r\nConnection: close\r\n{extra}\r\n")
    writer.write(head.encode() + data)
    await writer.drain()


async def read_request(reader):
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
    lines = head.decode("latin-1").split("\r\n")
    method, path, _ = lines[0].split(" ", 2)
    headers = {}
    for line in lines[1:]:
        key, sep, value = line.partition(":")
        if sep:
            headers[key.strip().lower()] = value.strip()
    body = b""
    length = int(headers.get("content-length") or 0)
    if length:
        body = await asyncio.wait_for(reader.readexactly(min(length, 4096)), 10)
    return method, path.split("?")[0], headers, body


def apply_action(form):
    state = load_state()
    action = (form.get("action") or [""])[0]
    if action == "stop":
        state["paused"] = True
    elif action == "go":
        state["paused"] = False
    elif action == "balance":
        try:
            value = float((form.get("value") or [""])[0])
        except ValueError:
            value = 0
        if value > 0:
            state["balance"] = value
    save_state(state)


async def rearm_from_history(client, channel, pending):
    """After a restart, re-arm announcements from the last 30 minutes that have no live call yet."""
    msgs = [m async for m in client.iter_messages(channel, limit=40)]
    called = {m.reply_to_msg_id for m in msgs if GO_PHRASE in (m.raw_text or "").lower() and m.reply_to_msg_id}
    now, count = time.time(), 0
    for m in reversed(msgs):
        sent = m.date.timestamp()
        if now - sent > PENDING_TTL or m.id in called:
            continue
        text = m.raw_text or ""
        low = text.lower()
        if MINES_TRIGGER in low:
            game, params = "mines", parse_mines(text)
        elif CRASH_TRIGGER in low:
            game, params = "crash", parse_crash(text)
        else:
            continue
        if params:
            arm(pending, m.id, game, params, sent)
            count += 1
    return count


async def keepalive():
    """Free Render web services sleep after 15 minutes without web traffic. A sleeping bot misses signals.
    This pings the bot's own public URL every 10 minutes. Set KEEPALIVE=false to turn it off."""
    url = env("RENDER_EXTERNAL_URL")
    if not url or env("KEEPALIVE", "true").lower() == "false":
        return
    async with httpx.AsyncClient(timeout=15) as http:
        while True:
            await asyncio.sleep(600)
            try:
                await http.get(url)
            except Exception:
                pass


async def health_server():
    """Open the web port. / answers ok for Render. /dashboard needs DASHBOARD_KEY. Workers skip this."""
    port = env("PORT")
    if not port:
        return

    async def handle(reader, writer):
        try:
            method, path, headers, body = await read_request(reader)
            if path == "/":
                await respond(writer, 200, "ok", "text/plain")
            elif path in ("/dashboard", "/action"):
                if not DASHBOARD_KEY:
                    await respond(writer, 404, "Set DASHBOARD_KEY on Render to turn the dashboard on.", "text/plain")
                elif not authorized(headers):
                    await asyncio.sleep(1)
                    await respond(writer, 401, "Login required", "text/plain",
                                  'WWW-Authenticate: Basic realm="Stake bot"\r\n')
                elif path == "/dashboard" and method in ("GET", "HEAD"):
                    await respond(writer, 200, dashboard_html())
                elif path == "/action" and method == "POST":
                    form = parse_qs(body.decode())
                    if not hmac.compare_digest((form.get("t") or [""])[0], csrf_token()):
                        await respond(writer, 400, "Bad request", "text/plain")
                    else:
                        apply_action(form)
                        await respond(writer, 303, "", "text/plain", "Location: /dashboard\r\n")
                else:
                    await respond(writer, 405, "Method not allowed", "text/plain")
            else:
                await respond(writer, 404, "Not Found", "text/plain")
        except Exception:
            pass
        finally:
            writer.close()

    await asyncio.start_server(handle, "0.0.0.0", int(port))


async def fire(client, stake, lock, game, params):
    try:
        amount = min(CRASH_BET if game == "crash" else BET, MAX_BET)
        detail = describe(game, params, amount)
        if DRY_RUN:
            result, pnl = paper_outcome(game, params, amount)
            log_trade("paper", game, params, amount, result, pnl)
            state = load_state()
            state["paper_bets"] += 1
            state["paper_pnl"] += pnl
            save_state(state)
            return await notify(
                client,
                f"PAPER {game} {result} {pnl:+.4f}. {detail}. Paper total {state['paper_pnl']:+.4f} "
                f"over {state['paper_bets']} bets. Simulated from the odds, not Stake results.")
        state = load_state()
        if state["paused"]:
            return await notify(client, f"{game} signal skipped: bot is paused.")
        if state["bets"] >= MAX_BETS_PER_DAY:
            return await notify(client, f"{game} signal skipped: daily bet limit reached.")
        if state["pnl"] <= -DAILY_LOSS_LIMIT:
            return await notify(client, f"{game} signal skipped: daily loss limit reached.")
        if game == "mines" and not MINES_READY:
            return await notify(client, "Mines signal skipped: endpoints.json is not filled in.")
        async with lock:
            if game == "crash":
                await stake.crash_bet(amount, params["cashout"])
                pnl = -amount  # worst case until you check the real result
                msg = "Crash bet placed. Counted as a full loss for the daily limit. Check the real result on Stake."
                log_trade("live", game, params, amount, "pending", None)
            else:
                pnl = await stake.play_mines(amount, params["mines"], params["tiles"])
                msg = f"Mines bet done. Result {pnl:+.4f} {CURRENCY}."
                log_trade("live", game, params, amount, "win" if pnl > 0 else "loss", pnl)
            state["bets"] += 1
            state["pnl"] += pnl
            save_state(state)
        await notify(client, f"{msg} Today: {state['pnl']:+.4f} over {state['bets']} bets.{risk_line(amount)}")
    except Exception as exc:
        await notify(client, f"{game} bet failed: {exc}")


async def main():
    if not DRY_RUN and not TOKEN:
        sys.exit("Live mode needs STAKE_TOKEN.")
    if env("RENDER") and not SESSION:
        sys.exit("Set TG_SESSION. Run gen_session.py on your PC first.")

    client = TelegramClient(StringSession(SESSION) if SESSION else "session", API_ID, API_HASH)
    await client.connect()
    if not await client.is_user_authorized():
        if SESSION:
            sys.exit("TG_SESSION is invalid. Run gen_session.py again.")
        await client.start()

    await health_server()
    keep = asyncio.create_task(keepalive())  # noqa: F841 (kept alive by the loop)
    channel = await find_channel(client)
    stake = None if DRY_RUN else Stake()
    lock = asyncio.Lock()
    pending = {}
    tasks = set()

    @client.on(events.NewMessage(chats=channel))
    async def on_message(event):
        text = event.raw_text or ""
        low = text.lower()
        now = time.time()
        SEEN["at"] = now

        # Live call: "GET IN NOW" replying to an announced signal fires the bet.
        if GO_PHRASE in low:
            signal = take(pending, event.message.reply_to_msg_id, now)
            if signal:
                task = asyncio.create_task(fire(client, stake, lock, signal["game"], signal["params"]))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
            else:
                await notify(client, f"Live call seen but no armed signal matched. It replies to message "
                                     f"{event.message.reply_to_msg_id}. Armed: {list(pending)}.")
            return

        # Announcement: read the settings and wait for the live call.
        if MINES_TRIGGER in low:
            game, params = "mines", parse_mines(text)
        elif CRASH_TRIGGER in low:
            game, params = "crash", parse_crash(text)
        else:
            return
        if not params:
            return await notify(client, f"{game} signal skipped: could not read its settings.")
        arm(pending, event.message.id, game, params, now)
        amount = min(CRASH_BET if game == "crash" else BET, MAX_BET)
        await notify(client, f"{game} signal armed: {describe(game, params, amount)}. "
                             f"Waiting for the live call.{risk_line(amount)}")

    @client.on(events.NewMessage(chats="me"))
    async def on_command(event):
        text = (event.raw_text or "").strip().lower()
        state = load_state()
        if text == "stop":
            state["paused"] = True
            save_state(state)
            await notify(client, "Paused. Send go to resume.")
        elif text == "go":
            state["paused"] = False
            save_state(state)
            await notify(client, "Resumed.")
        elif text == "status":
            bal = state.get("balance")
            await notify(
                client,
                f"Status: paused={state['paused']}, dry_run={DRY_RUN}, bets={state['bets']}, pnl={state['pnl']:+.4f}, "
                f"balance={trim(bal) if bal else 'not set'}, paper={state.get('paper_pnl', 0.0):+.4f} "
                f"over {state.get('paper_bets', 0)} bets. Last channel message: {liveness()[0]}. Up {liveness()[1]:.1f}h.",
            )
        elif text == "report":
            await notify(client, report())
        elif CMD_BAL.match(text):
            state["balance"] = float(CMD_BAL.match(text)[1])
            save_state(state)
            await notify(client, f"Balance saved: {trim(state['balance'])} {CURRENCY.upper()}.")
        elif CMD_RISK.match(text):
            m = CMD_RISK.match(text)
            bal = float(m[1]) if m[1] else state.get("balance")
            if not bal:
                await notify(client, "No balance yet. Send: balance 3000")
            else:
                await notify(client, advice(bal, float(m[2] or 0.5), float(m[3] or 5)))

    rearmed = await rearm_from_history(client, channel, pending)
    await notify(client, f"Bot online. Dry run: {DRY_RUN}. Listening to {channel.title}. "
                         f"Re-armed {rearmed} recent signal(s). Commands: stop, go, status, report, balance 3000, risk.")
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
