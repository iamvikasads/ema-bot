# BTC EMA-ST alerts — Telegram + Discord webhooks

This is an alert-only, single Python service for Binance Spot BTCUSDT.
It does not execute trades. No ETH market is fetched or reported.

## Strategies and schedule

| Profile ID | Candle interval | RR | Discord destination |
|---|---|---|---|
| 15M_1R | 15 minutes | 1:1 | btc-15m-1r |
| 15M_2R | 15 minutes | 1:2 | btc-15m-2r |
| 5M | 5 minutes | 1:1 | btc-5m |

Each profile replays the old BTC entry engine and tracks one simulated open
trade independently. The 15M profiles share the same 15M fetch and indicators;
because Pine's position state is replayed independently, subsequent entries
can differ between 1R and 2R after one profile exits. All three profiles retain:

- EMA 20, Supertrend ATR 10/factor 3, ATR 14, ADX 14/smoothing 14.
- Pullback ADX >= 20 and previous confirmed hourly EMA 50 trend filter;
  previous-candle breakout OFF.
- EMA Break enabled, ADX >= 25, previous-candle breakout ON, hourly filter OFF.
- Strict EMA touch on current/previous bar; 0.1 ATR approach buffer, 3-bar expiry,
  55% candle body, 0.5 ATR minimum range, 70% strong-close threshold.
- SL beyond Supertrend by 0.1 ATR, max 800 points, no percentage cap,
  EMA slope OFF. **IST session restriction OFF for all profiles.**
- $30 configured sizing per simulated signal, including estimated entry/SL fees.
  This does not impose an account-wide risk limit; simultaneous profiles may
  each signal. R-reports exclude fees and slippage.

The clock scans 5M at :00/:05/:10... and 15M at :00/:15/:30/:45, five
seconds after the respective candle close. Each due interval uses one
1000-candle fetch plus fallback endpoints only if needed; both 15M profiles
share results. A stale, missing, non-contiguous or malformed candle window is
rejected; the next scheduled scan retries normally. Open trade outcomes are
checked on their own timeframe, and SL wins if both levels were touched in the
same candle. Open trades are not real executions; intrabar fills are estimated.
The 1H filter reconstructs complete UTC hours from each interval, using only
the hour preceding a candle's open; 5M history contains fewer complete hours
than 15M, so warmed-up EMA values/rolling Pine replay can differ from
TradingView. Live indicator parity is not established.

## Routing

Telegram receives **only 15M 1:1 strategy entry/exit alerts and statistics**, plus
BTC market structure, private custom alerts, BTC CHoCH dashboard, heartbeats and
reports. The 15M 2R, 5M, and legacy trade results and profile statistics are
Discord-only; all three profiles continue running as before. Telegram startup
and heartbeat trade counts show only 15M 1R. Discord reports retain all profiles. Custom alert
controls (up/down/bullish sweep/bearish sweep, My Alerts, Clear My Alerts) remain
in authorized private Telegram chats; the prompt is just /cancel. Every
confirmed custom alert is also queued anonymously in the Discord alert channel
when enabled. Anyone with access to that channel can see triggered prices;
there are no Telegram names/chat IDs in Discord alert messages. If multiple
users set the same price/type, Discord dedupes that event by candle/level/type.

| Env webhook route | Channel | Content |
|---|---|---|
| 15M_1R | btc-15m-1r | 15M 1R entries and exits |
| 15M_2R | btc-15m-2r | 15M 2R entries and exits |
| 5M | btc-5m | 5M entries and exits |
| ALERTS | btc-alert-system | Triggered custom price alerts only |
| BOS | btc-bos-15m | 15M BTC BOS and CHoCH |
| NEWS | usd-redfolder-news | USD high-impact reminders and summaries, opt-in |
| TRADES | trade-update | All profile TP/SL updates, daily and weekly reports |
| GENERAL | general | Startup, heartbeat, CHoCH trend changes, status/errors |

BOS/CHoCH, custom alerts and the BTC 15M/1H/4H CHoCH trend dashboard still
use 15M closes only. Trend is sent at startup and when any status changes.
No new market requests are made for those features except the one-time
startup trend fetch. Discord daily/weekly stats show each profile separately; Telegram reports only 15M 1R.
Combined statistics sum simulated profiles and are not real account results.

