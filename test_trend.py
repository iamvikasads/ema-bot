"""Offline regression tests for BTC trend-only notifications and scheduling."""
import unittest
from unittest.mock import Mock, patch

import numpy as np
import pandas as pd

import bot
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
    def test_classification(self):
        self.assertEqual(trend.classify_trend(105,100,-1,20),"Bullish")
        self.assertEqual(trend.classify_trend(95,100,1,20),"Bearish")
        self.assertEqual(trend.classify_trend(105,100,1,25),"Neutral")
        self.assertEqual(trend.classify_trend(95,100,-1,25),"Neutral")
        self.assertEqual(trend.classify_trend(105,100,-1,19.9),"Neutral")
        with self.assertRaises(ValueError):
            trend.classify_trend(105,100,-1,np.nan)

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
        df=candles(1000)
        latest=int(df.close_time.iloc[-1])+1
        result=trend.trend_snapshot(df,{},fake_indicators,latest+5000)
        self.assertGreater(len(trend.aggregate_closed(df,FOUR_H)),50)
        self.assertEqual(result["15M"]["close_ms"],latest)
        self.assertEqual(result["1H"]["close_ms"],latest//H*H)
        self.assertEqual(result["4H"]["close_ms"],latest//FOUR_H*FOUR_H)
        self.assertTrue(all(x["status"]=="Bullish" for x in result.values()))

    def test_real_indicator_engine_both_directions(self):
        for side,status in [(1,"Bullish"),(-1,"Bearish")]:
            df=candles(1000,side=side)
            latest=int(df.close_time.iloc[-1])+1
            result=trend.trend_snapshot(df,{},bot.add_indicators,latest+5000)
            self.assertTrue(all(x["status"]==status for x in result.values()))

    def test_higher_timeframe_not_recomputed_until_close(self):
        df=candles(1001)
        latest=int(df.close_time.iloc[-1])+1
        previous_latest=latest-Q
        previous=snapshot_frames({"15M":"Bullish","1H":"Bearish","4H":"Neutral"},previous_latest)
        spy=Mock(side_effect=fake_indicators)
        result=trend.trend_snapshot(df,previous,spy,latest+5000)
        self.assertEqual(spy.call_count,1)
        self.assertEqual(result["1H"]["status"],"Bearish")
        self.assertEqual(result["4H"]["status"],"Neutral")

    def test_update_at_complete_hour_and_four_hour_boundary(self):
        df=candles(1008) # divisible by 16 and 4
        latest=int(df.close_time.iloc[-1])+1
        previous=snapshot_frames({"15M":"Bearish","1H":"Bearish","4H":"Neutral"},latest-Q)
        spy=Mock(side_effect=fake_indicators)
        result=trend.trend_snapshot(df,previous,spy,latest+5000)
        self.assertEqual(spy.call_count,3)
        self.assertEqual(result["1H"]["close_ms"],latest)
        self.assertEqual(result["4H"]["close_ms"],latest)
        self.assertTrue(all(x["status"]=="Bullish" for x in result.values()))

    def test_stale_and_missing_higher_timeframe_rejected(self):
        df=candles(1008)
        latest=int(df.close_time.iloc[-1])+1
        with self.assertRaises(ValueError):
            trend.trend_snapshot(df,{},fake_indicators,latest+Q+5000)
        dropped=df.drop(index=len(df)-4)
        with self.assertRaises(ValueError):
            trend.trend_snapshot(dropped,{},fake_indicators,latest+5000)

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
                trend.update_snapshot(df,state,fake_indicators,stamp+5000,["1","-1002"],pending,deliver,save)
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
            trend.update_snapshot(df,state,fake_indicators,latest+5000,["1","2"],pending,deliver,Mock())
        self.assertEqual([x.args[0] for x in deliver.call_args_list],["1","2","2"])
        self.assertFalse(pending)

    def test_existing_scan_invokes_btc_only_without_new_fetch(self):
        df=candles(1000)
        with patch.object(bot,"fetch_candles",return_value=df) as fetch, patch.object(bot,"add_indicators",side_effect=fake_indicators), patch.object(bot,"extra_scan"), patch.object(bot,"check_open_trades"), patch.object(bot,"evaluate",return_value=[]), patch.object(bot,"update_btc_trends") as update:
            bot.scan_symbol("BTCUSDT",{"trades":[]})
            bot.scan_symbol("ETHUSDT",{"trades":[]})
        self.assertEqual(fetch.call_count,2)
        update.assert_called_once()
        self.assertEqual(bot.SYMBOLS,["BTCUSDT","ETHUSDT"])
        self.assertEqual(bot.INTERVAL_SEC,900)
        self.assertEqual(bot.SCAN_DELAY_SEC,5)

    def test_startup_fetch_requests_only_btc_and_no_strategy_scan(self):
        df=candles(1000)
        pending=set()
        with patch.object(bot,"trend_startup_pending",pending), patch.object(bot,"startup_trend_queue",bot.SimpleQueue()), patch.object(bot,"TELEGRAM_TOKEN","fake"), patch.object(bot,"TELEGRAM_CHAT_IDS",["1","-1002"]), patch.object(bot,"next_scan_ts",return_value=2000), patch.object(bot.time,"time",return_value=1900), patch.object(bot,"fetch_candles",return_value=df) as fetch, patch.object(bot,"scan_symbol") as scan, patch.object(bot.threading,"Thread") as thread, patch.object(bot,"update_btc_trends") as update:
            thread.side_effect=lambda **kw: Mock(start=kw["target"])
            bot.start_btc_snapshot()
            bot.poll_startup_snapshot({})
        fetch.assert_called_once_with("BTCUSDT")
        scan.assert_not_called()
        update.assert_called_once()
        self.assertEqual(pending,{"1","-1002"})

    def test_startup_imminent_scan_uses_regular_scan(self):
        pending=set()
        with patch.object(bot,"trend_startup_pending",pending), patch.object(bot,"TELEGRAM_TOKEN","fake"), patch.object(bot,"TELEGRAM_CHAT_IDS",["1"]), patch.object(bot,"next_scan_ts",return_value=2000), patch.object(bot.time,"time",return_value=1980), patch.object(bot,"fetch_candles") as fetch, patch.object(bot.threading,"Thread") as thread:
            bot.start_btc_snapshot()
        fetch.assert_not_called()
        thread.assert_not_called()
        self.assertEqual(pending,{"1"})

if __name__ == "__main__":
    unittest.main()
