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



## What it does

- Scans 5 seconds after every 15m candle close
- Strategy: EMA + Supertrend V5 only (EMA 20, Supertrend 10/3, ADX 20, EMA break entry, RR 1.2, no time filter)
- One open trade per pair; TP / SL hits are reported
- Heartbeats at 09:00 and 21:00 IST, daily and weekly reports
- Alerts only, no orders are placed

## Change settings

All settings are constants at the top of bot.py.

Max SL: BTCUSDT 800 points, ETHUSDT 1.7% of price (MAX_SL).

## V10 upgrade
Run `python bot.py` with the existing .env. Send /start in a private Telegram chat whose ID is configured in .env. BTC/ETH price alerts are one-shot, either direction, using consecutive closed candle prices. Clear My Alerts removes only your alerts. Stop any other process polling the same token; disable any Telegram webhook first. Market source remains Binance spot. V10 uses screenshot overrides: IST block on, EMA break off, event block off, TP from original stop, S/R widening and close-based soft stop plus hard stop. Quantity uses hard stop. Existing state is retained; old trades retain their original stop. Reports use hard-stop risk as R and exclude fees. Intrabar fills are approximate, with hard stop preferred if both TP and hard stop touch. Rolling 1000-bar replay can differ from TradingView history. No live orders. No live API or TradingView parity test performed.
