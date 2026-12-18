"""Offline fixtures, no supplier or model credentials."""
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import duckdb
from fastapi.testclient import TestClient

from app import core, logistics_agent as agent, logistics_patrol as patrol, ops_assistant
from app.main import app
from init_ops import SCHEMA


class PatrolTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(core, "OPS_DB", directory/"ops.db"))
        self.enterContext(patch.object(core, "DUCK_DB", directory/"facts.duckdb"))
        self.enterContext(patch.object(patrol.pages_api,"transport_archive_version",return_value=None))
        self.enterContext(patch.object(core, "managed_hub_site",return_value=True))
        self.now = datetime.now(patrol.BJ)
        stamp = int(self.now.timestamp())
        db = self.enterContext(closing(sqlite3.connect(core.OPS_DB)))
        db.row_factory = sqlite3.Row
        self.db = db
        db.executescript(SCHEMA+"""
            CREATE TABLE hub_progress(job TEXT, success INTEGER, state TEXT, cursor_ms INTEGER,due INTEGER);
            CREATE TABLE hub_creation_summary(day TEXT,failed INTEGER,checked INTEGER,upstream INTEGER,
              total INTEGER,upstreamCanceled INTEGER,canceled INTEGER);
            CREATE TABLE winit_package(outbound TEXT, package TEXT, tracking TEXT);
            INSERT INTO winit_package VALUES ('WO1','PK1','ABC123');
            INSERT INTO alerts(order_no,rule,rule_cn,level,tracking_no,shipped_at,last_mile)
              VALUES ('A','no_update','断更','高','ABC-123','2026-01-02','USPS'),
                     ('A','transport_timeout','超时','紧急','ABC-123','2026-01-02','USPS'),
                     ('B','returning','退运','紧急','OTHER','2026-01-02','OTHER');
            INSERT INTO alert_state(order_no,rule,status,updated_at) VALUES('B','returning','archived','');
        """)
        for job in ("wms_created","wms_shipped","wms_signed","track17","alerts"):
            db.execute("INSERT INTO hub_progress VALUES(?,?,'ok',?,0)",(job,stamp,stamp*1000))
        for i in range(1,5):
            db.execute("INSERT INTO hub_creation_summary VALUES(?,0,?,10,10,0,0)",
                       (str(self.now.date()-timedelta(days=i)),stamp))
        db.commit()
        with closing(duckdb.connect(str(core.DUCK_DB))) as con:
            con.execute("""
                CREATE TABLE fct_analytics_info(archive_version VARCHAR);
                INSERT INTO fct_analytics_info VALUES(NULL);
                CREATE TABLE fct_analytics(履约单号 VARCHAR,单号归一 VARCHAR,状态 VARCHAR,已签收 INTEGER,
                  签收时间 TIMESTAMP,统计妥投北京时间 TIMESTAMP,签出时间 TIMESTAMP,创建时间 TIMESTAMP,
                  analytics_online TIMESTAMP,仓库 VARCHAR,当前渠道 VARCHAR,C端承运商 VARCHAR);
                CREATE TABLE fct_track_lookup(履约单号 VARCHAR,覆盖 VARCHAR,状态 VARCHAR,最新事件时间 TIMESTAMP,carrier INTEGER);
                CREATE TABLE hub_alert_queue(履约单号 VARCHAR);
                CREATE TABLE trk_verification(number VARCHAR,carrier INTEGER,verified_at TIMESTAMP,outcome VARCHAR);
            """)
            now = self.now.replace(tzinfo=None)
            con.execute("INSERT INTO fct_analytics VALUES('A','ABC123','已签出',0,NULL,NULL,?,NULL,NULL,'WH','R','USPS')",
                        [now-timedelta(days=6)])
            con.execute("INSERT INTO fct_track_lookup VALUES ('A','tracked','InTransit',?,123)",[now-timedelta(days=5)])
            con.execute("INSERT INTO trk_verification VALUES ('ABC123',123,?,'verified')",[now-timedelta(hours=2)])
            for name in ("DHL","USPS"):
                for offset,count in ((2,50),(3,100)):
                    con.execute("""INSERT INTO fct_analytics SELECT ?||i,'','已签出',0,NULL,NULL,s,s,
                        IF(i<40 OR ?=3,s,NULL),'WH','R',? FROM range(?) a(i), (SELECT ?::TIMESTAMP s)""",
                        [name+str(offset),offset,name,count,now-timedelta(days=offset)])
            con.execute("""INSERT INTO fct_track_lookup
                SELECT 履约单号,IF(C端承运商='DHL','tracked','unmatched'),NULL,NULL,0
                FROM fct_analytics WHERE 履约单号<>'A'""")
        self.user = dict(username="agent-test",role="admin",rights=["track","channels"])
        self.enterContext(patch.object(core,"current_user",return_value=self.user))
        self.client = TestClient(app)
        self.client.cookies.set(core.SESSION_COOKIE, "session")
        self.base = "/api/logistics-agent/"
        self.headers = {"X-CSRF-Token":core.csrf_token("session")}

    def test_coverage_vs_delay_and_unique_inquiries(self):
        info, cases, details = patrol.scan()
        self.assertEqual((info["total"],info["urgent"],info["inquiries"]),(1,1,1))
        self.assertEqual(cases["A"]["labels"],["超时","断更"])
        self.assertEqual(cases["A"]["inquiry"]["package"],"PK1")
        self.assertEqual([(r["channel"],r["status"]) for r in info["channels"]],
                         [("USPS","覆盖不足"),("DHL","上网放缓")])
        self.assertEqual(len(details),60)
        self.assertEqual(info["channels"][1]["rate"],80)

    def test_suppression(self):
        for statement in [
            "INSERT INTO winit_package VALUES ('WO1','PK1','NEW')",
            "INSERT INTO winit_package VALUES ('WO1','PK2','ABC123')",
            "UPDATE alerts SET tracking_no='changed'",
            "UPDATE hub_creation_summary SET total=12",
            "UPDATE hub_progress SET state='failed' WHERE job='track17'",
        ]:
            with self.subTest(statement):
                self.db.execute(statement)
                with closing(core.duck()) as con:
                    self.assertEqual(patrol.collect(self.db,con,self.now)[0]["inquiries"],0)
                self.db.rollback()
        with closing(duckdb.connect(str(core.DUCK_DB))) as con:
            for statement in [
                "UPDATE fct_track_lookup SET 状态='Delivered'",
                "UPDATE trk_verification SET outcome='carrier_conflict'",
                "UPDATE fct_analytics SET 已签收=1",
                "UPDATE trk_verification SET verified_at=verified_at-INTERVAL '2 days'",
                "INSERT INTO hub_alert_queue VALUES ('A')",
                "INSERT INTO fct_analytics SELECT * FROM fct_analytics WHERE 履约单号='A'",
            ]:
                with self.subTest(statement):
                    con.begin()
                    con.execute(statement)
                    self.assertEqual(patrol.collect(self.db,con,self.now)[0]["inquiries"],0)
                    con.rollback()

    def test_api_delta_and_version(self):
        self.assertTrue(self.client.get(self.base+'brief').json()['empty'])
        self.assertEqual(self.client.post(self.base+'run').status_code,403)
        response = self.client.post(self.base+'run',headers=self.headers)
        self.assertEqual(response.status_code,200,response.text)
        v=response.json()["version"]
        self.assertEqual(agent.run()["processed"],0)
        url=self.base+f"cases?version={v}"
        self.assertEqual(self.client.get(url+"&mode=inquiries&reason=断更&q=abc").json()["total"],1)
        self.assertEqual(self.client.get(url+"&mode=risk&channel=DHL").json()["total"],10)
        self.db.executescript("DELETE FROM alert_state;DELETE FROM alerts WHERE order_no='A';")
        with patch.object(agent,"time",return_value=v+100):
            agent.run()
        self.assertEqual(self.client.get(url).status_code,409)
        data=self.client.get(self.base+'brief').json()
        self.assertEqual((data["added"],data["removed"]),(1,1))
        self.assertEqual(self.client.get(url.replace(str(v),str(v+100))+"&mode=new").json()['rows'][0]['no'],'B')

    def test_rights_and_ai_aggregates(self):
        agent.run()
        v=agent.report(self.user)["version"]
        self.user["rights"]=["track"]
        self.assertEqual(self.client.get(self.base+"brief").json()["channels"],[])
        self.assertEqual(self.client.get(self.base+f"cases?mode=risk&version={v}").status_code,403)
        with (patch.object(ops_assistant,"configured",return_value={"ai":True}),
              patch.object(ops_assistant,"models",return_value=[{"id":"demo"}]),
              patch.object(ops_assistant,"chat",return_value=("OK","chat")) as chat):
            response=self.client.post(self.base+f"interpret?version={v}",headers=self.headers)
            self.assertEqual(response.json()["text"],"OK")
            self.assertNotIn("ABC123",str(chat.call_args))
            self.assertNotIn("DHL",str(chat.call_args))
        self.user["rights"]=[]
        self.assertEqual(self.client.get(self.base+"brief").status_code,403)
