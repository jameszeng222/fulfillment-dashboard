import sqlite3
from contextlib import nullcontext
from datetime import date, datetime, timezone
from unittest import TestCase
from unittest.mock import patch

import duckdb
from app import alert_history as ah


class Rollover(TestCase):
    def test_boundaries_restoration_and_queues(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE alerts(order_no,rule,shipped_date,shipped_at);
            CREATE TABLE alert_state(order_no,rule,status,note,updated_at,updated_by,handler_name,
                                     PRIMARY KEY(order_no,rule));
            INSERT INTO alerts VALUES ('A','timeout','2026-07-16',null),
                ('A','other',null,'2026-07-16 23:59:59'),
                ('B','timeout','2026-07-17',null),('C','timeout',null,null),
                ('D','timeout','2026-03-01',null);
            INSERT INTO alert_state VALUES ('D','timeout','resolved','manual',null,null,null);
        """)
        clock = datetime(2026,12,16,16,tzinfo=timezone.utc)
        self.assertEqual(ah.cutoff(date(2026,7,31)),date(2026,2,28))
        self.assertEqual(ah.archive_old(db, clock=clock),2)
        self.assertEqual(ah.archive_old(db, clock=clock),0)
        self.assertEqual(db.execute("SELECT note FROM alert_state WHERE order_no='D'").fetchone()[0],"manual")
        db.execute("CREATE TEMP TABLE next_alerts AS SELECT * FROM alerts")
        db.execute("UPDATE alert_state SET status='open' WHERE order_no='A'")
        self.assertEqual(ah.archive_old(db, incoming=True,clock=clock),0)
        db.execute("UPDATE alert_state SET status='archived' WHERE order_no='A'")
        with duckdb.connect() as con, patch('app.core.managed_hub_site',return_value=True), patch('app.core.ops',return_value=nullcontext(db)):
            con.execute("""CREATE TABLE orders AS SELECT x 履约单号,current_date-interval '8 months' 签出时间
                           FROM (VALUES ('A'), ('D')) t(x)""")
            self.assertEqual(con.execute("SELECT 履约单号 FROM orders o WHERE true "+ah.archive_exclusion(con)).fetchall(),[('D',)])
