# EMA + Supertrend Telegram Bot — BTC & ETH profiles

BTCUSDT and ETHUSDT, Binance spot, closed 15-minute candles. Alerts only; no real orders.

## Strategy configuration (20 December 2026)

The bot uses separate immutable strategy profiles in bot.py (`BTC_STRATEGY`
and `ETH_STRATEGY`), based on the input defaults in the two supplied Pine files
BTC_EMA_ST_Base_V1(2).pine and ETH_EMA_ST_Base_V1(2).pine. If custom chart
input overrides exist, they are not included here.

| Setting | BTCUSDT | ETHUSDT |
|---|---|---|
| EMA | 20 | 20 |
| Supertrend ATR length / factor | 10 / 3 | 10 / 3 |
| ATR length | 14 | 14 |
| EMA approach buffer | 0.1 ATR | 0.1 ATR |
| Pullback expiry | 3 candles | 3 candles |
| Minimum body / range / close strength | 55% / 0.5 ATR / 70% | Same |
| EMA slope (5 candles) | Off | On |
| Pullback previous candle breakout | Off | On |
| Pullback ADX (14,14) minimum | 20 | 20 |
| Pullback previous closed 1H EMA 50 | On | On |
| Allow EMA break entries | On | On |
| EMA break previous candle breakout | On | On |
| EMA break ADX (14,14) minimum | 25 | 25 |
| EMA break previous closed 1H EMA 50 | Off | On |
| Risk reward | 1:1.1 | 1:1.1 |
| SL beyond Supertrend | 0.1 ATR | 0.1 ATR |
| Maximum SL | 800 price points | 800 price points |
| Maximum SL percentage filter (2%) | Off | Off |
| IST time filter (08:00–12:30, based on candle close) | On | On |

Both models use their own previous-candle, ADX, and higher-timeframe filters.
A pullback setup is armed when price approaches EMA from the trend side;
it expires after three bars or invalidation. EMA break entry requires the
previous close at or across EMA and the current close on the trend side.
Both models require an exact EMA touch on the signal or preceding candle,
strong candle confirmation, and the matching Supertrend direction. ETH
also requires the directional EMA slope for both models. If both models
qualify, one alert is sent, not two. The signal includes the entry model.
Only one open trade per pair is tracked. The 1H filter uses the previous
completed hour at the signal candle's **opening** time, matching the
non-repainting Pine request; no additional market fetch is needed.

The IST time filter blocks new EMA/ST entries with candle close from
08:00 inclusive to 12:30 exclusive. It does not pause BOS/CHoCH, price
alerts, news, trend updates, scans, or SL/TP monitoring. Both supplied
Pine scripts use the same 800-point cap (no minimum SL filter beyond
the existing 0.01 tick assumption); no ETH-specific cap was invented.

New trades use a single normal SL and TP. Saved trades retain their
original levels and report categories, including previous V10 soft
stops until closed. The existing $30 risk-based quantity calculation
(including estimated fees) remains unchanged. Reports use R before
fees. This is simulated signal tracking; both SL and TP in one candle
are counted as SL. The BTC trend dashboard uses independent CHoCH market
structure, not EMA, Supertrend, ADX or strategy entry filters.

## Telegram features retained

- Bullish and bearish BOS/CHoCH alerts (existing logic).
- Four BTC-only manual price alerts: **BTC Break Up Alert**,
  **BTC Break Down Alert**, **BTC Bullish Liquidity Sweep**, and
  **BTC Bearish Liquidity Sweep**. Send /start or /menu in a configured private
  chat to refresh the keyboard, then select a button. The bot replies only
  with /cancel. Enter a positive numeric price to save, or /cancel to exit.
- Break Up triggers once when the previous 15M close is at or below the
  target and the new confirmed close is strictly above it. Break Down
  does the reverse. Touching the level exactly, intrabar wicks, the wrong
  crossing direction and already being beyond the level do not trigger.
