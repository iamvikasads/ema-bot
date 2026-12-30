import unittest
from unittest.mock import patch
from sweep import step,crossing
from news_alerts import parse_calendar
class Tests(unittest.TestCase):
    def state(self,d=2):
        return dict(d=d,i=4,ema=100,levels=[dict(price=110,kind='BOS',eligible=True,pending=False,i=1)])
    def advance(self,s,h,l,c,event=None):
        def fake(st,*args): st['i']+=1; return event
        with patch('sweep.structure_step',side_effect=fake): return step(s,h,l,c)
    def test_s1(self):
        s=self.state(); self.assertEqual(self.advance(s,115,109,112),[('Bullish sweep',110,'S1 BOS')])
    def test_s2(self):
        s=self.state(); self.assertEqual(self.advance(s,112,105,108),[]); self.assertEqual(self.advance(s,115,107,112),[('Bullish sweep',110,'S2 BOS')])
    def test_bear(self):
        s=self.state(1); s['ema']=120; self.assertEqual(self.advance(s,112,105,108),[('Bearish sweep',110,'S1 BOS')])
    def test_reset(self):
        s=self.state(); self.advance(s,112,105,108); self.advance(s,100,90,95); self.advance(s,115,105,112); self.assertFalse(s['levels'][0]['eligible']); self.assertTrue(s['next_bos'])
    def test_choch(self):
        s=self.state(); self.advance(s,112,105,108); self.advance(s,115,107,112,('Bearish CHoCH',105)); self.assertEqual(len(s['levels']),1); self.assertFalse(s['levels'][0]['pending'])
    def test_cross(self):
        self.assertTrue(crossing(99,101,100,'up')); self.assertFalse(crossing(99,100,100,'up')); self.assertTrue(crossing(101,99,100,'down'))
    def test_bos_eligibility(self):
        s=self.state(); s['next_bos']=True; self.advance(s,115,111,112,('Bullish BOS',111)); self.advance(s,118,115,117,('Bullish BOS',115)); self.assertTrue(s['levels'][-2]['eligible']); self.assertFalse(s['levels'][-1]['eligible'])
    def test_news(self):
        self.assertEqual(len(parse_calendar([dict(country='USD',impact='High',title='CPI',date='2026-12-30T08:30:00-05:00'),dict(country='EUR',impact='High',title='Other',date='2026-12-30T08:30:00-05:00')])),1)
if __name__=='__main__': unittest.main()
