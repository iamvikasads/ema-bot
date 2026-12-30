import unittest
from unittest.mock import patch
from trend_alerts import update_trends, FRAMES
from sweep import crossing
class UpdateTests(unittest.TestCase):
    def test_both_directions(self):
        self.assertTrue(crossing(99,101,100)); self.assertTrue(crossing(101,99,100)); self.assertFalse(crossing(99,100,100)); self.assertFalse(crossing(101,102,100))
    def test_start_change_dedupe(self):
        s={}; sent=[]; announced=set(); now=14400000*10
        def fetch(sym,start=None,interval='15m'):
            width=next(w for i,w in FRAMES.values() if i==interval); end=now//width*width
            return [[t,0,110,90,100,0,t+width-1] for t in range(start if start is not None else end-2*width,end,width)]
        def run():
            with patch('trend_alerts.time.time',return_value=now/1000+6): update_trends(s,'BTC',fetch,lambda s,m:sent.append(m),lambda s:None,announced)
        run(); run(); self.assertEqual(len(sent),1)
        now+=900000
        with patch('trend_alerts.structure_step',side_effect=lambda m,*args:m.update(d=2)):
            run(); run()
        self.assertEqual(len(sent),2); self.assertIn('15M — 🟢 Bullish',sent[-1]); self.assertIn('1H — 🟡 Neutral',sent[-1])
        announced.clear(); run(); self.assertEqual(len(sent),3)
