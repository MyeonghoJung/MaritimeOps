"""Persistent history, scope resolution and access through the normal web API."""

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

import app
from src import chat_history as history
from src import chat_scope


class ConversationTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "jobs.db"
        self.store = app.JobStore(self.path)
        self.addCleanup(self.store.executor.shutdown)
        self.scope = history.selection({})
        patches = [
            patch.object(app, "_jobs", self.store),
            patch.object(app, "ROOT", self.root),
            patch.object(app, "DB_PATH", self.root / "ops.db"),
            patch.dict(
                os.environ,
                {
                    "MARITIME_AUTH_USER": "",
                    "MARITIME_AUTH_PASSWORD": "",
                    "MARITIME_HOST": "127.0.0.1",
                    "MARITIME_PDF_DIR": str(self.root / "pdf"),
                },
            ),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.client = TestClient(
            app.build_app(),
            base_url="http://localhost",
            headers={"X-Maritime-Client": "workspace"},
        )
        self.addCleanup(self.client.close)

    def new(self):
        tid = uuid.uuid4().hex
        r = self.client.post("/api/threads", json={"id": tid, "scope": self.scope})
        self.assertEqual(r.status_code, 200, r.text)
        return tid

    def wait_job(self, jid):
        for _ in range(60):
            row = self.store.get("local-operator", jid)
            if row["state"] not in ("queued", "running"):
                self.assertEqual(row["state"], "done", row["message"])
                return
            time.sleep(0.025)
        self.fail("작업 완료 시간 초과")

    def test_multiturn_idempotency_reopen_search_and_rename(self):
        tid = self.new()
        observed = []

        def reply(jid, kind, payload):
            observed.append(payload["prior_turns"])
            return {
                "answer": "저장된 두루미 기록",
                "hits": [],
                "intent": "CHAT",
                "context": payload["context"],
            }

        with patch.object(app, "execute_job", side_effect=reply):
            for question in ("첫 질문", "이어서 설명해 줘"):
                body = {
                    "token": uuid.uuid4().hex,
                    "scope": self.scope,
                    "query": question,
                }
                url = "/api/threads/" + tid + "/turns"
                first = self.client.post(url, json=body).json()["id"]
                self.wait_job(first)
                self.assertEqual(self.client.post(url, json=body).json()["id"], first)
        self.assertEqual(len(observed), 2)
        self.assertEqual(observed[1][0]["question"], "첫 질문")
        self.assertEqual(
            self.client.get("/api/threads", params={"q": "두루미"}).json()[0]["id"], tid
        )
        self.client.patch(
            "/api/threads/" + tid, json={"title": "교대 기록"}
        ).raise_for_status()
        # A second store opens the exact same file as an application restart.
        reopen = app.JobStore(self.path)
        with patch.object(app, "_jobs", reopen):
            view = self.client.get("/api/threads/" + tid).json()
            self.assertEqual(view["title"], "교대 기록")
            self.assertEqual(
                [t["query"] for t in view["turns"]], ["첫 질문", "이어서 설명해 줘"]
            )
        reopen.executor.shutdown()

    def test_migrate_old_jobs_once_and_interrupt_running_job(self):
        with self.store.connect() as conn:
            old = (
                "previous",
                "local-operator",
                "copilot",
                "running",
                "2025",
                "2025",
                json.dumps({"query": "복구", "context": {}}),
            )
            conn.execute(
                "INSERT INTO ui_jobs(id,owner,kind,state,created,updated,payload) VALUES(?,?,?,?,?,?,?)",
                old,
            )
        for _ in range(2):
            reopen = app.JobStore(self.path)
            with reopen.connect() as conn:
                rows = history.turn_rows(conn, "local-operator", "legacy-previous")
                self.assertEqual([r["state"] for r in rows], ["interrupted"])
                self.assertEqual(len(history.threads(conn, "local-operator")), 1)
            reopen.executor.shutdown()

    def test_isolation_and_preferences(self):
        with self.store.connect() as conn:
            other = history.create(conn, "user:other", self.scope)
        self.assertEqual(
            self.client.get("/api/threads/" + other["id"]).status_code, 404
        )
        self.client.post(
            "/api/preferences", json={"theme": "dark", "send_key": "modified"}
        ).raise_for_status()
        self.assertEqual(
            self.client.get("/api/bootstrap").json()["prefs"]["theme"], "dark"
        )
        with self.store.connect() as conn:
            self.assertEqual(history.get_prefs(conn, "user:other")["theme"], "system")

    def test_inline_pdf_requires_owned_job_exact_source_and_revision(self):
        import hashlib

        root = self.root / "pdf"
        root.mkdir()
        pdf = root / "sample.pdf"
        pdf.write_bytes(b"%PDF-fixture")
        hits = [
            {
                "source": pdf.name,
                "source_sha256": hashlib.sha256(pdf.read_bytes()).hexdigest(),
                "page": 2,
                "content": "sample",
            }
        ]
        with self.store.connect() as conn:
            for jid, owner in (("mine", "local-operator"), ("other", "user:other")):
                conn.execute(
                    "INSERT INTO ui_jobs(id,owner,kind,state,created,updated,payload,result) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        jid,
                        owner,
                        "search",
                        "done",
                        "s",
                        "s",
                        "{}",
                        json.dumps({"hits": hits}),
                    ),
                )
        url = "/api/jobs/mine/sources/1/pdf"
        self.assertEqual(self.client.get(url).content, b"%PDF-fixture")
        self.assertEqual(self.client.get(url.replace("mine", "other")).status_code, 404)
        pdf.write_bytes(b"%PDF-replaced")
        self.assertEqual(self.client.get(url).status_code, 409)

    def test_new_hits_prefer_the_physical_pdf_location_over_a_display_label(self):
        base = {"source": "규칙.pdf", "content": "원문", "page": "iii"}
        hits = app.normalize_hits([
            {**base, "structural_location": {"pdf_page_physical": 4}},
            {**base, "metadata": {"page_basis": "PDF_1_BASED", "page": 5}},
            {**base, "page": None, "metadata": {"page": 6}},
        ])
        self.assertEqual([h["page"] for h in hits], [4, 5, 6])

    def seed_turn(self, tid, jid, owner="local-operator", state="done"):
        with self.store.connect() as conn:
            conn.execute("""INSERT INTO ui_jobs(id,owner,kind,state,created,updated,payload,result)
                VALUES(?,?,'copilot',?,'2025','2025',?,?)""",
                (jid, owner, state, json.dumps({"query": jid}), json.dumps({"answer": jid})))
            conn.execute("INSERT INTO chat_turns VALUES(?,?,?)", (jid, tid, jid))
        self.store.audit(jid, "request", {"query": jid})

    def test_selected_deletion_removes_all_turns_and_stays_deleted_after_restart(self):
        one, two, keep = self.new(), self.new(), self.new()
        for tid, jid in [(one, "delete-A"), (one, "delete-A2"), (two, "delete-B"), (keep, "keep")]:
            self.seed_turn(tid, jid)
        self.client.post("/api/preferences", json={"theme": "dark"}).raise_for_status()
        download = self.root / "prior.docx"
        download.write_bytes(b"saved report")
        with self.store.connect() as conn:
            conn.execute("UPDATE ui_jobs SET kind='report',result=? WHERE id='delete-A2'",
                         (json.dumps({"path": str(download)}),))
        response = self.client.post("/api/threads/delete", json={"ids": [two, one, two]})
        self.assertEqual(response.json(), {"deleted": [two, one]})
        self.store.audit("delete-A", "failed", {})  # A late worker cannot resurrect an audit entry.
        reboot = app.JobStore(self.path)
        self.addCleanup(reboot.executor.shutdown)
        with patch.object(app, "_jobs", reboot):
            self.assertEqual([t["id"] for t in self.client.get("/api/threads").json()], [keep])
            self.assertEqual(self.client.get("/api/threads?q=delete").json(), [])
            self.assertEqual(self.client.get("/api/threads/" + one).status_code, 404)
            self.assertEqual(self.client.get("/api/jobs/delete-A2/document").status_code, 404)
            self.assertEqual(self.client.get("/api/jobs/delete-A/sources/1/page").status_code, 404)
            self.assertEqual(self.client.get("/api/reports").json(), [])
            self.assertEqual(self.client.get("/api/bootstrap").json()["prefs"]["theme"], "dark")
            self.assertEqual(download.read_bytes(), b"saved report")
            with reboot.connect() as conn:
                for table, column in [("ui_jobs","id"), ("ui_audit","job_id"), ("chat_turns","job_id")]:
                    self.assertEqual(conn.execute(f"SELECT {column} FROM {table}").fetchall(), [("keep",)])

    def test_delete_is_owner_scoped_and_busy_selection_is_atomic(self):
        done, busy = self.new(), self.new()
        self.seed_turn(done, "finished")
        self.seed_turn(busy, "pending", state="queued")
        with self.store.connect() as conn:
            foreign = history.create(conn, "another", self.scope)["id"]
        self.seed_turn(foreign, "foreign", owner="another")
        url = "/api/threads/delete"
        self.assertEqual(self.client.post(url, json={"ids": []}).status_code, 422)
        self.assertEqual(self.client.post(url, json={"ids": [done, foreign]}).status_code, 404)
        for state in ("queued", "running"):
            self.store.set_state("pending", state, state)
            self.assertEqual(self.client.post(url, json={"ids": [done, busy]}).status_code, 409)
        self.assertEqual(len(self.client.get("/api/threads").json()), 2)
        self.assertIsNotNone(self.store.get("another", "foreign"))



