# BTC & Gold Market Alert Bot
Telegram only. BTCUSDT spot and XAUUSDT futures, confirmed 15-minute candles. V3 structure/sweep logic, EMA35 reset, BOS/CHoCH, manual one-shot price crossings, 09:00 IST heartbeat and Forex Factory USD high-impact reminders.

## Upgrade existing Oracle VM
Back up the existing project and state before replacing files. Stop the service before installing. Keep `.env` private; rotate exposed tokens. The new `alert_state.json` is separate from old `state.json`; old alerts are not migrated. Recreate them using the new buttons. Old Discord settings in `.env` are ignored and can be removed. Remove old Discord/strategy source files if copying over an existing directory.

```sh
sudo systemctl stop ema-bot
cd ~/ema_bot
# Copy the new package files here, preserving .env
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest -v test_alerts
sudo cp ema-bot.service /etc/systemd/system/ema-bot.service
sudo systemctl daemon-reload
sudo systemctl enable --now ema-bot
sudo journalctl -u ema-bot -n 50 --no-pager
```
Use `/start` in Telegram. `/alerts` lists IDs, `/cancel ID` removes one, `/cancel` cancels input, `/status` shows feed age, `/news` shows today's calendar. Price alerts trigger on either direction of confirmed close crossing. Trend snapshots use independent CHoCH structure on 15m, 1h and 4h, sent at startup and on changes. Initial warm-up replays up to 1000 closed candles without sending historical signals. Later missed candles are replayed in order. Gold futures can differ from broker spot gold. Verify both API feeds from VM and compare with TradingView before relying on alerts. News feed is refreshed hourly; outages may cause missed reminders. Telegram delivery is at-least-once; a crash after sending but before saving may duplicate a message.

## Storage
Weekly cleanup Monday 00:05 IST (or next running cycle) removes expired rotated logs, Python cache files and queued messages older than seven days. Active alerts, structure, credentials and news cache are preserved. Logs rotate at 1 MiB with three backups. Old strategy data and old state are not automatically deleted; inspect and archive them manually. Optional system journal limit: `sudo journalctl --vacuum-size=100M` (affects all system services, not just this bot). No broad VM deletion is performed.
