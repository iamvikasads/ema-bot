"""BTC-only strategy profiles, new schedule, migration and Discord routing."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
import pandas as pd

import bot
import extras
import discord_alerts as discord
import news_alerts
from test_bot import bars, setup_frame, Q

class MultiTests(unittest.TestCase):
    def test_schedule(self):
        self.assertEqual(bot.due_intervals(900), ["15m", "5m"])
        self.assertEqual(bot.due_intervals(1200), ["5m"])
        self.assertEqual(bot.due_intervals(1500), ["5m"])
        self.assertEqual(bot.due_intervals(1800), ["15m", "5m"])
        with patch.object(bot, "scan_interval") as scan:
            bot.run_scan(900, {})
            self.assertEqual([c.args[0] for c in scan.call_args_list], ["15m","5m"])
        with patch.object(bot.time,"time",return_value=1010):
            self.assertEqual(bot.next_scan_ts(),1205)

    def test_5m_hourly_filter_only_uses_previous_complete_hour(self):
        df=bars(36)
        starts = int(df.open_time.iloc[0]) + np.arange(36) * 300_000
        df["open_time"] = starts
        df["close_time"] = starts + 300_000 - 1
        close, ema = bot.previous_hour_context(df, interval="5m")
        self.assertTrue(close.iloc[:12].isna().all())
        self.assertTrue((close.iloc[12:24] == df.close.iloc[11]).all())
        self.assertTrue((close.iloc[24:] == df.close.iloc[23]).all())
        changed=df.copy()
        changed.loc[24:,"close"] += 10000
        changed_close, changed_ema = bot.previous_hour_context(changed, interval="5m")
        pd.testing.assert_series_equal(close,changed_close)
        pd.testing.assert_series_equal(ema,changed_ema)
        incomplete,_=bot.previous_hour_context(df.drop(index=15),interval="5m")
        self.assertTrue(incomplete.loc[24:].isna().all())

    def test_independent_tp_sl_and_routing(self):
        df=setup_frame()
        state={"trades":[]}
        with patch.object(bot,"notify"), patch.object(bot,"save_state"):
            for profile in bot.PROFILES.values():
                bot.scan_profile(profile,df,state)
        a,b,c=state["trades"]
        self.assertEqual(a["tp"]-a["entry"],(b["tp"]-b["entry"])/2)
        # 1R touches TP, 2R remains open, same BTC 5m trade is untouched by 15m.
        row=df.iloc[-1].copy()
        row["open_time"]+=Q
        row["close_time"]+=Q
        row["high"]=a["tp"]+.1
        row["low"]=a["entry"]-.1
        row["close"]=a["tp"]
        later=pd.concat([df,pd.DataFrame([row])],ignore_index=True)
        with patch.object(bot,"enqueue",return_value=True) as enqueue, patch.object(bot,"send_telegram") as tg, patch.object(bot,"save_state"):
            bot.check_open_trades("BTCUSDT",later,state,"15m")
        self.assertEqual([t["status"] for t in (a,b,c)],["TP","OPEN","OPEN"])
        self.assertEqual(a["r"],1)
        self.assertEqual([x.args[0] for x in enqueue.call_args_list],["15M_1R","TRADES"])
        tg.assert_called_once()
        later.loc[later.index[-1],"high"]=b["tp"]+.1
        with patch.object(bot,"enqueue"), patch.object(bot,"send_telegram"), patch.object(bot,"save_state"):
            bot.check_open_trades("BTCUSDT",later,state,"15m")
        self.assertEqual(b["r"],2)
        self.assertEqual(c["status"],"OPEN")

    def test_5m_short_stop_and_15m_remain_independent(self):
        df=setup_frame(side=-1)
        ends=int(df.close_time.iloc[-1])+1
        starts=ends-len(df)*300_000+np.arange(len(df))*300_000
        df["open_time"]=starts
        df["close_time"]=starts+300_000-1
        state={"trades":[]}
        with patch.object(bot,"notify"),patch.object(bot,"save_state"):
            bot.scan_profile(bot.PROFILES["5M"],df,state)
        five=state["trades"][0]
        self.assertEqual(five["side"],"SHORT")
        fifteen={**five,"id":"different-profile","profile":"15M_2R","interval":"15m"}
        state["trades"].append(fifteen)
        row=df.iloc[-1].copy()
        row["open_time"]+=300_000
        row["close_time"]+=300_000
        row["high"]=five["sl"]+1
        row["low"]=five["tp"]-1
        later=pd.concat([df,pd.DataFrame([row])],ignore_index=True)
        with patch.object(bot,"enqueue") as en,patch.object(bot,"send_telegram"),patch.object(bot,"save_state"):
            bot.check_open_trades("BTCUSDT",later,state,"5m")
        self.assertEqual(five["status"],"SL")
        self.assertEqual(five["r"],-1)
        self.assertEqual(fifteen["status"],"OPEN")
        self.assertEqual([c.args[0] for c in en.call_args_list],["5M","TRADES"])

    def test_discord_failure_does_not_prevent_telegram_or_vice_versa(self):
        for discord_result,tg_result in [(False,True),(True,False),(False,False)]:
            with patch.object(bot,"enqueue",return_value=discord_result) as en,patch.object(bot,"send_telegram",return_value=tg_result) as tg:
                self.assertEqual(bot.notify("GENERAL","hello","id"),discord_result or tg_result)
            en.assert_called_once_with("GENERAL","hello","id")
            tg.assert_called_once_with("hello")

    def test_5m_scan_does_not_invoke_15m_features(self):
        df=bars(360)
        opens=int(df.open_time.iloc[0])+np.arange(len(df))*300_000
        df["open_time"]=opens
        df["close_time"]=opens+300_000-1
        end=int(df.close_time.iloc[-1])+1
        with patch.object(bot,"fetch_candles",return_value=df) as fetch, patch.object(bot,"add_indicators",side_effect=lambda d,**kw:d) as indicators, patch.object(bot,"check_open_trades"), patch.object(bot,"scan_profile") as scan, patch.object(bot,"extra_scan") as extra, patch.object(bot,"update_btc_trends") as trend:
            bot.scan_interval("5m",{"trades":[]},end)
            bot.scan_interval("5m",{"trades":[]},end+300_000) # stale
        self.assertEqual(fetch.call_count,2)
        indicators.assert_called_once()
        self.assertEqual(indicators.call_args.kwargs["interval"],"5m")
        scan.assert_called_once()
        self.assertEqual(scan.call_args.args[0].key,"5M")
        extra.assert_not_called()
        trend.assert_not_called()

    def test_migration_and_reports(self):
        legacy={"id":"old","symbol":"BTCUSDT","model":bot.MODEL_LONG,"rr":1.1,"tp":111,"status":"OPEN"}
        eth={**legacy,"symbol":"ETHUSDT"}
        btc1={**legacy,"id":"old1","rr":1.0}
        state={"trades":[legacy,eth,btc1],"price_alerts":{"5":[{"symbol":"BTCUSDT"}]},"btc_trend":{"x":1}}
        bot.upgrade_state(state)
        self.assertEqual([t["profile"] for t in state["trades"]],["LEGACY","15M_1R"])
        self.assertEqual(state["trades"][0]["tp"],111)
        self.assertEqual(state["btc_trend"],{"x":1})
        self.assertEqual(len(state["price_alerts"]["5"]),1)
        text="\n".join(bot.profile_report_lines([],[]))
        self.assertIn("15M 1:1",text)
        self.assertIn("15M 1:2",text)
        self.assertIn("5M 1:1",text)

    def test_bos_and_price_mirror_once_per_event_key(self):
        df=bars(2)
        df.loc[0,"close"]=94
        df.loc[1,"close"]=96
        end=int(df.close_time.iloc[-1])+1
        state={"price_alerts": {chat:[{"symbol":"BTCUSDT","price":95,"direction":"up","created":end-Q}] for chat in ("1","2")}}
        send=Mock(return_value=True)
        with patch.object(extras.time,"time",return_value=end/1000+5), patch.object(extras,"structure_events",return_value=[(1,"Bullish BOS",95)]), patch.object(extras,"send",return_value=True):
            extras.scan_extras("BTCUSDT",df,state,"fake",["1","2"],Mock(),send)
            extras.scan_extras("BTCUSDT",df,state,"fake",["1","2"],Mock(),send)
        self.assertEqual([c.args[0] for c in send.call_args_list],["BOS","ALERTS","ALERTS"])
        self.assertEqual(send.call_args_list[1].args[2],send.call_args_list[2].args[2])
        self.assertEqual(state["price_alerts"],{"1":[],"2":[]})

class TelegramRoutingTests(unittest.TestCase):
    def test_real_entry_router_sends_only_1r_to_telegram(self):
        state={"trades":[]}
        df=setup_frame()
        with patch.object(bot,"enqueue",return_value=True) as en, patch.object(bot,"send_telegram",return_value=True) as tg, patch.object(bot,"save_state"):
            for profile in bot.PROFILES.values():
                bot.scan_profile(profile, df, state)
        self.assertEqual(len(state["trades"]),3)
        self.assertEqual([c.args[0] for c in en.call_args_list],list(bot.PROFILES))
        tg.assert_called_once()
        self.assertIn("15M 1:1",tg.call_args.args[0])
        self.assertNotIn("15M 1:2",tg.call_args.args[0])
        self.assertNotRegex(tg.call_args.args[0],r"(?<!\d)5M 1:1")

    def test_trade_results_and_expiry_only_1r_to_telegram(self):
        for result in ("TP","SL","EXPIRED"):
            for key in (*bot.PROFILES,"LEGACY"):
                t={"id":key,"profile":key,"status":result}
                with patch.object(bot,"enqueue",return_value=True) as en, patch.object(bot,"send_telegram") as tg:
                    bot.trade_update(t,"result")
                expected=[key,"TRADES"] if key in bot.PROFILES else ["TRADES"]
                self.assertEqual([c.args[0] for c in en.call_args_list],expected)
                self.assertEqual(tg.call_count,int(key=="15M_1R"))

    def test_reports_filter_counts_open_trades_and_results(self):
        day=bot.date(2026,12,25)
        start,_=bot.day_range(day,day+bot.timedelta(days=1))
        common={"symbol":"BTCUSDT","side":"LONG","model":bot.MODEL_LONG,
                "entry_time":start+1000,"entry":100,"sl":90,"tp":110}
        state={"trades":[
            {**common,"id":"a","profile":"15M_1R","status":"TP","close_time":start+10000,"r":1.},
            {**common,"id":"b","profile":"15M_2R","status":"TP","close_time":start+10000,"r":2.},
            {**common,"id":"c","profile":"5M","status":"OPEN","close_time":None,"r":None}]}
        for report in (bot.daily_report,bot.weekly_report):
            dc=report(state,day)
            tg=report(state,day,[bot.TELEGRAM_PROFILE])
            self.assertIn("15M 1:1",tg)
            self.assertNotIn("15M 1:2",tg)
            self.assertNotRegex(tg,r"(?<!\d)5M 1:1")
            self.assertIn("+1.00R",tg)
            self.assertIn("+3.00R",dc)
            self.assertIn("15M 1:2",dc)
            self.assertRegex(dc,r"(?<!\d)5M 1:1")
            self.assertIn("Trades closed: 1",tg)
            self.assertIn("Trades closed: 2",dc)
        self.assertIn("Open trades now: 0",bot.daily_report(state,day,[bot.TELEGRAM_PROFILE]))
        self.assertIn("Open trades now: 1",bot.daily_report(state,day))
        self.assertIn("Still open: 0",bot.weekly_report(state,day,[bot.TELEGRAM_PROFILE]))
        self.assertEqual(len(state["trades"]),3)

    def test_report_dispatch_uses_distinct_payloads(self):
        state={"trades":[],"last_daily":"","last_weekly":""}
        with patch.object(bot,"enqueue",return_value=True) as en, patch.object(bot,"send_telegram",return_value=True) as tg, patch.object(bot,"save_state"), patch.object(bot,"weekly_cleanup"):
            bot.check_reports(state)
        self.assertEqual(en.call_count,2)
        self.assertEqual(tg.call_count,2)
        for c in en.call_args_list:
            self.assertIn("15M 1:2",c.args[1])
            self.assertRegex(c.args[1],r"(?<!\d)5M 1:1")
        for c in tg.call_args_list:
            self.assertIn("15M 1:1",c.args[0])
            self.assertNotIn("15M 1:2",c.args[0])
            self.assertNotRegex(c.args[0],r"(?<!\d)5M 1:1")

    def test_heartbeat_counts_only_telegram_profile(self):
        now=bot.datetime.now(bot.TZ)
        day=now.date()
        start,_=bot.day_range(day,day+bot.timedelta(days=1))
        state={"trades":[{"profile":p,"status":"OPEN","entry_time":start} for p in bot.PROFILES],
               "signals_today":{day.isoformat():3},"hb_sent":{}}
        with patch.object(bot,"HEARTBEAT_TIMES",["00:00"]), patch.object(bot,"enqueue",return_value=True) as en, patch.object(bot,"send_telegram",return_value=True) as tg, patch.object(bot,"save_state"):
            bot.check_heartbeat(state)
        self.assertIn("Setups today: 3",en.call_args.args[1])
        self.assertIn("Open trades: 3",en.call_args.args[1])
        self.assertIn("Setups today: 1",tg.call_args.args[0])
        self.assertIn("Open trades: 1",tg.call_args.args[0])

    def test_shared_alerts_remain_telegram_enabled(self):
        for route in ("GENERAL","ALERTS","BOS","NEWS"):
            with patch.object(bot,"enqueue",return_value=True) as en, patch.object(bot,"send_telegram") as tg:
                bot.notify(route,"shared")
            en.assert_called_once()
            tg.assert_called_once_with("shared")

class DiscordTests(unittest.TestCase):
    def setUp(self):
        self.env=patch.dict(os.environ,{"DISCORD_ENABLED":"true","DISCORD_WEBHOOK_15M_1R":"https://discord.com/api/webhooks/123/fake_token","DISCORD_WEBHOOK_NEWS":"https://discord.com/api/webhooks/456/fake_token"},clear=True)
        self.env.start()
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"outbox.sqlite3"

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_only_approved_url(self):
        self.assertTrue(discord.enabled("15M_1R"))
        with patch.dict(os.environ,{"DISCORD_WEBHOOK_15M_1R":"https://untrusted.example/api/webhooks/123/fake_token"}):
            self.assertFalse(discord.enabled("15M_1R"))

    def test_queue_dedup_retry_and_success(self):
        with patch.object(discord.time,"time",return_value=100):
            self.assertTrue(discord.enqueue("15M_1R","hello","event",self.path))
            self.assertTrue(discord.enqueue("15M_1R","hello","event",self.path))
        with patch.object(discord,"post_part",side_effect=[(False,10),(True,None)]) as post:
            self.assertTrue(discord.drain_one(self.path,100))
            self.assertFalse(discord.drain_one(self.path,109))
            self.assertTrue(discord.drain_one(self.path,110))
            self.assertFalse(discord.drain_one(self.path,111))
        self.assertEqual(post.call_count,2)
        self.assertNotIn(b"fake_token",self.path.read_bytes())

    def test_http_payload_mentions_disabled_and_rate_limit(self):
        response=Mock(status_code=429)
        response.json.return_value={"retry_after":2.5}
        with patch.object(discord.requests,"post",return_value=response) as post:
            self.assertEqual(discord.post_part("15M_1R","@everyone"),(False,2.5))
        self.assertEqual(post.call_args.kwargs["json"]["allowed_mentions"],{"parse":[]})
        self.assertEqual(post.call_args.kwargs["params"],{"wait":"true"})

    def test_unicode_message_split(self):
        message="🟢"*2200+"\n"+"x"*2500
        chunks=discord.parts(message)
        self.assertEqual("".join(chunks),message)
        self.assertTrue(all(len(c.encode("utf-16-le"))//2<=1800 for c in chunks))

    def test_news_discord_separate_destination(self):
        monitor=news_alerts.NewsMonitor(Path(self.tmp.name)/"news.json","token",["1"],discord=True)
        self.assertEqual(monitor.chats,["1","discord:news"])
        with patch.object(discord,"send_now",return_value=True) as send:
            self.assertTrue(monitor.deliver_to("discord:news","message"))
        send.assert_called_once_with("NEWS","message")

if __name__ == "__main__":
    unittest.main()
