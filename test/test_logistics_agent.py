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

    def test_console_configuration_and_chat(self):
        agent.run("test")
        def post(path,**body):
            return self.client.post(self.base+path,headers=self.headers,json=body)
        note = dict(kind="note",title="现场核实",keywords="延迟",body="先核查交接凭证")
        self.assertEqual(post("console",**note).status_code,403)
        self.user["rights"].append("configure")
        self.assertEqual(self.client.post(self.base+"console",json=note).status_code,403)
        saved = post("console",**note).json()
        self.assertEqual(saved["revision"],1)
        skill = post("console",kind="skill",title="交接核实",keywords="延迟",
                     body="只列出缺少的证据",tools=["notes","risk"]).json()
        self.assertEqual(post("console",kind="skill",title="x",body="x",tools=["shell"]).status_code,422)
        with patch.object(ops_assistant,"configured",return_value={"ai":True,"skills":True}), \
             patch.object(ops_assistant,"models",return_value=[{"id":"a"},{"id":"b"}]), \
             patch.object(ops_assistant,"chat",return_value=("模型回复","chat")) as chat:
            self.assertEqual(post("console",kind="model",id="default",title="b").status_code,200)
            result = post("chat",question="延迟").json()
            self.assertEqual((result["skill"],result["model"]),("交接核实","b"))
            self.assertIn("先核查交接凭证",chat.call_args.args[1][-1]["content"])
            import json
            facts = json.loads(chat.call_args.args[1][-1]["content"])["本轮工具结果"]
            self.assertEqual(facts["紧急单实际命中标签（可重叠）"], {"断更":1,"超时":1})
            self.assertEqual(facts["紧急占比"],"100.00%")
            self.assertNotIn("reasons",facts)
            self.assertIn("只列出缺少的证据",chat.call_args.args[2])
            self.assertNotIn("渠道对照",result["tools"])
            self.assertEqual(post("console",kind="tool",id="risk",enabled=False).status_code,200)
            saved["enabled"]=False
            self.assertEqual(post("console",**saved).status_code,200)
            self.assertEqual(post("console",**saved).status_code,409)
            self.assertEqual(post("chat",question="延迟",skill=skill["id"]).json()["tools"],[])
            skill["enabled"]=False
            self.assertEqual(post("console",**skill).status_code,200)
            self.assertEqual(post("chat",question="延迟",skill=skill["id"]).status_code,409)
            self.assertEqual(post("chat",question="测试",model="missing").status_code,503)
            self.assertEqual(post("probe/model",model="a").json()["model"],"a")
        entries = self.client.get(self.base+"console").json()["entries"]
        self.assertTrue(any(r["id"]==saved["id"] and not r["enabled"] for r in entries))

    def test_conversation_always_calls_gateway(self):
        agent.run("test")
        self.user["rights"]=["track"]
        with patch.object(ops_assistant,"configured",return_value={"ai":True}), \
             patch.object(ops_assistant,"models",return_value=[{"id":"model"}]), \
             patch.object(ops_assistant,"chat",return_value=("模型回复","chat")) as chat:
            for q in ["今日风险","我想咨询赔付","查 ABC123456789","监控 DHL","索赔草稿"]:
                body=dict(question=q,history=[dict(role="user",content="前文"),dict(role="assistant",content="上一轮")])
                result=self.client.post(self.base+"chat",headers=self.headers,json=body).json()
                self.assertEqual(result["text"],"模型回复")
                self.assertNotIn("渠道对照",result["tools"])
                self.assertEqual(len(chat.call_args.args[1]),3)
                self.assertNotIn("ABC123456789",str(chat.call_args))
            self.assertEqual(chat.call_count,5)
            chat.side_effect=agent.GatewayError("AI_UPSTREAM","服务异常",502)
            result=self.client.post(self.base+"chat",headers=self.headers,json={"question":"今日风险"})
            self.assertEqual(result.status_code,502)
        with closing(agent.store()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM duty_watch").fetchone()[0],0)

    def test_mcp_check_is_discovery_only_and_obeys_switch(self):
        self.user["rights"].append("configure")
        with patch("app.wms_fulfillment.fetch",return_value="order_tool") as fetch:
            response=self.client.post(self.base+"probe/mcp",headers=self.headers)
            self.assertEqual(response.json()["tool"],"order_tool")
            fetch.assert_awaited_once_with(0,0,drawer=True,discover_only=True)
            self.client.post(self.base+"console",headers=self.headers,json=dict(kind="mcp",id="hub",enabled=False))
            for path in ("probe/mcp","wms/ABC123"):
                self.assertEqual(self.client.post(self.base+path,headers=self.headers).status_code,409)
            self.assertEqual(fetch.await_count,1)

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


    def test_selective_focus_and_investigation(self):
        for i in range(6):
            self.db.execute("""INSERT INTO alerts(order_no,rule,rule_cn,warehouse,current_channel,
                         first_seen_at,level) VALUES(?,'returning','退运','WH','DEMO',?,'紧急')""",
                            (f"T{i}",self.now.isoformat()))
        self.db.commit()
        agent.run()
        data=agent.report(self.user)
        self.assertEqual(len(data["focus"]),3)
        i=next(i for i,c in enumerate(data["focus"]) if c["mode"]=="cluster")
        self.assertEqual(data["focus"][i]["count"],6)
        version=data["version"]
        result=self.client.get(self.base+f"investigate?version={version}&index={i}").json()
        self.assertEqual(result["breakdown"],[dict(wh="WH",route="DEMO",n=6)])
        response=self.client.get(self.base+"cases",params=dict(mode="cluster",version=version,
                                 cluster=data["focus"][i]["key"])).json()
        self.assertEqual(response["total"],6)
        with patch.object(agent,"time",return_value=version+1800):
            agent.run()
        self.assertFalse(any(c["notify"] for c in agent.report(self.user)["focus"]))
        self.db.execute("UPDATE hub_progress SET state='failed' WHERE job='track17'")
        self.db.commit()
        with patch.object(agent,"time",return_value=version+3600):
            agent.run()
        self.assertEqual([x["mode"] for x in agent.report(self.user)["focus"]],["health"])

    def test_trace_matches_execution_and_permissions(self):
        agent.run()
        d = agent.report(self.user)
        self.assertEqual([r["skill"] for r in d["trace"]],
                         ["health","pending","channels","qualify","signals","shortlist","execute"])
        self.assertTrue(all(not r["skipped"] and r["ms"] >= 0 for r in d["trace"]))
        self.assertNotIn("ABC123", str(d["trace"]))
        self.assertEqual([r["skill"] for r in agent.report(dict(self.user, rights=["track"]))["trace"]],
                         ["health","pending","qualify"])
        self.db.execute("UPDATE hub_progress SET state='failed' WHERE job='track17'")
        self.db.commit()
        with patch.object(agent,"time",return_value=d["version"]+100):
            agent.run()
        d = agent.report(self.user)
        self.assertTrue(d["trace"][3]["skipped"])
        self.assertEqual(d["inquiries"],0)

    def test_single_inquiry_review(self):
        agent.run()
        d = agent.report(self.user)
        url=self.base+f"cases?version={d['version']}&mode=inquiries"
        item=self.client.get(url).json()["rows"][0]
        self.assertEqual(item["plan"]["kind"],"OT")
        self.assertNotIn("plan", self.client.get(self.base+"brief").json())
        with patch.object(agent,"time",return_value=d["version"]+4000):
            self.assertNotIn("plan",self.client.get(url).json()["rows"][0])
        self.db.execute("DELETE FROM alerts WHERE rule='transport_timeout'")
        self.db.commit()
        with patch.object(agent,"time",return_value=d["version"]+100):
            agent.run()
        item=self.client.get(url.replace(str(d["version"]),str(d["version"]+100))).json()["rows"][0]
        self.assertIsNone(item["plan"]["kind"])

    def ask(self, text, **ctx):
        r=self.client.post(self.base+"ask",json=dict(question=text,**ctx),headers=self.headers)
        self.assertEqual(r.status_code,200,r.text)
        return r.json()

    def test_fast_chat_and_materials(self):
        agent.run()
        with patch.object(ops_assistant,"models",side_effect=AssertionError):
            self.assertIn("20.0",self.ask("DHL为什么变慢了")["text"])
            self.assertIn("USPS",self.ask("调查第一条")["text"])
            self.assertIn("WH",self.ask("哪个仓库",channel="DHL")["text"])
            self.assertIn("OT",self.ask("调查这单",order="A")["text"])
            drafts=self.ask("索赔草稿")["drafts"]
            self.assertEqual(len(drafts),1)
            self.assertIn("未提交",drafts[0]["text"])
            self.assertIn("没有提交",self.ask("帮我自动索赔")["text"])
            self.assertIn("复用",self.ask("立即巡检")["text"])
            self.assertEqual(self.client.get(self.base+"ot").json()["total"],0)
        self.assertEqual(self.client.post(self.base+"ask",json={"question":"监控 DHL"}).status_code,403)

    def test_personal_watch_and_news(self):
        agent.run()
        v=agent.report(self.user)["version"]
        news=lambda:self.client.get(self.base+"news").json()
        start=news()
        self.assertEqual(start["unread"],2)
        self.assertIn("监控",self.ask("监控 DHL")["text"])
        self.ask("监控 DHL")
        self.assertIn("上网放缓",self.ask("我的任务")["text"])
        self.assertEqual(self.client.post(self.base+"seen?last="+str(start["last"]),headers=self.headers).json()["unread"],0)
        self.user["username"]="other"
        self.assertNotIn("上网放缓",self.ask("我的任务")["text"])
        self.assertEqual(news()["unread"],2)
        self.user["username"]="agent-test"
        with patch.object(agent,"time",return_value=v+100):
            agent.run()
        self.assertEqual(news()["unread"],0)
        with closing(duckdb.connect(str(core.DUCK_DB))) as con:
            con.execute("UPDATE fct_analytics SET analytics_online=签出时间 WHERE C端承运商='DHL'")
        with patch.object(agent,"time",return_value=v+200):
            agent.run()
        self.assertEqual(news()["unread"],1)
        self.assertIn("平稳",news()["events"][0]["note"])
        self.user["rights"]=["track"]
        self.assertEqual(news()["events"],[])
        self.assertIn("权限",self.ask("监控 DHL")["text"])
        self.assertIn("在办",self.ask("今日风险")["text"])
        self.assertIn("OT",self.ask("调查这单",order="A")["text"])
        self.user["rights"].append("channels")
        self.assertIn("已停止",self.ask("取消监控 DHL")["text"])

    def test_duty_skips_unreliable_data(self):
        self.db.execute("UPDATE hub_progress SET state='failed' WHERE job='track17'")
        self.db.commit()
        agent.run()
        self.assertNotIn("drafts",self.ask("索赔草稿"))
        self.assertIn("未创建",self.ask("监控 DHL")["text"])
        self.assertEqual(self.client.get(self.base+"news").json()["unread"],1)

    def test_complex_chat_is_readonly(self):
        agent.run()
        with (patch.object(ops_assistant,"configured",return_value={"ai":True}),
              patch.object(ops_assistant,"models",return_value=[{"id":"test"}]),
              patch.object(ops_assistant,"chat",return_value=("建议逐笔查证","chat")) as model):
            self.assertIn("逐笔",self.ask("帮我分析优先级")["text"])
            self.assertNotIn("ABC123",str(model.call_args))
            self.ask("联系方式 123456789")
            self.assertEqual(model.call_count,1)

    def open_ot(self):
        self.user["rights"].append("edit")
        agent.run()
        d=agent.report(self.user)
        self.assertEqual(d["otCount"],1)
        self.assertEqual(self.client.get(self.base+f"cases?mode=ot&version={d['version']}").json()["total"],1)
        body=dict(no="A",version=d["version"])
        post=lambda: self.client.post(self.base+"ot",json=body,headers=self.headers)
        self.assertEqual(post().json(),{"id":1,"created":True})
        self.assertEqual(post().json(),{"id":1,"created":False})
        return d["version"]

    def test_ot_audit_and_version(self):
        v=self.open_ot()
        url=self.base+"ot/1"
        self.assertEqual(self.client.get(self.base+"ot?q=abc").json()["total"],1)
        cmd=dict(rev=1,action="观察",hours=6,note="明日再核对")
        self.assertEqual(self.client.post(url,json=cmd).status_code,403)
        post=lambda: self.client.post(url,json=cmd,headers=self.headers)
        self.assertEqual(post().status_code,200)
        self.assertEqual(post().status_code,409)
        self.assertEqual(agent.report(self.user)["pendingOT"],0)
        with patch.object(agent,"time",return_value=v+300):
            agent.run()
        d=self.client.get(url).json()
        self.assertEqual((d["state"],d["rev"],len(d["events"])),("观察中",2,2))
        with patch.object(agent,"time",return_value=v+7*3600):
            agent.run()
        d=self.client.get(url).json()
        self.assertEqual((d["state"],d["due"],d["rev"]),("待复核",None,3))
        self.assertIn("到期",d["events"][0]["note"])
        self.assertEqual(self.client.get(self.base+"ot").json()["pending"],1)
        cmd.update(rev=3,action="结案",note="已核对签收")
        self.assertEqual(post().status_code,200)
        self.assertEqual(self.client.get(self.base+"ot").json()["total"],0)
        cmd.update(rev=4)
        self.assertEqual(post().status_code,409)
        cmd.update(action="重开")
        self.assertEqual(post().status_code,200)
        self.user["rights"].remove("edit")
        self.assertEqual(post().status_code,403)
        self.assertFalse(self.client.get(url).json()["edit"])

    def test_ot_preserves_case_after_snapshot_change(self):
        v=self.open_ot()
        self.db.execute("DELETE FROM alerts")
        self.db.commit()
        with patch.object(agent,"time",return_value=v+200):
            agent.run()
        d=self.client.get(self.base+"ot/1").json()
        self.assertIn("移出",d["finding"])
        self.assertEqual(d["state"],"待复核")
        self.assertEqual(len(d["events"]),2)
        self.assertEqual(self.client.post(self.base+"ot",json=dict(no="A",version=v),headers=self.headers).status_code,409)

    def test_ot_rejects_stale_ineligible_and_readonly(self):
        agent.run()
        v=agent.report(self.user)["version"]
        def post(no):
            return self.client.post(self.base+"ot",json=dict(no=no,version=v),headers=self.headers).status_code
        self.assertEqual(post("A"),403)
        self.user["rights"].append("edit")
        self.assertEqual(post("B"),409)
        with patch.object(agent,"time",return_value=v+4000):
            self.assertEqual(post("A"),409)
        self.assertEqual(self.client.get(self.base+"ot").json()["total"],0)

    def test_case_feedback_separate_from_policy(self):
        with closing(duckdb.connect(str(core.DUCK_DB))) as con:
            con.execute("CREATE TABLE fct_order AS SELECT 履约单号 FROM fct_analytics")
        url=self.base+"exceptions"
        note=dict(no="A",why="书面回复待查",status="待争取")
        self.assertEqual(self.client.post(url,json=note,headers=self.headers).status_code,403)
        self.user["rights"].append("edit")
        self.assertEqual(self.client.post(url,json=note,headers=self.headers).status_code,200)
        self.assertEqual(self.client.get(url+"?q=书面").json()["rows"][0]["no"],"A")
        self.assertEqual(self.client.get(self.base+"knowledge").status_code,503)

    def test_retrieval_and_date_anchor(self):
        import json
        from datetime import date
        from app import claim_knowledge as kb
        data=dict(source="example",sha256="abc",schema=1,records=[
            dict(kind="组合",sheet="组合产品",row=6,fields={
              "产品":["WF5日达","B6"],"地区":["US","A5"],"妥投未收到":["GOFO 需查件","G5"],
              "未妥投丢失":["有Ascan后11-45天内提交代客索赔申请","E6"]}),
            dict(kind="指定",sheet="指定产品",row=11,fields={
              "地区":["DE","A3"],"产品":["DHL","B11"],"未妥投丢失":["附条件，不试算","E11"]})])
        path=core.OPS_DB.with_name("winit-claims.json")
        path.write_text(json.dumps(data),encoding="utf8")
        r=self.client.get(self.base+"knowledge",params={"q":"美国 WF5日达 妥投未收到"}).json()
        self.assertEqual(r["rows"][0]["clause"],"GOFO 需查件")
        self.assertNotIn("window",r["rows"][0])
        r=kb.lookup(data,"美国 5日达 丢件",anchor=date(2026,12,1))
        self.assertEqual(r["rows"][0]["window"],["2026-12-12","2027-01-15"])
        self.assertEqual(kb.lookup(data,"德国 5日达 丢件")["total"],0)
        self.assertEqual(kb.lookup(data,"不存在的产品")["rows"],[])
        self.assertNotIn("window",kb.lookup(data,"德国 DHL 丢件",anchor=date.today())["rows"][0])