class PeriodTests(unittest.TestCase):
    def setUp(self):
        self.scope = {
            "ship_id": "P",
            "voyage_id": None,
            "start_time": "2025-01-01 00:00:00",
            "end_time": "2026-01-01 00:00:00",
        }

    def test_month_comparison_and_followup(self):
        current, other, query = chat_scope.apply_period(
            "우리 배 7월 연료 사용량을 6월과 비교해 줘", self.scope
        )
        self.assertTrue(current["start_time"].startswith("2025-07-01"))
        self.assertEqual(other["end_time"], current["start_time"])
        self.assertNotIn("6월", query)
        following, _, q = chat_scope.apply_period(
            "8월은?", current, previous_query=query
        )
        self.assertTrue(following["start_time"].startswith("2025-08-01"))
        self.assertIn("연료", q)

    def test_regulation_date_is_not_an_operating_period(self):
        current, other, _ = chat_scope.apply_period(
            "7월에 개정된 규정 원문을 찾아줘", self.scope
        )
        self.assertEqual(current, self.scope)
        self.assertIsNone(other)

    def test_partial_month_never_expands_to_full_month(self):
        with self.assertRaises(ValueError):
            chat_scope.apply_period("7월 5일 연료 사용량", self.scope)


if __name__ == "__main__":
    unittest.main()
