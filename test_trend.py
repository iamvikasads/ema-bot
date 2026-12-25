"""Offline regression tests for BTC trend-only notifications and scheduling."""
import unittest
import json
from unittest.mock import Mock, patch

import numpy as np
import pandas as pd

import bot
import extras
import trend_alerts as trend

Q = trend.QUARTER_MS
H = 4 * Q
FOUR_H = 16 * Q

def candles(n=1000, base=None, side=1):
    start = base if base is not None else 1_800_000_000_000 // FOUR_H * FOUR_H
    opens = start + np.arange(n, dtype=np.int64) * Q
    close = 50000. + side * 10 * np.arange(n)
    return pd.DataFrame(dict(open_time=opens, close_time=opens + Q - 1,
                             open=close-1, high=close+5, low=close-5, close=close))

def fake_indicators(df):
    df["ema"] = df["close"]-1
    df["st_dir"] = -1
    df["adx"] = 25.
    return df

def snapshot_frames(statuses, latest):
    return {key:{"close_ms": latest//width*width,"status":statuses[key]}
            for key,width in trend.FRAMES.items()}

class TrendTests(unittest.TestCase):
    def test_same_structure_engine_bos_and_choch_sequence(self):
        prices = [100]*15+[110]+[109]*5+[112]+[111]*5+[90]+[91]*5+[89]+[120]
        df = pd.DataFrame({"high":np.array(prices)+1,
                           "low":np.array(prices)-1,"close":prices})
        expected = [(15,"Bullish CHoCH",101.),(21,"Bullish BOS",111.),
                    (27,"Bearish CHoCH",108.),(34,"Bullish CHoCH",113.)]
        self.assertEqual(list(extras.structure_events(df)),expected)
        state={}
        result=[]
        for i,row in enumerate(df.itertuples(index=False)):
            event=extras.structure_step(state,row.high,row.low,row.close)
            if event:
                result.append((i,*event))
            # State is JSON serializable at every step.
            state=json.loads(json.dumps(state))
        self.assertEqual(result,expected)
        self.assertLessEqual(len(state["history"]),12)

    def test_aggregation_drops_partial_bucket_and_uses_real_ohlc(self):
        df=candles(18)
        out=trend.aggregate_closed(df,FOUR_H)
        self.assertEqual(len(out),1)
        self.assertEqual(out.close_time.iloc[0],df.close_time.iloc[15])
        self.assertEqual(out.open.iloc[0],df.open.iloc[0])
        self.assertEqual(out.high.iloc[0],df.high.iloc[:16].max())
        self.assertEqual(out.low.iloc[0],df.low.iloc[:16].min())
        self.assertEqual(out.close.iloc[0],df.close.iloc[15])
        self.assertTrue(trend.aggregate_closed(df.drop(index=6),FOUR_H).empty)

    def test_snapshot_uses_confirmed_1h_and_4h_not_incomplete(self):
        df=candles(1000,side=0)
        latest=int(df.close_time.iloc[-1])+1
        result=trend.trend_snapshot(df,{},latest+5000)
        self.assertGreater(len(trend.aggregate_closed(df,FOUR_H)),50)
        self.assertEqual(result["15M"]["close_ms"],latest)
        self.assertEqual(result["1H"]["close_ms"],latest//H*H)
        self.assertEqual(result["4H"]["close_ms"],latest//FOUR_H*FOUR_H)
        self.assertTrue(all(x["status"]=="Neutral" for x in result.values()))

    def test_real_choch_engine_both_directions(self):
        for side,status in [(1,"Bullish"),(-1,"Bearish")]:
            df=candles(1008,side=0)
            df.loc[df.index[-16:],["open","high","low","close"]] += side*100
            latest=int(df.close_time.iloc[-1])+1
            result=trend.trend_snapshot(df,{},latest+5000)
            self.assertTrue(all(x["status"]==status for x in result.values()))
            self.assertTrue(all(x["last_choch_ms"] is not None for x in result.values()))

    def test_higher_timeframe_not_recomputed_until_close(self):
        df=candles(1001,side=0)
        latest=int(df.close_time.iloc[-1])+1
        previous=trend.trend_snapshot(df.iloc[:-1],{},latest-Q+5000)
        # A new 15M CHoCH must not use the live 1H/4H candle.
        df.loc[df.index[-1],["open","high","low","close"]] += 100
        with patch.object(trend,"structure_step",wraps=extras.structure_step) as spy:
            result=trend.trend_snapshot(df,previous,latest+5000)
        self.assertEqual(spy.call_count,1)
        self.assertEqual(result["15M"]["status"],"Bullish")
        self.assertEqual(result["1H"],previous["1H"])
        self.assertEqual(result["4H"],previous["4H"])

    def test_update_at_complete_hour_and_four_hour_boundary(self):
        df=candles(1008,side=0)
        latest=int(df.close_time.iloc[-1])+1
        previous=trend.trend_snapshot(df.iloc[:-1],{},latest-Q+5000)
        df.loc[df.index[-1],["open","high","low","close"]] += 100
        with patch.object(trend,"structure_step",wraps=extras.structure_step) as spy:
            result=trend.trend_snapshot(df,previous,latest+5000)
        self.assertEqual(spy.call_count,3)
        self.assertEqual(result["1H"]["close_ms"],latest)
        self.assertEqual(result["4H"]["close_ms"],latest)
        self.assertTrue(all(x["status"]=="Bullish" for x in result.values()))

    def test_bos_and_wick_do_not_change_status_opposite_choch_does(self):
        df=candles(1040,side=0)
        # Flat -> bullish CHoCH -> continuation BOS -> bearish CHoCH.
        df.loc[1008:1023,["open","high","low","close"]] += 100
        df.loc[1024:1038,["open","high","low","close"]] += 200
        df.loc[1039,["open","high","low","close"]] -= 100
        def at(i,old):
            data=df.iloc[max(0,i-999):i+1]
            return trend.trend_snapshot(data,old,int(data.close_time.iloc[-1])+5001)
        initial=at(1007,{})
        bull=at(1008,initial)
        self.assertEqual(bull["15M"]["status"],"Bullish")
        bos=at(1024,bull)
        self.assertEqual(bos["15M"]["status"],"Bullish")
        self.assertEqual(bos["15M"]["last_choch_ms"],bull["15M"]["last_choch_ms"])
        # A large lower wick cannot flip direction if close holds.
        df.loc[1038,"low"]=49000
        wick=at(1038,bos)
        self.assertEqual(wick["15M"]["status"],"Bullish")
        bear=at(1039,wick)
        self.assertEqual(bear["15M"]["status"],"Bearish")
        self.assertEqual(bear["15M"]["last_choch_ms"],int(df.close_time.iloc[1039])+1)

    def test_rolling_history_preserves_trend_after_choch_leaves_window(self):
        df=candles(2048,side=0)
        df.loc[1008:,["open","high","low","close"]] += 100
        def at(i,old):
            data=df.iloc[max(0,i-999):i+1]
            return trend.trend_snapshot(data,old,int(data.close_time.iloc[-1])+5001)
        prev=at(1023,{})
        self.assertTrue(all(x["status"]=="Bullish" for x in prev.values()))
        stamp=prev["15M"]["last_choch_ms"]
        for i in range(1279,2048,256):
            prev=at(i,json.loads(json.dumps(prev)))
        self.assertEqual(prev["15M"]["last_choch_ms"],stamp)
        self.assertTrue(all(x["status"]=="Bullish" for x in prev.values()))
        self.assertLessEqual(len(prev["15M"]["structure"]["history"]),12)

    def test_old_ema_cache_migrated_without_deleting_other_state(self):
        df=candles(1008,side=0)
        latest=int(df.close_time.iloc[-1])+1
        old=snapshot_frames({"15M":"Bullish","1H":"Bullish","4H":"Bullish"},latest)
        state={"btc_trend":{"frames":old,"sent":{}},
               "trades":[{"id":"old"}],"price_alerts":{"1":[]}}
        deliver=Mock(return_value=True)
        trend.update_snapshot(df,state,latest+5000,["1"],set(),deliver,Mock())
        self.assertEqual(state["btc_trend"]["logic"],trend.LOGIC_VERSION)
        self.assertTrue(all(x["status"]=="Neutral" for x in state["btc_trend"]["frames"].values()))
        self.assertEqual(state["trades"],[{"id":"old"}])
        self.assertEqual(state["price_alerts"],{"1":[]})
        deliver.assert_called_once()

    def test_stale_and_missing_higher_timeframe_rejected(self):
        df=candles(1008)
        latest=int(df.close_time.iloc[-1])+1
        with self.assertRaises(ValueError):
            trend.trend_snapshot(df,{},latest+Q+5000)
        dropped=df.drop(index=len(df)-4)
        with self.assertRaises(ValueError):
            trend.trend_snapshot(dropped,{},latest+5000)

    def test_message_format_and_btc_only(self):
        s=trend.format_snapshot({"15M":"Bullish","1H":"Bearish","4H":"Neutral"})
        self.assertEqual(s,"📊 BTCUSDT — Current market trend\n\n15M — 🟢 Bullish\n1H — 🔴 Bearish\n4H — 🟡 Neutral")
        self.assertNotIn("ETH",s)

    def test_startup_and_changes_only_with_chat_dedupe(self):
        df=candles(1000)
        latest=int(df.close_time.iloc[-1])+1
        state={}
        deliver=Mock(return_value=True)
        save=Mock()
        pending={"1","-1002"}
        statuses={"15M":"Bullish","1H":"Bearish","4H":"Neutral"}
        def update(new_statuses, stamp, restart=False):
            if restart:
                pending.update(["1","-1002"])
            with patch.object(trend,"trend_snapshot",return_value=snapshot_frames(new_statuses,stamp)):
                trend.update_snapshot(df,state,stamp+5000,["1","-1002"],pending,deliver,save)
        update(statuses,latest)
        self.assertEqual(deliver.call_count,2)
        self.assertFalse(pending)
        update(statuses,latest+Q)
        self.assertEqual(deliver.call_count,2)
        changed={**statuses,"1H":"Bullish"}
        update(changed,latest+2*Q)
        self.assertEqual(deliver.call_count,4)
        self.assertIn("4H — 🟡 Neutral",deliver.call_args.args[1])
        update(changed,latest+3*Q,restart=True)
        self.assertEqual(deliver.call_count,6)

    def test_failed_chat_retries_without_duplicate_others(self):
        df=candles(1000)
        latest=int(df.close_time.iloc[-1])+1
        state={}
        deliver=Mock(side_effect=[True,False,True])
        pending={"1","2"}
        for _ in range(2):
            trend.update_snapshot(df,state,latest+5000,["1","2"],pending,deliver,Mock())
        self.assertEqual([x.args[0] for x in deliver.call_args_list],["1","2","2"])
        self.assertFalse(pending)

    def test_existing_scan_invokes_btc_only_without_new_fetch(self):
        df=candles(1000)
        latest=int(df.close_time.iloc[-1])+1
        with patch.object(bot,"fetch_candles",return_value=df) as fetch, patch.object(bot,"add_indicators",side_effect=lambda d,**kw: d), patch.object(bot,"extra_scan") as extra, patch.object(bot,"check_open_trades"), patch.object(bot,"scan_profile") as scan, patch.object(bot,"update_btc_trends") as update:
            bot.scan_interval("15m",{"trades":[]},latest)
        fetch.assert_called_once_with("BTCUSDT","15m")
        update.assert_called_once()
        extra.assert_called_once()
        self.assertEqual([x.args[0].key for x in scan.call_args_list],["15M_1R","15M_2R"])
        self.assertEqual(bot.SYMBOLS,["BTCUSDT"])
        self.assertEqual(bot.INTERVAL_SEC,900)
        self.assertEqual(bot.SCAN_DELAY_SEC,5)

    def test_startup_fetch_requests_only_btc_and_no_strategy_scan(self):
        df=candles(1000)
        pending=set()
        with patch.object(bot,"discord_enabled",return_value=False), patch.object(bot,"trend_startup_pending",pending), patch.object(bot,"startup_trend_queue",bot.SimpleQueue()), patch.object(bot,"TELEGRAM_TOKEN","fake"), patch.object(bot,"TELEGRAM_CHAT_IDS",["1","-1002"]), patch.object(bot,"next_scan_ts",return_value=2000), patch.object(bot.time,"time",return_value=1900), patch.object(bot,"fetch_candles",return_value=df) as fetch, patch.object(bot,"scan_interval") as scan, patch.object(bot.threading,"Thread") as thread, patch.object(bot,"update_btc_trends") as update:
            thread.side_effect=lambda **kw: Mock(start=kw["target"])
            bot.start_btc_snapshot()
            bot.poll_startup_snapshot({})
        fetch.assert_called_once_with("BTCUSDT")
        scan.assert_not_called()
        update.assert_called_once()
        self.assertEqual(pending,{"1","-1002"})

    def test_startup_trend_includes_discord_when_configured(self):
        with patch.object(bot,"TELEGRAM_TOKEN","fake"), patch.object(bot,"TELEGRAM_CHAT_IDS",["1"]), patch.object(bot,"discord_enabled",return_value=True):
            self.assertEqual(bot.trend_destinations(),["1","discord:general"])

    def test_startup_imminent_scan_uses_regular_scan(self):
        pending=set()
        with patch.object(bot,"discord_enabled",return_value=False), patch.object(bot,"trend_startup_pending",pending), patch.object(bot,"TELEGRAM_TOKEN","fake"), patch.object(bot,"TELEGRAM_CHAT_IDS",["1"]), patch.object(bot,"next_scan_ts",return_value=2000), patch.object(bot.time,"time",return_value=2680), patch.object(bot,"fetch_candles") as fetch, patch.object(bot.threading,"Thread") as thread:
            bot.start_btc_snapshot()
        fetch.assert_not_called()
        thread.assert_not_called()
        self.assertEqual(pending,{"1"})

if __name__ == "__main__":
    unittest.main()
