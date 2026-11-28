import asyncio
import csv
import datetime as dt
import json
import math
import os
import random
import re
import sys
import time
import uuid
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


async def health_server():
    """Render web services need an open port. Workers skip this."""
    port = env("PORT")
    if not port:
        return

    async def handle(reader, writer):
        await reader.read(1024)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()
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

        # Live call: "GET IN NOW" replying to an announced signal fires the bet.
        if GO_PHRASE in low:
            signal = take(pending, event.message.reply_to_msg_id, now)
            if signal:
                task = asyncio.create_task(fire(client, stake, lock, signal["game"], signal["params"]))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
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
                f"over {state.get('paper_bets', 0)} bets.",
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

    await notify(client, f"Bot online. Dry run: {DRY_RUN}. Listening to {channel.title}. Commands: stop, go, status, report, balance 3000, risk.")
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
