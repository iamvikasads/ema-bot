"""Offline regression tests: python -m unittest -v test_bot"""
import unittest
from unittest.mock import Mock, patch
import numpy as np
import pandas as pd
import bot
import extras

Q = 900_000
H = 4 * Q

def bars(n=16):
    opens = 1_800_000_000_000 // H * H + np.arange(n, dtype=np.int64) * Q
    c = 100 + np.arange(n, dtype=float)
    return pd.DataFrame(dict(open_time=opens, close_time=opens + Q - 1,
                             open=c-.5, high=c+1, low=c-1, close=c))

def setup_frame(side=1, n=301):
    # Last candle closes at 08:15 IST, inside the old blocked session.
    end = int(pd.Timestamp("2026-12-16 02:45:00", tz="UTC").timestamp() * 1000)
    opens = end - n * Q + np.arange(n, dtype=np.int64) * Q
    o, h, l, c = (np.full(n, x) for x in (105., 105.6, 104.8, 105.))
    o[-1], h[-1], l[-1], c[-1] = 99.5, 106., 99., 105.5
    if side == -1:
        o,h,l,c = 200-o, 200-l, 200-h, 200-c
    return pd.DataFrame(dict(open_time=opens, close_time=opens+Q-1,
        open=o, high=h, low=l, close=c, ema=100., atr=2.,
        adx=20., st=100.-side*3, st_dir=-side,
        htf_close=100.+side*10, htf_ema=100.))

class StrategyTests(unittest.TestCase):
    def test_settings(self):
        self.assertEqual((bot.EMA_LEN,bot.ST_ATR_LEN,bot.ST_FACTOR,bot.ATR_LEN), (20,10,3.,14))
        self.assertEqual((bot.TOUCH_BUFFER_ATR,bot.SETUP_EXPIRY,bot.MIN_BODY_PCT,bot.MIN_RANGE_ATR,bot.CLOSE_STRENGTH_PCT),(.1,3,55.,.5,70.))
        self.assertTrue(bot.USE_ADX and bot.USE_HTF)
        self.assertEqual((bot.ADX_MIN,bot.HTF_EMA_LEN,bot.RR,bot.SL_BUF_ATR,bot.MAX_SL_POINTS),(20.,50,1.2,.1,800.))
        self.assertFalse(any([bot.USE_PREV_BREAK,bot.USE_EMA_SLOPE,bot.ALLOW_BREAK_ENTRY,bot.USE_MAX_SL_PCT,bot.USE_TIME_FILTER]))

    def test_wilder_sma_seed(self):
        r = bot.rma(pd.Series([1.,2.,3.,4.,5.]),3)
        self.assertTrue(np.isnan(r.iloc[:2]).all())
        self.assertAlmostEqual(r.iloc[2],2.)
        self.assertAlmostEqual(r.iloc[3],8/3)

    def test_previous_hour_alignment_and_no_lookahead(self):
        df = bars()
        close, ema = bot.previous_hour_context(df)
        self.assertTrue(close.iloc[:4].isna().all())
        self.assertTrue((close.iloc[4:8] == df.close.iloc[3]).all())
        self.assertTrue((close.iloc[8:12] == df.close.iloc[7]).all())
        self.assertAlmostEqual(ema.iloc[8], df.close.iloc[3] + (2/51)*(df.close.iloc[7]-df.close.iloc[3]))
        changed = df.copy()
        changed.loc[4:7, "close"] += 1000
        changed_close,changed_ema = bot.previous_hour_context(changed)
        pd.testing.assert_series_equal(close.iloc[:8],changed_close.iloc[:8])
        pd.testing.assert_series_equal(ema.iloc[:8],changed_ema.iloc[:8])
        self.assertEqual(changed_close.iloc[8],df.close.iloc[7]+1000)
        incomplete_close,_ = bot.previous_hour_context(df.drop(index=6))
        self.assertTrue(incomplete_close.loc[8:11].isna().all())

    def test_actual_indicator_history_no_lookahead(self):
        df = bars(1000)
        df["close"] += np.sin(np.arange(1000)/9)*5
        df["open"] = df.close - .4
        df["high"] = df.close + 1
        df["low"] = df.close - 1
        full = bot.add_indicators(df.copy())
        prefix = bot.add_indicators(df.iloc[:995].copy())
        cols = ["ema","atr","st","st_dir","adx","htf_close","htf_ema"]
        pd.testing.assert_frame_equal(full.loc[:994,cols],prefix[cols])
        self.assertTrue(np.isfinite(full[cols].iloc[-1]).all())

    def test_long_short_normal_sl_and_rr_for_both_pairs(self):
        for side in (1,-1):
            for symbol in bot.SYMBOLS:
                df = setup_frame(side)
                sig, = bot.evaluate(df,symbol)
                self.assertEqual(sig["side"],"LONG" if side==1 else "SHORT")
                self.assertAlmostEqual(sig["sl"],100.-side*3.2)
                self.assertAlmostEqual(abs(sig["tp"]-sig["entry"])/abs(sig["entry"]-sig["sl"]),1.2)
                self.assertNotIn("soft",sig)
                # > 1 ATR from EMA and >1.7% SL both allowed by new Pine.
                self.assertGreater(abs(sig["entry"]-100),2.)
                self.assertGreater(abs(sig["entry"]-sig["sl"])/sig["entry"]*100,1.7)

    def test_htf_filter(self):
        for side in (1,-1):
            for wrong_htf in (100.-side*10,100.,np.nan):
                df=setup_frame(side)
                df.loc[df.index[-1],"htf_close"]=wrong_htf
                self.assertEqual(bot.evaluate(df,"BTCUSDT"),[])

    def test_adx_filter(self):
        df=setup_frame()
        df.loc[df.index[-1],"adx"]=19.99
        self.assertEqual(bot.evaluate(df,"BTCUSDT"),[])

    def test_no_cross_only_entry(self):
        df=setup_frame()
        df.loc[df.index[-2],["open","high","low","close"]]=[99.,99.2,98.8,99.]
        self.assertEqual(bot.evaluate(df,"BTCUSDT"),[])

    def test_requires_exact_touch(self):
        df=setup_frame()
        df.loc[df.index[-1],["open","low"]]=[100.2,100.1]
        self.assertEqual(bot.evaluate(df,"BTCUSDT"),[])

    def test_maximum_sl_points(self):
        for symbol in bot.SYMBOLS:
            df=setup_frame()
            df.loc[df.index[-1],"st"]=-800
            self.assertEqual(bot.evaluate(df,symbol),[])

    def test_scan_message_and_dedup(self):
        df=setup_frame()
        state={"trades":[],"signals_today":{}}
        with patch.object(bot,"fetch_candles",return_value=df), patch.object(bot,"add_indicators",side_effect=lambda x:x), patch.object(bot,"extra_scan"), patch.object(bot,"save_state"), patch.object(bot,"send_telegram",return_value=True) as send:
            bot.scan_symbol("BTCUSDT",state)
            bot.scan_symbol("BTCUSDT",state)
        self.assertEqual(len(state["trades"]),1)
        self.assertNotIn("soft",state["trades"][0])
        self.assertEqual(send.call_count,1)
        msg=send.call_args.args[0]
        self.assertIn("Entry:",msg)
        self.assertIn("SL:",msg)
        self.assertIn("TP:",msg)
        self.assertNotIn("Test signal:",msg)

    def test_existing_v10_trade_soft_stop_retained(self):
        df=bars(2)
        df.loc[1,["open","high","low","close"]]=[100.,101.,94.,95.]
        existing={"id":"old","symbol":"BTCUSDT","side":"LONG","model":bot.MODEL_LONG,
                  "status":"OPEN","entry":100.,"sl":90.,"soft":96.,"tp":112.,
                  "open_time":int(df.open_time.iloc[0]),"entry_time":int(df.close_time.iloc[0])+1,"rr":1.2}
        new={**existing,"id":"new"}
        new.pop("soft")
        state={"trades":[existing,new]}
        with patch.object(bot,"send_telegram"), patch.object(bot,"save_state"):
            bot.check_open_trades("BTCUSDT",df,state)
        self.assertEqual(existing["status"],"SL")
        self.assertEqual(new["status"],"OPEN")

