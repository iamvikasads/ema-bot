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

def setup_frame(side=1, n=301, cross=False, close_at="2026-12-16 07:15:00"):
    # 12:45 IST: outside the blocked session; prior candles do not qualify.
    end = int(pd.Timestamp(close_at, tz="UTC").timestamp() * 1000)
    opens = end - n * Q + np.arange(n, dtype=np.int64) * Q
    o, h, l, c = (np.full(n, x) for x in (105., 105.3, 104.8, 105.))
    o[-1], h[-1], l[-1], c[-1] = 99.5, 106., 99., 105.5
    ema = np.full(n, 100.)
    ema[:-5] = 99.
    if cross:
        o[-3], h[-3], l[-3], c[-3] = 99., 99.2, 98.8, 99.
        o[-2], h[-2], l[-2], c[-2] = 99.5, 100.1, 98.5, 99.
    if side == -1:
        o,h,l,c,ema = 200-o, 200-l, 200-h, 200-c, 200-ema
    return pd.DataFrame(dict(open_time=opens, close_time=opens+Q-1,
        open=o, high=h, low=l, close=c, ema=ema, atr=2.,
        adx=25. if cross else 20., st=100.-side*3, st_dir=-side,
        htf_close=100.+side*10, htf_ema=100.))

class StrategyTests(unittest.TestCase):
    def test_settings(self):
        btc, eth = bot.BTC_STRATEGY, bot.ETH_STRATEGY
        for cfg in (btc, eth):
            self.assertEqual(cfg.indicators, bot.IndicatorSettings(20,10,3.,14,14,14,50))
            self.assertEqual((cfg.touch_buffer_atr,cfg.setup_expiry,cfg.min_body_pct,cfg.min_range_atr,cfg.close_strength_pct),(.1,3,55.,.5,70.))
            self.assertEqual((cfg.rr,cfg.sl_buffer_atr,cfg.max_sl_points,cfg.max_sl_pct),(1.1,.1,800.,2.))
            self.assertTrue(cfg.allow_ema_break and cfg.use_time_filter)
            self.assertFalse(cfg.use_max_sl_pct)
            self.assertEqual((cfg.block_start,cfg.block_end,cfg.slope_bars),(480,750,5))
            self.assertTrue(cfg.pullback.use_adx and cfg.ema_break.use_adx)
        self.assertEqual(btc.pullback,bot.EntryFilters(False,20.,True))
        self.assertEqual(btc.ema_break,bot.EntryFilters(True,25.,False))
        self.assertEqual(eth.pullback,bot.EntryFilters(True,20.,True))
        self.assertEqual(eth.ema_break,bot.EntryFilters(True,25.,True))
        self.assertFalse(btc.use_ema_slope)
        self.assertTrue(eth.use_ema_slope)
        self.assertIsNot(btc,eth)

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

    def test_long_short_both_models_for_both_pairs(self):
        for side in (1,-1):
            for symbol in bot.SYMBOLS:
                for cross in (False,True):
                    with self.subTest(side=side,symbol=symbol,cross=cross):
                        df = setup_frame(side,cross=cross)
                        sig, = bot.evaluate(df,symbol)
                        self.assertEqual(sig["side"],"LONG" if side==1 else "SHORT")
                        self.assertEqual(sig["entry_model"],"EMA Break" if cross else "EMA Pullback")
                        self.assertAlmostEqual(sig["sl"],100.-side*3.2)
                        self.assertAlmostEqual(abs(sig["tp"]-sig["entry"])/abs(sig["entry"]-sig["sl"]),1.1)
                        self.assertNotIn("soft",sig)
                        self.assertGreater(abs(sig["entry"]-sig["sl"])/sig["entry"]*100,2.)

    def test_htf_filter_is_model_and_symbol_specific(self):
        for side in (1,-1):
            for wrong_htf in (100.-side*10,100.,np.nan):
                for cross in (False,True):
                    df=setup_frame(side,cross=cross)
                    df.loc[df.index[-1],"htf_close"]=wrong_htf
                    self.assertEqual(bot.evaluate(df,"ETHUSDT"),[])
                    self.assertEqual(bool(bot.evaluate(df,"BTCUSDT")),cross)

    def test_combined_models_emit_only_one_signal(self):
        for symbol in bot.SYMBOLS:
            df=setup_frame(cross=True)
            # Previous bar approaches EMA from the trend side and arms
            # pullback, then closes below EMA for the crossover condition.
            df.loc[df.index[-3],["open","high","low","close"]]=[105.,105.3,104.8,105.]
            sig,=bot.evaluate(df,symbol)
            self.assertEqual(sig["entry_model"],"EMA Pullback + EMA Break")
            # A crossover can fail its higher ADX minimum while the
            # independently filtered pullback still qualifies.
            df.loc[df.index[-1],"adx"]=20.
            sig,=bot.evaluate(df,symbol)
            self.assertEqual(sig["entry_model"],"EMA Pullback")

    def test_adx_thresholds(self):
        for symbol in bot.SYMBOLS:
            for cross in (False,True):
                df=setup_frame(cross=cross)
                min_adx=25. if cross else 20.
                df.loc[df.index[-1],"adx"]=min_adx-.01
                self.assertEqual(bot.evaluate(df,symbol),[])
                df.loc[df.index[-1],"adx"]=min_adx
                self.assertTrue(bot.evaluate(df,symbol))

    def test_previous_candle_break_filters(self):
        for side in (1,-1):
            for cross in (False,True):
                df=setup_frame(side,cross=cross)
                df.loc[df.index[-2],("high" if side==1 else "low")]=100.+side*6
                self.assertEqual(bool(bot.evaluate(df,"BTCUSDT")),not cross)
                self.assertEqual(bot.evaluate(df,"ETHUSDT"),[])

    def test_slope_filter_eth_only_both_models_and_sides(self):
        for side in (1,-1):
            for cross in (False,True):
                df=setup_frame(side,cross=cross)
                df["ema"]=100.
                self.assertTrue(bot.evaluate(df,"BTCUSDT"))
                self.assertEqual(bot.evaluate(df,"ETHUSDT"),[])

    def test_requires_exact_touch_and_accepts_previous_touch(self):
        for symbol in bot.SYMBOLS:
            df=setup_frame(cross=True)
            # Previous candle touches EMA; latest candle closes strongly above.
            df.loc[df.index[-1],["open","low"]]=[100.2,100.1]
            self.assertTrue(bot.evaluate(df,symbol))
            df.loc[df.index[-2],"high"]=99.9
            self.assertEqual(bot.evaluate(df,symbol),[])

    def test_ist_filter_uses_close_time_boundaries(self):
        for time,allow in (("02:15",True),("02:30",False),("06:45",False),("07:00",True)):
            for symbol in bot.SYMBOLS:
                for cross in (False,True):
                    df=setup_frame(cross=cross,close_at=f"2026-12-16 {time}:00")
                    self.assertEqual(bool(bot.evaluate(df,symbol)),allow)

    def test_maximum_sl_points(self):
        for symbol in bot.SYMBOLS:
            df=setup_frame()
            df.loc[df.index[-1],"st"]=-800
            self.assertEqual(bot.evaluate(df,symbol),[])

    def test_replay_prevents_second_position_until_exit(self):
        for symbol in bot.SYMBOLS:
            df=setup_frame()
            first=bot.evaluate(df,symbol)[0]
            row=df.iloc[-1].copy()
            row["open_time"]+=Q
            row["close_time"]+=Q
            row["high"]=105.8
            row["close"]=105.7
            row["low"]=99.
            row["open"]=99.5
            row["ema"]=100.1
            extended=pd.concat([df,pd.DataFrame([row])],ignore_index=True)
            self.assertEqual(bot.evaluate(extended,symbol),[])
            self.assertEqual(len(list(bot.iter_signals(extended,symbol))),1)
            # The next candle hits the old TP before close, then qualifies.
            extended.loc[extended.index[-1],["high","close"]]=[first["tp"]+.1,first["tp"]]
            self.assertTrue(bot.evaluate(extended,symbol))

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
        self.assertIn("Entry model: EMA Pullback",msg)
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

    def test_direction_buttons_prompt_and_save(self):
        state={}
        self.assertEqual(extras.MENU["keyboard"][0],["BTC Break Up Alert","BTC Break Down Alert"])
        self.assertEqual(self.poll(state,"BTC Break Up Alert"),"/cancel")
        self.assertEqual(state["price_pending"]["123"],"up")
        self.assertIn("BTC Break Up alert set at 95000",self.poll(state,"95000"))
        self.assertEqual(self.poll(state,"BTC Break Down Alert"),"/cancel")
        self.assertEqual(state["price_pending"]["123"],"down")
        self.assertIn("BTC Break Down alert set at 92000",self.poll(state,"92000"))
        alerts=state["price_alerts"]["123"]
        self.assertEqual([(a["symbol"],a["direction"],a["price"]) for a in alerts],
                         [("BTCUSDT","up",95000.),("BTCUSDT","down",92000.)])
        self.assertIn("BTC Break Up: 95000",self.poll(state,"My Alerts"))
        self.assertIn("BTC Break Down: 92000",self.poll(state,"My Alerts"))
        self.poll(state,"BTC Break Up Alert")
        self.poll(state,"/cancel")
        self.assertNotIn("123",state["price_pending"])
        self.assertEqual(len(alerts),2)

    def test_old_keyboard_and_saved_alerts_migrate(self):
        btc={"symbol":"BTCUSDT","price":95000.,"created":1}
        eth={"symbol":"ETHUSDT","price":3500.,"created":1}
        state={"price_alerts":{"123":[btc,eth]},"price_pending":{"123":"ETHUSDT"}}
        self.assertIn("Choose BTC Break Up Alert",self.poll(state,"ETH Price Alert"))
        self.assertNotIn("123",state["price_pending"])
        self.assertEqual(state["price_alerts"]["123"],[btc])
        self.assertIn("Either Direction (legacy)",self.poll(state,"My Alerts"))
        self.assertIn("Choose BTC Break Up Alert",self.poll(state,"BTC Price Alert"))
        self.assertEqual(len(state["price_alerts"]["123"]),1)

    def scan(self, state, prev, close, symbol="BTCUSDT", sent=True, wick=None,
             structure=None, now_offset=5, opening=None):
        df=bars(2)
        df.loc[0,"close"]=prev
        df.loc[1,"close"]=close
        if wick:
            df.loc[1,["high","low"]]=wick
        if opening is not None:
            df.loc[1,"open"]=opening
        end=int(df.close_time.iloc[-1])+1
        with patch.object(extras.time,"time",return_value=end/1000+now_offset),patch.object(extras,"structure_events",return_value=structure or []),patch.object(extras,"send",return_value=sent) as send:
            extras.scan_extras(symbol,df,state,"fake",["123"],Mock())
            return [call.args[2] for call in send.call_args_list]

    def make_state(self, *directions, symbol="BTCUSDT"):
        end=int(bars(2).close_time.iloc[-1])+1
        return {"price_alerts":{"123":[{"symbol":symbol,"price":95.,"direction":d,"created":end-Q} for d in directions]}}

    def test_up_and_down_independent_one_shot(self):
        state=self.make_state("up","down")
        messages=self.scan(state,94,96)
        self.assertEqual(len(messages),1)
        self.assertIn("BREAK UP ALERT",messages[0])
        self.assertEqual([a["direction"] for a in state["price_alerts"]["123"]],["down"])
        self.assertEqual(self.scan(state,94,96),[])
        messages=self.scan(state,96,94)
        self.assertEqual(len(messages),1)
        self.assertIn("BREAK DOWN ALERT",messages[0])
        self.assertEqual(self.scan(state,96,94),[])

    def test_wrong_direction_already_beyond_equal_and_wicks(self):
        for direction,data in (
            ("up",[(96,94),(96,97),(94,95),(94,94)]),
            ("down",[(94,96),(94,93),(96,95),(96,96)])):
            state=self.make_state(direction)
            for prev,close in data:
                self.assertEqual(self.scan(state,prev,close,wick=(110,80)),[])
                self.assertEqual(len(state["price_alerts"]["123"]),1)
            close=96 if direction=="up" else 94
            self.assertEqual(len(self.scan(state,95,close)),1)
            self.assertEqual(state["price_alerts"]["123"],[])

    def test_sweep_buttons_prompt_persist_and_show_in_my_alerts(self):
        state={}
        self.assertEqual(extras.MENU["keyboard"][1],["BTC Bullish Liquidity Sweep"])
        self.assertEqual(extras.MENU["keyboard"][2],["BTC Bearish Liquidity Sweep"])
        for button,direction,price in (
            ("BTC Bullish Liquidity Sweep","bull_sweep",95000.),
            ("BTC Bearish Liquidity Sweep","bear_sweep",96000.)):
            self.assertEqual(self.poll(state,button),"/cancel")
            self.assertEqual(state["price_pending"]["123"],direction)
            # Simulate a restart between button selection and price entry.
            import json
            state=json.loads(json.dumps(state))
            self.assertIn(f"alert set at {price:g}",self.poll(state,str(price)))
            self.assertEqual(state["price_alerts"]["123"][-1]["direction"],direction)
        listing=self.poll(state,"My Alerts")
        self.assertIn("BTC Bullish Liquidity Sweep: 95000",listing)
        self.assertIn("BTC Bearish Liquidity Sweep: 96000",listing)

    def test_sweep_alerts_are_independent_and_one_shot(self):
        state=self.make_state("up","down","bull_sweep","bear_sweep")
        messages=self.scan(state,96,96,opening=96,wick=(97,94))
        self.assertEqual(len(messages),1)
        self.assertIn("BULLISH LIQUIDITY SWEEP ALERT",messages[0])
        self.assertIn("Swept below 95",messages[0])
        self.assertEqual(self.scan(state,96,96,opening=96,wick=(97,94)),[])
        messages=self.scan(state,94,94,opening=94,wick=(96,93))
        self.assertEqual(len(messages),1)
        self.assertIn("BEARISH LIQUIDITY SWEEP ALERT",messages[0])
        self.assertIn("Swept above 95",messages[0])
        self.assertEqual(self.scan(state,94,94,opening=94,wick=(96,93)),[])
        self.assertEqual([a["direction"] for a in state["price_alerts"]["123"]],["up","down"])

    def test_sweep_requires_strict_wick_and_reclaim_not_body_cross(self):
        bullish_cases=[
            (96,96,97,95), # touches only
            (96,95,97,94), # close at target
            (96,94,97,93), # closes below
            (94,96,97,93), # body crossing up
        ]
        bearish_cases=[
            (94,94,95,93),
            (94,95,96,93),
            (94,96,97,93),
            (96,94,97,93),
        ]
        for direction,cases in (("bull_sweep",bullish_cases),("bear_sweep",bearish_cases)):
            state=self.make_state(direction)
            for opening,close,high,low in cases:
                self.assertEqual(self.scan(state,opening,close,opening=opening,wick=(high,low)),[])
                self.assertEqual(len(state["price_alerts"]["123"]),1)

    def test_sweep_future_created_stale_and_eth_disabled(self):
        state=self.make_state("bull_sweep")
        end=int(bars(2).close_time.iloc[-1])+1
        state["price_alerts"]["123"][0]["created"]=end
        self.assertEqual(self.scan(state,96,96,opening=96,wick=(97,94)),[])
        state["price_alerts"]["123"][0]["created"]=end-Q
        self.assertEqual(self.scan(state,96,96,opening=96,wick=(97,94),now_offset=905),[])
        eth_state=self.make_state("bull_sweep",symbol="ETHUSDT")
        self.assertEqual(self.scan(eth_state,96,96,opening=96,wick=(97,94),symbol="ETHUSDT"),[])

    def test_failed_sweep_delivery_keeps_alert(self):
        state=self.make_state("bear_sweep")
        self.assertEqual(len(self.scan(state,94,94,opening=94,wick=(96,93),sent=False)),1)
        self.assertEqual(len(state["price_alerts"]["123"]),1)
        self.assertEqual(len(self.scan(state,94,94,opening=94,wick=(96,93))),1)
        self.assertEqual(state["price_alerts"]["123"],[])

    def test_saved_legacy_btc_either_crossing(self):
        state=self.make_state("either")
        del state["price_alerts"]["123"][0]["direction"]
        self.assertIn("Crossed above 95",self.scan(state,94,95)[0])
        self.assertEqual(state["price_alerts"]["123"],[])

    def test_eth_price_alerts_disabled_but_structure_retained(self):
        state=self.make_state("up",symbol="ETHUSDT")
        messages=self.scan(state,94,96,symbol="ETHUSDT",structure=[(1,"Bullish BOS",95.)])
        self.assertEqual(len(messages),1)
        self.assertIn("ETHUSDT | 15M | Bullish BOS",messages[0])
        self.assertNotIn("BREAK UP ALERT",messages[0])

    def test_failed_send_retains_alert_and_stale_scan_skipped(self):
        state=self.make_state("up")
        self.assertEqual(self.scan(state,94,96,now_offset=905),[])
        self.assertEqual(len(self.scan(state,94,96,sent=False)),1)
        self.assertEqual(len(state["price_alerts"]["123"]),1)
        self.assertEqual(len(self.scan(state,94,96,sent=True)),1)
        self.assertEqual(state["price_alerts"]["123"],[])

if __name__ == "__main__":
    unittest.main()