- Bullish Liquidity Sweep: a single confirmed 15M candle opens at or
  above the target, wicks strictly below it, and closes strictly above it.
  Bearish Liquidity Sweep: the candle opens at or below the target,
  wicks strictly above it, and closes strictly below it. These are
  wick-rejection alerts, not multi-candle reclaim setups or body crossings.
- Each alert triggers once. A successful delivery removes only that
  alert; other targets and alert types stay active.
- My Alerts shows each active BTC target with its direction, and Clear My
  Alerts deletes the chat's alerts. Saved legacy BTC either-direction
  alerts are retained with their original behavior and labeled as legacy;
  you may clear them and recreate directional alerts. Existing ETH
  manual price alerts and old pending symbol-only selections are removed
  automatically. ETH EMA/ST and BOS/CHoCH signals are unchanged.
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

The classification now uses the existing close-based CHoCH/BOS structure
engine with lookback 10 independently on each timeframe:
- A confirmed bullish CHoCH sets Bullish until a bearish CHoCH.
- A confirmed bearish CHoCH sets Bearish until a bullish CHoCH.
- BOS events update the structure levels but do not change the trend.
- Neutral means no CHoCH was established in the available initialization
  history, not an ADX-based sideways-market classification.
- Candle wicks alone cannot flip the trend. Forming candles are excluded.

The dashboard is context only; it is not an entry filter. The existing
15M structure notification rules on BTC and ETH are unchanged (the same
engine now supports stateful, incremental operation as well as replay).

- All three statuses are sent together to the configured trading chats
  when any one changes. ETH has no trend digest.
- An initialization-only BTC candle fetch provides the startup overview
  without evaluating strategies. If the next scan is within 30 seconds or
  the startup fetch fails, the next valid regular BTC scan provides it.
- The regular scanner remains at 15-minute candle close plus five seconds.
  Complete 1H/4H candles are aggregated from the same BTC 15m history on
  exchange UTC boundaries, without separate recurring market requests.
  Each timeframe advances only when a new candle on that timeframe closes.
- Structure levels, direction, last CHoCH time, bounded recent candle
  history and per-chat delivery status are persisted in state.json.
  Each service start sends an initial overview. Normal scans don't resend
  unchanged classifications. The old EMA/ST dashboard cache is replaced
  automatically; other saved settings and trades are retained.
- Initial history is limited to the same 1000 15M bars (about 61 complete
  4H candles). After a prolonged outage or unavailable candles that
  prevent reconstruction, the affected timeframe is initialized from
  available contiguous history instead of guessing missed transitions.
  If no CHoCH is found, it is Neutral; insufficient or stale data defer
  the snapshot. Different initialization histories or chart data may
  give different states from TradingView.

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

Replace bot.py, extras.py, trend_alerts.py, test_bot.py, test_trend.py
and README.md with the new versions. This update includes the separate
BTC/ETH EMA/ST profiles, CHoCH dashboard and all four BTC-only manual price-alert types. Other source
files are unchanged. Commit the six files and push. Leave .env,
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
offline regression tests. These verify both Pine profiles, independent
entry-model filters, long and short entries, IST session boundaries,
stop and TP distances, completed-hour alignment, ADX, no
future-candle leakage, message format, deduplication, directional BTC
price crossings, no wick/equality trigger for breakouts, bullish/bearish
wick sweeps, strict same-candle reclaim, independent one-shot alerts,
legacy migration and compatibility with existing trades. News tests verify USD/High
filtering, IST and DST conversions, reminder timing, cached refresh limits,
restart deduplication, multiple events, retries, group opt-in and stale feeds.
Additional tests verify news digest windows, the separate advance reminder,
complete timeframe aggregation, bullish/bearish CHoCH, continuation BOS,
wick-only tests, persistent trend state, cache migration, startup
behavior, BTC-only routing, and trend-change deduplication.

Binance spot candles, a rolling 1000-bar history, indicator warmup and
intrabar fill assumptions may differ from TradingView chart data and
strategy performance. Live Binance/Telegram integration and exact
TradingView candle-by-candle parity have not been tested.
