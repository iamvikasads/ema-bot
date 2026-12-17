# EMA + Supertrend V5 Telegram Bot

BTCUSDT and ETHUSDT, Binance spot, closed 15-minute candles. Alerts only; no real orders.

## Strategy configuration (16 December 2026)

Matches the supplied EMA-ST-V5 Pine strategy with screenshot overrides.

| Setting | Value |
|---|---|
| EMA | 20 |
| Supertrend ATR length / factor | 10 / 3 |
| ATR length | 14 |
| EMA approach buffer | 0.1 ATR |
| Pullback expiry | 3 candles |
| Minimum body / candle range / strong close | 55% / 0.5 ATR / 70% |
| Previous candle breakout | Off |
| EMA slope filter (lookback 5) | Off |
| ADX (14,14), minimum 20 | On |
| Previous closed 1H EMA 50 filter | On |
| EMA break entry | Off |
| Risk reward | 1:1.2 |
| SL beyond Supertrend | 0.1 ATR |
| Maximum SL | 800 price points for both BTC and ETH |
| Maximum SL percentage filter (2%) | Off |
| IST time filter (08:00–12:30) | Off |

A buy requires the bullish Supertrend, a valid pullback and exact EMA
touch on the signal or preceding candle, a strong bullish candle closing
above EMA, ADX >= 20, and the previous completed hourly close above its EMA 50.
Sell rules are reversed. The hourly context is computed from complete
groups of 15-minute candles and mapped to the preceding hour by each
15-minute candle's opening time. No extra market fetch is needed for the
hourly filter.

New trades use a single normal SL and TP. V10 S/R widening, extra hard
stop, soft stop and maximum EMA-distance filter are removed. Saved V10
trades retain their original levels, including soft stops, until closed.
The existing $30 risk-based quantity calculation (including estimated
fees) remains unchanged. Reports use R before fees. This is simulated
signal tracking; both SL and TP in one candle are counted as SL.

## Telegram features retained

- Bullish and bearish BOS/CHoCH alerts (existing logic).
- BTC and ETH price alerts, triggered once on either direction of a
  crossing by consecutive 15-minute candle closes; wicks alone do not trigger.
- Send /start or /menu for the keyboard. Select BTC Price Alert or ETH
  Price Alert; the bot replies only with /cancel. Enter the desired positive
  numeric price to save, or send /cancel to exit.
- My Alerts and Clear My Alerts.
- Daily and weekly reports, 09:00 and 21:00 IST heartbeats, periodic cleanup.
- Signal messages no longer include the test-signal disclaimer.

## USD red-folder news reminders

- Uses Forex Factory's weekly calendar JSON export:
  https://nfs.faireconomy.media/ff_calendar_thisweek.json
- Strict filter: country USD and impact High. Other currencies, medium/low
  impact, holidays, explicitly unscheduled events and unlabeled local
  midnight placeholders are ignored.
- Sends a reminder 15 minutes before each timed release, displaying the
  title, scheduled IST date/time and a calendar link. If the bot starts
  during the final 15 minutes, sends a reminder with the remaining time.
  Never sends a new reminder after the scheduled release.
- Dedicated worker checks the cached schedule every 5 seconds without
  changing market scanning, EMA/ST, BOS/CHoCH, or custom price alerts.
  Downloads the weekly calendar at most once per hour, including failed
  attempts. A recent cache can bridge a temporary failure; data older than
  two hours is not used for alerts.
- Successful deliveries are recorded per event and per destination in
  news_state.json, so normal restarts do not duplicate alerts. Failed
  sends can retry every 60 seconds, before the event.
- Enabled by default for configured personal chat IDs. Forex Factory
  restricts republication/redistribution of its calendar data:
  https://www.forexfactory.com/notices
  Group sharing is OFF by default. Only if you have permission to
  distribute the calendar data, set NEWS_SHARE_GROUPS=true in .env.
  Existing trading alerts can still go to your configured groups.
- Set NEWS_ALERTS_ENABLED=false in .env to turn off only news reminders.
  Neither variable is required for the default behavior.

The news feature is informational only: it does not block entries,
change signals, calculate release outcomes or place trades. The feed is
weekly, refreshes may lag and event times can change; near a weekly
rollover or during outages an alert may be missed. Check the calendar
itself for updates. Live access to the feed and Telegram delivery need to
be checked on the VM.

## BTC-only market trend overview

The bot sends a BTCUSDT snapshot once after startup and whenever any of
15M, 1H or 4H changes its confirmed classification. Example:

