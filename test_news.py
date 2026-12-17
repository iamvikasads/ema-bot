"""Offline tests for USD-only scheduled calendar reminders."""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import news_alerts as news


def event_row(title="Example USD Release", country="USD", impact="High",
              timestamp="2026-12-18T08:30:00-05:00", **extra):
    return dict(title=title, country=country, impact=impact, date=timestamp, **extra)


class NewsParserTests(unittest.TestCase):
    def test_usd_high_only_and_deduplicated(self):
        rows = [event_row(), event_row(), event_row(country="EUR"),
                event_row(impact="Medium"), event_row(impact="Low"),
                event_row(impact="Holiday")]
        events = news.parse_calendar(rows)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["title"], "Example USD Release")

    def test_timestamp_and_ist_display(self):
        event, = news.parse_calendar([event_row()])
        at = datetime.fromisoformat("2026-12-18T13:30:00+00:00").timestamp()
        self.assertEqual(event["at"], at)
        text = news.news_message(event, at-900)
        self.assertIn("07:00 PM IST",text)
        self.assertIn("~15 minutes",text)
        self.assertIn("Forex Factory",text)
        summer, = news.parse_calendar([event_row(timestamp="2026-06-18T08:30:00-04:00")])
        self.assertIn("06:00 PM IST",news.news_message(summer,summer["at"]-900))

    def test_skip_invalid_or_unscheduled(self):
        rows = [event_row(timestamp="2026-12-18"),
                event_row(timestamp="2026-12-18T08:30:00"),
                event_row(timestamp="bad"),
                event_row(timestamp="2026-12-18T00:00:00-05:00"),
                event_row(time="Tentative"),
                event_row(time="All Day"),event_row(title="")]
        self.assertEqual(news.parse_calendar(rows),[])
        with self.assertRaises(ValueError):
            news.parse_calendar({"error":"not a calendar"})

    def test_fetch_export(self):
        response=Mock()
        response.json.return_value=[event_row()]
        with patch.object(news.requests,"get",return_value=response) as get:
            events=news.fetch_calendar()
        self.assertEqual(len(events),1)
        self.assertEqual(get.call_args.args[0],news.CALENDAR_URL)
        response.raise_for_status.assert_called_once()


class NewsMonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"news_state.json"
        self.events=news.parse_calendar([event_row()])
        self.at=self.events[0]["at"]
        self.now=self.at-901
        self.fetch=Mock(return_value=self.events)
        self.deliver=Mock(return_value=True)

    def monitor(self, groups=False, chats=None):
        return news.NewsMonitor(self.path,"fake-token",
                                chats or ["123","-100456"],groups,
                                lambda:self.now,self.fetch,self.deliver)

    def test_alert_at_15_minutes_not_earlier(self):
        m=self.monitor()
        m.tick()
        self.deliver.assert_not_called()
        self.now=self.at-900
        m.tick()
        self.deliver.assert_called_once()
        self.assertEqual(self.deliver.call_args.args[1],"123")
        self.assertIn("~15 minutes",self.deliver.call_args.args[2])

    def test_no_duplicates_after_restart(self):
        self.now=self.at-900
        self.monitor().tick()
        self.now+=5
        self.monitor().tick()
        self.deliver.assert_called_once()
        self.fetch.assert_called_once()

    def test_late_start_no_post_release_alert(self):
        self.now=self.at-5*60
        self.monitor().tick()
        self.assertIn("~5 minutes",self.deliver.call_args.args[2])
        self.deliver.reset_mock()
        self.now=self.at
        self.monitor(chats=["999"]).tick()
        self.deliver.assert_not_called()

    def test_groups_opt_in_only_and_per_chat_dedupe(self):
        self.now=self.at-900
        self.monitor().tick()
        self.monitor(groups=True).tick()
        self.assertEqual([c.args[1] for c in self.deliver.call_args_list],
                         ["123","-100456"])

    def test_hourly_refresh_and_restart_limit(self):
        m=self.monitor()
        m.tick()
        self.now+=news.REFRESH_SECONDS-1
        self.monitor().tick()
        self.fetch.assert_called_once()
        self.now+=1
        self.monitor().tick()
        self.assertEqual(self.fetch.call_count,2)

    def test_failed_delivery_retries_once_per_minute(self):
        self.now=self.at-900
        self.deliver.side_effect=[False,True]
        m=self.monitor()
        m.tick()
        self.now+=5
        m.tick()
        self.deliver.assert_called_once()
        self.now+=55
        m.tick()
        self.assertEqual(self.deliver.call_count,2)
        self.now+=5
        m.tick()
        self.assertEqual(self.deliver.call_count,2)

    def test_refresh_failure_preserves_recent_cache_but_not_stale(self):
        self.now=self.at-2*3600-200
        m=self.monitor()
        m.tick()
        self.fetch.side_effect=requests.ConnectionError("offline")
        self.now=self.at-900
        m.tick() # cache age > 1h, < 2h; refresh fails, recent cache still works
        self.deliver.assert_called_once()
        self.deliver.reset_mock()
        self.now=self.at-1
        self.monitor(chats=["999"]).tick() # cache > 2h old
        self.deliver.assert_not_called()

    def test_rescheduled_event_replaces_old_cache(self):
        self.now=self.at-4000
        m=self.monitor()
        m.tick()
        self.now=self.at-200
        new={"title":self.events[0]["title"],"at":self.at+3600}
        self.fetch.return_value=[new]
        m.tick()
        self.deliver.assert_not_called()
        self.now=new["at"]-900
        m.tick()
        self.deliver.assert_called_once()

    def test_simultaneous_distinct_events_each_alert(self):
        self.now=self.at-900
        self.fetch.return_value=self.events+[{"title":"Another USD release","at":self.at}]
        m=self.monitor()
        m.tick()
        m.tick()
        self.assertEqual(self.deliver.call_count,2)

    def test_failed_download_does_not_spin(self):
        self.now=self.at-900
        self.fetch.side_effect=ValueError("HTML denial")
        self.monitor().tick()
        self.now+=5
        self.monitor().tick()
        self.fetch.assert_called_once()
        self.deliver.assert_not_called()

class NewsDigestTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"news_state.json"
        self.now=self.ts("2026-12-18T08:59:59+05:30")
        self.events=[
            {"title":"Morning already released","at":int(self.ts("2026-12-18T08:00:00+05:30"))},
            {"title":"Evening release","at":int(self.ts("2026-12-18T18:00:00+05:30"))},
            {"title":"Late release","at":int(self.ts("2026-12-18T23:30:00+05:30"))},
            {"title":"Overnight release","at":int(self.ts("2026-12-19T04:00:00+05:30"))},
            {"title":"Tomorrow later","at":int(self.ts("2026-12-19T10:00:00+05:30"))}]
        self.fetch=Mock(return_value=self.events)
        self.deliver=Mock(return_value=True)

    @staticmethod
    def ts(iso):
        return datetime.fromisoformat(iso).timestamp()

    def monitor(self,groups=False):
        return news.NewsMonitor(self.path,"fake",["123","-100456"],groups,
                                lambda:self.now,self.fetch,self.deliver)

    def test_morning_digest_and_individual_reminder_independent(self):
        m=self.monitor()
        m.tick()
        self.deliver.assert_not_called()
        self.now+=1
        m.tick()
        self.deliver.assert_called_once()
        text=self.deliver.call_args.args[2]
        self.assertIn("Evening release",text)
        self.assertIn("Late release",text)
        self.assertNotIn("Morning already released",text)
        self.assertNotIn("Overnight release",text)
        self.assertEqual(self.deliver.call_args.args[1],"123")
        self.monitor().tick()
        self.deliver.assert_called_once()
        self.now=self.ts("2026-12-18T17:45:00+05:30")
        m=self.monitor()
        m.tick()
        self.assertEqual(self.deliver.call_count,2)
        self.assertIn("~15 minutes",self.deliver.call_args.args[2])

    def test_evening_digest_includes_overnight(self):
        self.now=self.ts("2026-12-18T21:00:00+05:30")
        self.monitor().tick()
        text=self.deliver.call_args.args[2]
        self.assertIn("Late release",text)
        self.assertIn("Overnight release",text)
        self.assertNotIn("Evening release",text)
        self.assertNotIn("Tomorrow later",text)

    def test_empty_calendar_and_unavailable_calendar_differ(self):
        self.now=self.ts("2026-12-18T09:00:00+05:30")
        self.fetch.return_value=[]
        self.monitor().tick()
        self.assertIn("No upcoming",self.deliver.call_args.args[2])
        self.path.unlink()
        self.fetch.side_effect=requests.ConnectionError("offline")
        self.monitor().tick()
        self.assertIn("unavailable or outdated",self.deliver.call_args.args[2])
        self.assertNotIn("No upcoming",self.deliver.call_args.args[2])

    def test_digest_group_opt_in_and_retry(self):
        self.now=self.ts("2026-12-18T09:00:00+05:30")
        self.deliver.side_effect=[True,False,True]
        m=self.monitor(groups=True)
        m.tick()
        self.now+=5
        m.tick()
        self.assertEqual(self.deliver.call_count,2)
        self.now+=55
        m.tick()
        self.assertEqual([c.args[1] for c in self.deliver.call_args_list],["123","-100456","-100456"])

    def test_digest_no_late_catchup(self):
        self.now=self.ts("2026-12-18T09:15:00+05:30")
        self.monitor().tick()
        self.deliver.assert_not_called()

if __name__ == "__main__":
    unittest.main()