class TelegramTests(unittest.TestCase):
    def poll(self, state, text):
        u={"update_id":state.get("tg_offset",0),"message":{"text":text,"chat":{"id":123,"type":"private"}}}
        response=Mock()
        response.json.return_value={"ok":True,"result":[u]}
        with patch.object(extras.requests,"get",return_value=response), patch.object(extras,"send",return_value=True) as send:
            extras.telegram_poll(state,"fake-token",["123"],Mock())
        return send.call_args.args[2]

    def test_short_price_prompt_and_save(self):
        state={}
        self.assertEqual(self.poll(state,"BTC Price Alert"),"/cancel")
        self.assertEqual(state["price_pending"]["123"],"BTCUSDT")
        self.assertIn("Alert set at 95000",self.poll(state,"95000"))
        self.assertEqual(state["price_alerts"]["123"][0]["price"],95000.)
        self.assertEqual(self.poll(state,"ETH Price Alert"),"/cancel")
        self.poll(state,"/cancel")
        self.assertNotIn("123",state["price_pending"])
        self.assertEqual(len(state["price_alerts"]["123"]),1)

    def test_price_crossing_once(self):
        df=bars(2)
        df.loc[0,"close"]=94
        df.loc[1,"close"]=96
        end=int(df.close_time.iloc[-1])+1
        alert={"symbol":"BTCUSDT","price":95.,"created":end-Q}
        state={"price_alerts":{"123":[alert]}}
        with patch.object(extras.time,"time",return_value=end/1000+5),patch.object(extras,"structure_events",return_value=[]),patch.object(extras,"send",return_value=True) as send:
            extras.scan_extras("BTCUSDT",df,state,"fake",["123"],Mock())
            extras.scan_extras("BTCUSDT",df,state,"fake",["123"],Mock())
        self.assertEqual(send.call_count,1)
        self.assertIn("Crossed above 95",send.call_args.args[2])
        self.assertEqual(state["price_alerts"]["123"],[])

if __name__ == "__main__":
    unittest.main()
