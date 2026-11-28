# Stake signal bot (Render)

How each signal works in BLESSED GENIUS
1. Announcement post, 4 to 9 minutes early. The bot reads the settings and arms the signal.
   - Crash ("STAKE SIGNAL DROP"): "Auto Cashout: 1.30x".
   - Mines ("STAKE MINES SIGNAL"): "5 Mines" and the tile ("THIRD row, hit 2ND box").
     Rows count from the bottom, as in the channel video (row 1 is the bottom row, row 5 the top).
     Boxes count left to right. Tiles are numbered 0 to 24 from the top left, so
     "FIRST row, 1ST box" is tile 20 (bottom left). Set ROW_ORIGIN=top to count rows from the top.
2. A reply "GET IN NOWWW" to that announcement is the live call. The bot bets at that moment.
3. The bot has no clock and no time zone. It runs all day and reacts to whatever the channel posts.
   An announcement that gets no live call within 30 minutes is dropped.
   A post the bot cannot read is skipped and reported in Saved Messages.

Setup on your PC
1. pip install -r requirements.txt
2. Copy .env.example to .env. Fill TG_API_ID and TG_API_HASH.
3. python gen_session.py, log in, copy the printed string. This is TG_SESSION.

Deploy
4. Push this folder to a private GitHub repo (endpoints.json holds no secrets).
5. Render: New, Blueprint, pick the repo. Fill TG_API_ID, TG_API_HASH, TG_SESSION. Leave DRY_RUN=true.
6. Check Saved Messages for "Bot online". On the next signal you should see "armed", then "DRY RUN: would place".
   Compare the cash-out, mines and tile with the post.

Go live
7. Crash works now. Mines needs endpoints.json: capture the bet, reveal and cashout path and body
   from stake.com. Replace captured values with {amount} {currency} {mines} {tile} {id} {identifier}.
8. Test Crash for free first: CRASH_BET=0, DRY_RUN=false, STAKE_TOKEN set.
9. Add STAKE_TOKEN in Render. Set DRY_RUN=false. Redeploy.

Paper play (DRY_RUN=true) and the trade log
- In paper mode the bot plays every signal on paper. It simulates each bet from the game's real odds,
  sends you "PAPER ... win/loss", and writes a row to trades.csv. Live bets are logged there too.
- Paper results come from the odds, not from Stake. They test the bot's flow and limits.
  They cannot show whether the signals beat chance. Real results need real rounds.
- Send report for win rate against the break-even win rate (1 divided by the payout), a 95% lower bound,
  and P&L. A win rate under break-even loses money even when it looks high.
  Judge nothing under about 100 bets per game, and expect to need several hundred.

Controls: send these to your Saved Messages.
- stop, go, status: pause, resume, show today's numbers and the paper total.
- report: results from trades.csv.
- balance 3000: store your balance. The bot then adds a risk line to each signal and each result.
- risk: advice for the stored balance. risk 3000 uses a balance you give. risk 3000 1 5 sets bet % and daily stop %.
  The advice shows a bet size, a daily stop, simulated day results and the settings to paste into Render.
  It never changes the bot's limits.
The bot keeps one fixed bet size per game. It does not raise stakes between signals.
MAX_BETS_PER_DAY defaults to 10. Raise it in .env if the channel posts more signals than that.
Crash bets count as a full loss in the daily limit because the bet response only says "pending".
Do not log out of stake.com in the browser you copied the token from. Logout kills the token.
