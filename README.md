\# EMA Combined Scanner Bot (BTCUSDT + ETHUSDT, 15m)



\## 1. Telegram setup (2 min)

1\. Open Telegram -> @BotFather -> /newbot -> copy the token.

2\. Send any message to your new bot.

3\. Open https://api.telegram.org/bot<TOKEN>/getUpdates -> copy `chat.id`.



\## 2. Oracle Cloud Free Tier VM

\- Create an "Always Free" VM (Ubuntu 22.04/24.04, AMD Micro or ARM Ampere).

\- IMPORTANT: choose a NON-US home region (Mumbai / Singapore / Frankfurt etc.).

&#x20; Binance blocks US IPs (HTTP 451).

\- SSH in, then:



```bash

sudo apt update \&\& sudo apt install -y python3-venv python3-pip

mkdir -p \~/ema\_bot \&\& cd \~/ema\_bot

\# upload bot.py, requirements.txt, .env.example, ema-bot.service here (scp / WinSCP)

python3 -m venv venv

./venv/bin/pip install -r requirements.txt

cp .env.example .env \&\& nano .env        # paste token + chat id

./venv/bin/python bot.py                 # test run, Ctrl+C to stop (you get START and STOP msgs)

```



\## 3. Run 24x7 with systemd

```bash

sudo cp ema-bot.service /etc/systemd/system/

\# if your Linux user is not "ubuntu", edit User= and paths in the file first

sudo systemctl daemon-reload

sudo systemctl enable --now ema-bot

sudo systemctl status ema-bot

journalctl -u ema-bot -f                 # live logs

```

\- `systemctl stop ema-bot`    -> "STOPPED" message

\- `systemctl restart ema-bot` -> "STOPPED" then "STARTED"

\- VM reboot / crash -> auto-restarts, sends "STARTED"



\## What it does

\- Scans 5 seconds after every 15m candle close (00, 15, 30, 45 min)

\- Setup found -> Telegram: pair, side, model, (entry/SL/TP)

\- Models: V4 Long/Short, V3 Long/Short (EMA) + TL Long/Short (trendline breakout)

\- Heartbeats at 09:00 and 21:00 IST (edit HEARTBEAT\_TIMES in bot.py)

\- Daily at midnight IST: old logs deleted, state pruned, memory freed

\- Log file rotates daily, keeps only 1 backup (logs/ folder never grows)



\## Change settings

All Pine inputs are constants at the top of bot.py (same names/values as your script).

Set `SEND\_LEVELS = False` if you only want "setup found + pair".



\## Trendline breakout (TL Long / TL Short)

Port of the Pine script "EMA 200 + Trendline Breakout Strategy" (TL-RR1.2), same 15m candles.

\- Ascending line = 2 pivot lows (higher low); descending line = 2 pivot highs (lower high). Pivots use 3 bars left / 3 right (confirmed 3 bars late)

\- A line is only created if the 2 pivots are 8-80 candles apart, slope >= 0.005%/bar, no close between them breaks the line by more than 0.15 x ATR, and price is currently on the correct side of it. Only one line per side at a time

\- TL Long: close breaks UP through the descending line. TL Short: close breaks DOWN through the ascending line. Line must be <= 100 bars old

\- No EMA / candle / momentum filters (same as the Pine script)

\- SL = last swing low (long) / swing high (short) -/+ 0.05 x ATR, TP = 1.2R. Tracked and reported like the other models

\- Every break alerts, even if another TL trade is open (Pine alerts are independent of positions)

\- Settings: `ENABLE\_TL\_LONG/SHORT` and the `TL\_\*` constants at the top of bot.py