```text
📊 BTCUSDT — Current market trend

15M — 🟢 Bullish
1H — 🔴 Bearish
4H — 🟡 Neutral
```

The classification uses the existing EMA 20, Supertrend (ATR 10, factor 3)
and ADX (14,14). Bullish = rising-side Supertrend and close above EMA with
ADX >= 20; bearish = red Supertrend and close below EMA with ADX >= 20;
otherwise neutral. This is market context only, not a trading signal or
a modification of strategy filters.

- All three statuses are sent together to the existing configured trading
  chats when any one changes. ETH has no trend digest; its existing trading
  alerts, structure and price alerts remain unchanged.
- An initialization-only BTC candle fetch populates the startup overview
  without evaluating strategies. If the next scan is within 30 seconds or
  the startup fetch fails, the next valid regular BTC scan provides it.
- The regular scanner remains at 15-minute candle close plus five seconds.
  Full 1H/4H candles are aggregated from the same existing BTC 15m history
  on exchange UTC boundaries, with no separate recurring market fetches.
  An HTF classification is updated only on a newly confirmed HTF candle.
- Missing, stale or insufficient data defer the digest until a complete
  valid snapshot can be computed; they do not produce misleading neutral
  signals. The rolling 1000-quarter history gives approximately 60–62
  complete 4H candles, so indicator warmup differences vs long TradingView
  histories are possible. Exact live parity has not been established.
- Latest classifications and per-chat delivery status are persisted in
  state.json. Normal scans do not repeat unchanged statuses. Each service
  start intentionally sends an initial overview.

## News summaries at heartbeat times

The independent news worker sends a separate USD high-impact digest at
09:00 and 21:00 IST, using the existing hourly calendar cache. The morning
digest lists remaining releases for today; the evening digest lists
remaining releases until 09:00 the next day. If a valid cache has no
listed events in the period, it says so; if the feed is unavailable or
stale, it reports that instead. A short 15-minute delivery/restart grace
window applies. Digest and individual 15-minute reminder deduplication
are independent and both persist in news_state.json.

The existing personal/group news permission settings remain unchanged.
Trading heartbeats and the scheduling of the 15-minute market scanner
are unaffected. The weekly feed may omit events beyond its current week.

## Fresh installation

Create a Telegram bot using BotFather and send it /start. Configure the
token and authorized private chat ID(s) in .env (comma separated if multiple).
Never commit this file or credentials.

On Ubuntu, within the project directory:

```bash
sudo apt update && sudo apt install -y python3-venv python3-pip git
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
cp .env.example .env
nano .env
chmod 600 .env
./venv/bin/python -m unittest -v test_bot test_news test_trend
```

On the existing Oracle VM, the project is /home/ubuntu/ema_bot and the
service runs under ubuntu:

```bash
sudo cp ema-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ema-bot
sudo systemctl status ema-bot --no-pager
sudo journalctl -u ema-bot -f
```

Do not run multiple processes using the same Telegram token. The bot polls
Telegram for button/command handling between the scans. Market scanning
starts five seconds after the next scheduled 15-minute close.

## Upgrade an existing installation

Replace bot.py, news_alerts.py, test_news.py, trend_alerts.py, test_trend.py
and README.md with the new versions. Other files are unchanged. Commit
the six updated files and push. Leave .env,
state.json, news_state.json, logs and the virtual environment out of Git. On the VM:

```bash
cd ~/ema_bot
git pull --ff-only
./venv/bin/python -m unittest -v test_bot test_news test_trend
sudo systemctl restart ema-bot
sudo systemctl status ema-bot --no-pager
```

No dependency or service-file changes are required. Preserve state.json
and .env to retain chat credentials, open trade tracking and price alerts.

## Verification and limitations

Run `python -m unittest -v test_bot test_news test_trend` with dependencies installed for the
offline regression tests. These verify screenshot settings, long and short
entries, stop and TP distances, completed-hour alignment, ADX, no
future-candle leakage, message format, deduplication, price-crossing
behavior and compatibility with existing trades. News tests verify USD/High
filtering, IST and DST conversions, reminder timing, cached refresh limits,
restart deduplication, multiple events, retries, group opt-in and stale feeds.
Additional tests verify news digest windows, the separate advance reminder,
complete timeframe aggregation, closed-candle classification, startup
behavior, BTC-only routing, and trend-change deduplication.

Binance spot candles, a rolling 1000-bar history, indicator warmup and
intrabar fill assumptions may differ from TradingView chart data and
strategy performance. Live Binance/Telegram integration and exact
TradingView candle-by-candle parity have not been tested.
