# EMA Combined Scanner Bot (BTCUSDT + ETHUSDT, 15m)
Models: V4 Long/Short, V3 Long/Short, Trendline Breakout Long/Short

## 1. Telegram setup (2 min)
1. Open Telegram -> @BotFather -> /newbot -> copy the token.
2. Send any message to your new bot.
3. Open https://api.telegram.org/bot<TOKEN>/getUpdates -> copy `chat.id`.

## 2. Oracle Cloud Free Tier VM
- Create an "Always Free" VM (Ubuntu 22.04/24.04, AMD Micro or ARM Ampere).
- IMPORTANT: choose a NON-US home region (Mumbai / Singapore / Frankfurt etc.).
  Binance blocks US IPs (HTTP 451).
- SSH in, then:

```bash
sudo apt update && sudo apt install -y python3-venv python3-pip
mkdir -p ~/ema_bot && cd ~/ema_bot
# upload bot.py, requirements.txt, .env.example, ema-bot.service here (scp / WinSCP)
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
cp .env.example .env && nano .env        # paste token + chat id
./venv/bin/python bot.py                 # test run, Ctrl+C to stop (you get START and STOP msgs)
```

## 3. Run 24x7 with systemd
```bash
sudo cp ema-bot.service /etc/systemd/system/
# if your Linux user is not "ubuntu", edit User= and paths in the file first
sudo systemctl daemon-reload
sudo systemctl enable --now ema-bot
sudo systemctl status ema-bot
journalctl -u ema-bot -f                 # live logs
```
- `systemctl stop ema-bot`    -> "STOPPED" message
- `systemctl restart ema-bot` -> "STOPPED" then "STARTED"
- VM reboot / crash -> auto-restarts, sends "STARTED"

## What it does
- Scans 5 seconds after every 15m candle close (00, 15, 30, 45 min)
- Setup found -> Telegram: pair, side, model, (entry/SL/TP)
- Heartbeats at 09:00 and 21:00 IST (edit HEARTBEAT_TIMES in bot.py)
- Daily at midnight IST: old logs deleted, state pruned, memory freed
- Log file rotates daily, keeps only 1 backup (logs/ folder never grows)

## Change settings
All Pine inputs are constants at the top of bot.py (same names/values as your script).
Trendline settings are the `TL_*` / `ENABLE_TL_*` constants (same as the KedArc Pine inputs).
Set `SEND_LEVELS = False` if you only want "setup found + pair".
