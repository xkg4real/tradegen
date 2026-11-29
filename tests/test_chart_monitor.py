"""Synthetic end-to-end tests of session timing, broker observations and the single book."""
import csv
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from unittest import TestCase

import exchange_calendars as xcals

from chart_engine.monitor import ChartMonitor
from chart_engine.replay import run_paper
from chart_engine.toss import Quote

UTC = timezone.utc
DAY = date(2025, 1, 6)


class MonitorTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cal = xcals.get_calendar("XNYS")
        self.days = [d.date() for d in self.cal.sessions_window(DAY, -200)]
        self.days.append(date(2025, 1, 7))
        self.paths = []
        for day in self.days[-2:]:
            current = self.cal.session_open(day).to_pydatetime()
            window = dict(known_at=current.isoformat(), valid_from=current.isoformat(),
                          valid_until=(current + timedelta(hours=8)).isoformat())
            receipt = dict(**window, evidence="fixture", tradable=True, deposit_required=False)
            ranks = [dict(symbol=f"N{i}", kind="stock", mic="XNYS", listing_country="US", nyse_rank=i)
                     for i in range(1, 201)]
            names = [dict(symbol=s, kind="stock", mic="XNAS", listing_country="US",
                          groups=["SP500"], toss=receipt) for s in ("UP", "DOWN")]
            previous = self.cal.previous_session(day)
            doc = dict(**window, schema_version=1, complete=True, evidence="fixture",
                       previous_session_close=self.cal.session_close(previous).isoformat(),
                       nyse_mode="certified_top200", instruments=ranks+names)
            path = self.root / (str(day)+".json")
            path.write_text(json.dumps(doc))
            self.paths.append(path.name)
        self.fields = ["session","symbol","available_at","close","execution_close","corporate_action","basis"]
        self.data = [[d, s, self.cal.session_close(d).isoformat(), v, v, "none", "split"]
                     for i,d in enumerate(self.days) for s,v in (("UP",100+i), ("DOWN",801-i))]
        self.write_prices(self.data)
        self.cfg = dict(mode="replay", manifests=self.paths, prices="prices.csv", top_k=1,
                        as_of=self.cal.session_close(DAY).isoformat(), weights={"momentum":1})

    def write_prices(self, rows):
        with (self.root/"prices.csv").open("w",newline="") as f:
            writer = csv.writer(f)
            writer.writerow(self.fields)
            writer.writerows(rows)

    def test_archive_to_scored_snapshot_and_next_session_one_account_fill(self):
        monitor = ChartMonitor(self.cfg,self.root)
        snap = monitor.refresh()
        self.assertEqual(snap["universe_count"],2)
        self.assertEqual([(r["symbol"],r["action"],r["score"]) for r in snap["rows"]],
                         [("UP","BUY",100),("DOWN","WATCH",0)])
        self.assertEqual(snap["rows"][0]["indicators"]["momentum"],100)
        ledger=list(run_paper(monitor, DAY,self.days[-1],initial_cash=1000,fee_bps=1,slippage_bps=2))
        self.assertEqual(ledger[0]["fills"],[])
        self.assertEqual(ledger[1]["positions"],{"UP":3})
        self.assertEqual(ledger[1]["proposals"]["UP"],"HOLD")
        self.assertLess(ledger[1]["nav"],1000)

    def test_delayed_correction_ignored_and_missing_bar_does_not_drop_just_one_peer(self):
        revised = next(row.copy() for row in self.data if row[0]==DAY and row[1]=="UP")
        revised[2] = "2025-01-07T12:00:00Z"
        revised[3] = 0.75
        self.write_prices([*self.data,revised])
        self.assertEqual(ChartMonitor(self.cfg,self.root).refresh()["rows"][0]["price"],299)
        self.write_prices([r for r in self.data if not(r[0]==self.days[30] and r[1]=="DOWN")])
        snapshot=ChartMonitor(self.cfg,self.root).refresh()
        self.assertEqual((snapshot["status"],snapshot["scored_count"]),("incomplete",0))
        self.assertTrue(all(r["action"]=="WATCH" for r in snapshot["rows"]))

    def test_early_close_labels_and_wrong_cap_session_rejected(self):
        row=self.data[0].copy()
        row[2]=str(row[0])+"T12:00:00Z"
        self.write_prices([row])
        with self.assertRaisesRegex(ValueError, "before the session"):
            ChartMonitor(self.cfg,self.root)
        self.write_prices(self.data)
        path=self.root/self.paths[0]
        manifest=json.loads(path.read_text())
        manifest["previous_session_close"]="2024-12-31T21:00:00Z"
        path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError,"직전"):
            ChartMonitor(self.cfg,self.root).refresh()

    def test_intraday_ranks_include_observed_trades_but_stale_prices_block_actions(self):
        now=datetime(2025,1,6,18,tzinfo=UTC)
        source=self
        class ReadOnlyFeed:
            reads=0
            stale=False
            missing=False
            def daily_closes(self,symbol,before,count):
                self.reads+=1
                return {row[0]:row[3] for row in source.data if row[0]<before and row[1]==symbol}
            def quotes(self,symbols):
                return {s:Quote(300 if s=="UP" else 600,now-timedelta(seconds=90 if self.stale and s=="UP" else 2))
                        for s in symbols if not (self.missing and s=="UP")}
        feed=ReadOnlyFeed()
        cfg={**self.cfg,"mode":"toss","book":"book.json"}
        (self.root/"book.json").write_text(json.dumps(dict(schema_version=1,source="fixture",complete=True,
            observed_at="2025-01-06T17:00:00Z",expires_at="2025-01-06T18:00:09Z",
            positions=[dict(symbol="DOWN",strategy_held=True,personal_held=False,blocked=False)])))
        monitor=ChartMonitor(cfg,self.root,clock=lambda:now,client=feed)
        snap=monitor.refresh()
        self.assertEqual(snap["valid_until"],"2025-01-06T18:00:09+00:00")
        self.assertEqual([(r["symbol"],r["action"]) for r in snap["rows"]],[("UP","BUY"),("DOWN","SELL")])
        self.assertEqual(snap["rows"][0]["chart"][-1],300)
        self.assertEqual(len(snap["rows"][0]["chart_dates"]),len(snap["rows"][0]["chart"]))
        feed.stale=True
        snap=monitor.refresh()
        self.assertEqual(snap["status"],"ready")
        self.assertEqual([r["action"] for r in snap["rows"]],["WATCH","HOLD"])
        self.assertIn("매매 보류",snap["rows"][0]["reason"])
        feed.missing=True
        snap=monitor.refresh()
        self.assertEqual(snap["status"],"incomplete")
        self.assertTrue(all(r["score"] is None and r["action"] not in ("BUY","SELL") for r in snap["rows"]))
        self.assertEqual(feed.reads,2)

    def test_only_evidenced_new_listings_exempt_and_mismatched_basis_rejected(self):
        path=self.root/self.paths[0]
        manifest=json.loads(path.read_text())
        new=dict(manifest["instruments"][-1],symbol="NEW",first_session="2025-01-03",listing_evidence="issuer")
        manifest["instruments"].append(new)
        path.write_text(json.dumps(manifest))
        snap=ChartMonitor(self.cfg,self.root).refresh()
        self.assertEqual((snap["status"],snap["universe_count"],snap["scored_count"]),("ready",3,2))
        self.assertEqual(snap["rows"][-1]["action"],"WATCH")
        self.assertTrue(snap["rows"][-1]["warmup"])
        for row in self.data:
            if row[1]=="DOWN":
                row[-1]="total-return"
        self.write_prices(self.data)
        snap=ChartMonitor(self.cfg,self.root).refresh()
        self.assertEqual(snap["status"],"incomplete")
        self.assertTrue(all(r["score"] is None for r in snap["rows"]))