Existing news worker fetches the Forex Factory calendar once per hour,
sends 15-minute advance USD high-impact reminders and 09:00/21:00 IST
summaries. Its personal Telegram delivery is unchanged. As with Telegram
group sharing, **enable NEWS_SHARE_DISCORD=true only if you have permission
to redistribute the calendar to the server's audience**. No new market
scan is required for news; cache and per-destination deduplication are retained.

## Setup

Install dependencies from requirements.txt. No new Python dependencies needed.
Keep existing .env: add the eight DISCORD_WEBHOOK_* values and
DISCORD_ENABLED=true (see .env.example). Do not upload .env or the actual
webhook URLs. No Discord bot token or channel ID is needed. Incoming webhooks
are send-only; price-alert setting remains in Telegram.

Check config privately:
    python -m discord_alerts
Send one explicit test message per configured channel:
    python -m discord_alerts --test

Only run --test when you are ready for messages to appear in your server.
A valid URL configuration does not prove delivery; --test checks the live
webhooks and reports only route names and status, never full URLs.

Discord non-news messages are queued in discord_outbox.sqlite3 and delivered
by a background thread, with bounded exponential retries for temporary
errors, rate-limit delay, no @everyone mentions, and 24-hour expiry.
Permanent errors are logged; inspect the webhook channel/configuration.
No credentials are stored in the queue. A network failure after Discord
accepts a message may cause a duplicate on retry; this is not an exactly-once
delivery guarantee. News notifications are sent immediately by the
existing time-sensitive worker, with its existing retry windows. Telegram
delivery follows the original bot semantics, and network/API downtime can
still delay or miss alerts.

## Upgrade and state migration

Copy the complete source ZIP contents into the existing Git working tree.
Do not delete your existing .git or .env. The ZIP does not include either,
or state/logs, or the local virtual environment. Keep a backup of state.json
before upgrading if you want to preserve the old bot data. The new bot
retains BTC price alerts and trend history; removes ETH trades from active
tracking/reports; classifies untagged BTC 1:1 trades as 15M_1R, and other
untagged BTC trades as 15M legacy (saved SL/TP unchanged, no new legacy
entries; legacy exits route to trade-update). Existing metadata is upgraded
on startup. If you desire a complete statistics reset, stop the service and
explicitly remove state.json, news_state.json, and discord_outbox.sqlite3
only after deciding to discard that history. Do not delete .env.

Windows CMD (each command separately):
    cd /d "D:\EMA BOT"
    git status
    git add bot.py extras.py trend_alerts.py news_alerts.py discord_alerts.py test_bot.py test_news.py test_trend.py test_multi.py README.md .env.example .gitignore requirements.txt ema-bot.service
    git commit -m "Add BTC 5m and 15m 1R 2R profiles and Discord webhooks"
    git push

Oracle VM:
    cd ~/ema_bot
    sudo systemctl stop ema-bot
    cp -p state.json "state.json.bak.$(date +%Y%m%d-%H%M%S)"   # if it exists
    git pull --ff-only
    ./venv/bin/pip install -r requirements.txt
    DISCORD_ENABLED=false ./venv/bin/python -m unittest -v test_bot test_news test_trend test_multi
    ./venv/bin/python -m discord_alerts
    sudo cp ema-bot.service /etc/systemd/system/ema-bot.service
    sudo systemctl daemon-reload
    sudo systemctl enable --now ema-bot
    sudo systemctl status ema-bot --no-pager
    sudo journalctl -u ema-bot -f

If pull or tests fail, stop and resolve before starting new code. The
service remains on your existing Oracle VM; no extra VM or paid Discord
subscription required. See logs for scan and delivery status. No live
account, Telegram or Discord tokens were used in the offline tests.

## Offline tests

    DISCORD_ENABLED=false python -m unittest -v test_bot test_news test_trend test_multi

Tests cover original BTC strategy/market structure/news/Telegram functionality,
all three profiles, confirmed 5M hourly context, independent tracking/routing,
state migration, stale data, Discord queue dedupe and retries, payloads and
news routing. They do not validate trading profitability or live API delivery.

### Telegram-only 15M 1R routing update

Update only bot.py, test_bot.py, test_trend.py, test_multi.py and README.md.
No state reset, .env edit or new dependencies are needed. Use
`git pull --ff-only` on the VM, run offline tests with Discord disabled for
that command, then restart ema-bot. Existing Discord webhooks and all
strategy settings are unchanged. Startup trend tests explicitly mock
Discord availability; legacy trade tests mock webhook enqueue to avoid
creating fake queue entries while testing with real credentials.
