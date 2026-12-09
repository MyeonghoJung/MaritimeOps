"""Regression cases for the scope, storage, calculation and report fixes. All data is temporary."""
from contextlib import closing
from pathlib import Path
import hashlib
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import app
from src import chat_scope, db_init, fuelcast_engine as fc, rule_guidance, standard_efficiency
from src.router import IntentRouterEngine, RouterError
from src.time_keys import TELEMETRY_TIME, microseconds
from src.tool_engine import MaritimeToolEngine


SCOPE = {"ship_id": "SHIP-101", "voyage_id": None, "start_time": "2025-01-01 00:00:00",
         "end_time": "2025-01-01 01:00:00"}


class RoutingTests(unittest.TestCase):
    def test_calendar_windows(self):
        cases = [
            ("2025년 2분기 연료 사용량", "2025-04-01 00:00:00", "2025-07-01 00:00:00"),
            ("fuel in Q4 2025", "2025-10-01 00:00:00", "2026-01-01 00:00:00"),
            ("2025년 1월 1일 연료", "2025-01-01 00:00:00", "2025-01-02 00:00:00"),
            ("2025-02-15 하루 연료", "2025-02-15 00:00:00", "2025-02-16 00:00:00"),
            ("fuel 2025-02-01 to 2025-02-03", "2025-02-01 00:00:00", "2025-02-04 00:00:00"),
            ("fuel 2025-02-01T09:00:00+09:00 to 2025-02-01T10:00:00+09:00",
             "2025-02-01 00:00:00", "2025-02-01 01:00:00"),
        ]
        for query, start, end in cases:
            with self.subTest(query=query):
                selected, other, _ = chat_scope.apply_period(query, SCOPE)
                self.assertEqual((selected["start_time"], selected["end_time"], other), (start, end, None))
        with self.assertRaises(ValueError):
            chat_scope.apply_period("2025/02/15 하루 연료", SCOPE)
        a, b, _ = chat_scope.apply_period("2025년 1분기와 2025년 2분기 연료 비교", SCOPE)
        self.assertEqual(a["end_time"], b["start_time"])
        self.assertEqual(chat_scope.apply_period("2025년 4월 시행되는 규정", SCOPE)[0], SCOPE)

    def test_explicit_quarter_and_ambiguous_short_range(self):
        for query in ("2025년 Q2 연료", "fuel in 2025Q2"):
            selected, _, _ = chat_scope.apply_period(query, SCOPE)
            self.assertEqual(selected["start_time"], "2025-04-01 00:00:00")
        with self.assertRaises(ValueError):
            chat_scope.apply_period("2025년 1월 1일부터 3일까지 연료", SCOPE)

    def test_vessel_names_and_ids(self):
        boats = [{"ship_id": s, "ship_name": n} for s, n in
                 [("SHIP-10", "Orchid"), ("SHIP-101", "Orchid II"), ("OTHER", "Orchid")]]
        with patch.object(app, "vessels", return_value=boats):
            app._check_named_ship("Orchid II 연료", "SHIP-101")
            for q in ("ship_id=SHIP-10 본선 연료", "Orchid 연료", "SHIP-101 및 SHIP-10 연료"):
                with self.subTest(q=q), self.assertRaises(app.UserError):
                    app._check_named_ship(q, "SHIP-101")
        self.assertFalse(app._same_ship("SHIP-10", SCOPE))
        self.assertFalse(app._same_ship("SHIP101", SCOPE))

    def test_report_command_and_information(self):
        for q in ("What information belongs in a noon report?", "How do I write a noon report?"):
            self.assertFalse(chat_scope.report_requested(q))
            self.assertEqual(IntentRouterEngine._rule_intent(q, "NONE")[0], "RAG")
        for q in ("Please generate a noon report", "정오보고서 초안 작성해 줘"):
            self.assertTrue(chat_scope.report_requested(q))

    def test_vessel_scope(self):
        scopes = rule_guidance.vessel_scopes("산적화물선")
        self.assertEqual(scopes, {"산적화물선"})
        self.assertFalse(rule_guidance.vessel_scope_matches({"컨테이너선"}, scopes))
        self.assertTrue(rule_guidance.vessel_scope_matches({"컨테이너선"}, {"화물선"}))
        self.assertEqual(rule_guidance.vessel_scopes("산적화물선 및 화물선"), {"산적화물선", "화물선"})

    def test_no_auto_citation_and_inequality(self):
        r = IntentRouterEngine()
        evidence = [{"source": "Anchor.pdf", "page": 1, "content": "Check the chain links."}]
        with patch.object(r, "_preflight", return_value=("test", False)), patch.object(
                r, "_chat", return_value=("Tropical orchids bloom nightly.", {})) as model:
            answer = r.generate_grounded_response("How are anchors inspected?", intent="RAG",
                                                  reference_only=True, evidence=evidence)
        self.assertEqual(model.call_count, 2)
        self.assertNotIn("orchids", answer)
        self.assertEqual(r.last_generation_stats["cited_citations"], [])
        self.assertEqual(app.safe_response("x < 10 and y > 3. [1]"), "x < 10 and y > 3. [1]")

    def test_truncated_model_retry(self):
        r = IntentRouterEngine(model="test:latest")
        partial = RouterError("INCOMPLETE", "length")
        with patch.object(r, "_chat", side_effect=[partial, ("Hello.", {})]):
            self.assertEqual(r.generate_grounded_response("Hello", intent="CHAT"), "Hello.")
            self.assertEqual(r.last_generation_stats["answer_attempts"], 2)


class FuelTests(unittest.TestCase):
    @staticmethod
    def rows():
        return [dict(timestamp_utc=f"2025-01-01 00:{i*5:02d}:00", total_fuel_kg_s=1.0, sog_ms=5.0,
                     stw_ms=4.0, generator1_rpm=200.0, total_engine_power_w=7000.0,
                     fuel_dm_kg_s=float(i != 2), fuel_rm180_kg_s=0.0, fuel_rm380_kg_s=0.0,
                     fuel_unknown_kg_s=float(i == 2), fuel_classification_complete=1)
                for i in range(3)]

    def test_partial_carbon_and_older_unknown_flag(self):
        rows = self.rows()
        result = fc._calculate_rows(fc.timestamp(rows[0]["timestamp_utc"]), fc.timestamp(rows[-1]["timestamp_utc"]),
                                    dict(display_origin_utc=rows[0]["timestamp_utc"], source_sha256="0"*64),
                                    rows, fc.normalize_profile({"reference_year": 2025, "eua_price_eur": 80}))
        self.assertAlmostEqual(result["total_fuel_mt"], 0.6)
        self.assertAlmostEqual(result["co2_emissions_mt"], 0.9618)
        self.assertEqual(result["carbon_coverage_percent"], 50)
        self.assertEqual(result["ets"]["status"], "INCOMPLETE_CARBON_COVERAGE")
        self.assertIsNone(result["eu_ets_allowance_eua"])
        self.assertIsNone(result["eu_ets_cost_eur"])
        self.assertEqual(result["average_rpm"], 200)
        self.assertAlmostEqual(result["average_stw_kn"], 4 * 3600 / 1852)
        self.assertFalse(result["data_quality"]["complete"])

    def test_circular_heading(self):
        self.assertAlmostEqual(fc._mean_heading([350, 10]), 0)
        self.assertIsNone(fc._mean_heading([0, 180]))

    def test_comparison_units(self):
        left = dict(eeoi=10.0, eeoi_unit="gCO₂/(passenger·nm)")
        right = dict(eeoi=8.0, eeoi_unit="gCO₂/(t·nm)")
        row, = chat_scope.compare_rows(left, right)
        self.assertIn("passenger·nm", row[1])
        self.assertIn("t·nm", row[2])
        self.assertIn("비교 불가", row[3])
        right["eeoi_unit"] = left["eeoi_unit"]
        self.assertEqual(chat_scope.compare_rows(left, right)[0][3], "2.0000")


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "ops.db"
        db_init.init_maritime_db(self.path)
        self.scope = dict(SCOPE)
        with db_init.connect_writer(self.path) as c:
            c.execute("INSERT INTO vessel_particulars(ship_id,ship_name,ship_type,dwt,gt,data_source,is_simulated)"
                      " VALUES(?,?,?,?,?,?,?)", (SCOPE["ship_id"], "Orchid", "Container Ship", 60000, 50000, "test", 0))
            for instant in (SCOPE["start_time"], SCOPE["end_time"]):
                self.insert(c, instant)

    def insert(self, conn, instant, **changes):
        row = dict(ship_id=SCOPE["ship_id"], timestamp_utc=instant, sog=12, stw=14, latitude=35,
                   longitude=129, heading=90, me_rpm=120, me_power_kw=3000, foc_vlsfo_flow_t_h=3,
                   foc_lsmgo_flow_t_h=0, foc_lng_flow_t_h=0, data_source="test", source_ref="sensor",
                   is_simulated=0, data_quality_flag=0)
        return db_init.insert_telemetry(conn, {**row, **changes})

    def test_instant_precision_and_retransmission(self):
        with db_init.connect_writer(self.path) as c:
            for part in (".000100", ".000200"):
                self.assertEqual(self.insert(c, SCOPE["end_time"] + part)["status"], "INSERTED")
            self.assertEqual(self.insert(c, "2025-01-01T10:00:00.000100+09:00")["status"], "DUPLICATE_IDENTICAL")
            self.assertEqual(c.execute(f"SELECT {TELEMETRY_TIME} FROM telemetry_timeseries ORDER BY "
                                       f"{TELEMETRY_TIME} DESC LIMIT 1").fetchone()[0],
                             microseconds(SCOPE["end_time"] + ".000200"))

    def test_registered_efficiency_and_interval(self):
        with closing(sqlite3.connect(self.path)) as c:
            initial = standard_efficiency.read_inputs(c, SCOPE["ship_id"], SCOPE["start_time"], SCOPE["end_time"])
        profile = dict(eexi_attained=3.5, eexi_required=4.1, eexi_source_ref="technical file 7")
        extra = dict(transport_work=100000.0, transport_unit="t·nm", source_ref="cargo ledger 8")
        stored = standard_efficiency.save_inputs(self.path, SCOPE, profile, extra, initial["id"])
        self.assertNotEqual(initial["id"], stored["id"])
        with self.assertRaises(ValueError):
            standard_efficiency.save_inputs(self.path, SCOPE, profile, extra, initial["id"])
        result = MaritimeToolEngine(str(self.path)).calculate_cii_and_emissions(
            SCOPE["ship_id"], SCOPE["start_time"], SCOPE["end_time"])
        self.assertAlmostEqual(result["eeoi"], 93.42)
        self.assertEqual(result["eeoi_unit"], "gCO₂/(t·nm)")
        self.assertEqual(result["eeoi_source_ref"], "cargo ledger 8")
        self.assertEqual(result["eexi_attained"], 3.5)
        self.assertEqual(result["average_stw_kn"], 14.0)
        with closing(sqlite3.connect(self.path)) as c:
            later = standard_efficiency.read_inputs(c, SCOPE["ship_id"], SCOPE["end_time"], "2025-01-02 00:00:00")
        self.assertIsNone(later["extra"]["transport_work"])
        self.assertEqual(later["profile"], profile)

    def test_selected_latest_good_sample(self):
        with db_init.connect_writer(self.path) as c:
            self.insert(c, "2025-01-01 01:01:00", data_quality_flag=1)
            self.insert(c, "2025-01-02 00:00:00", latitude=49)
        with patch.object(app, "DB_PATH", self.path):
            chosen = app.latest_telemetry(SCOPE["ship_id"], SCOPE["start_time"], "2025-01-01 01:01:00")
            self.assertEqual(chosen["timestamp_utc"], SCOPE["end_time"])
            self.assertEqual(chosen["latitude"], 35)

    def test_report_uses_saved_fuel_and_carbon(self):
        with (patch.object(app, "DB_PATH", self.path),
              patch.object(app, "OUTPUT_DIR", self.root / "drafts"),
              patch.object(app, "BACKENDS", app.BackendRegistry())):
            ctx = app.validated_context(SCOPE["ship_id"], None, SCOPE["start_time"], SCOPE["end_time"])
            saved = app.calculate(ctx)
            with patch.object(app, "calculate", side_effect=AssertionError("Unexpected recalculation")):
                reused = app._use_saved_or_calculate(ctx, saved)
                self.assertEqual(reused["co2_emissions_mt"], saved["co2_emissions_mt"])
                try:
                    from docx import Document
                except ImportError as exc:
                    raise unittest.SkipTest(f"python-docx unavailable: {exc}")
                report = app.build_report("a" * 32, dict(context=ctx, saved_tool_result=saved,
                                         review_ack=True, report_type="정오보고서 초안"))
            tables = Document(report["path"]).tables
            found = [row.cells[1].text for table in tables for row in table.rows if row.cells[0].text == "연료 CF 기반 CO2"]
            self.assertEqual(len(found), 1)
            self.assertEqual(float(found[0]), saved["co2_emissions_mt"])

    def test_tool_engine_circular_heading_and_roro_scopes(self):
        with db_init.connect_writer(self.path) as c:
            c.execute("DELETE FROM telemetry_timeseries")
            self.insert(c, SCOPE["start_time"], heading=350)
            self.insert(c, SCOPE["end_time"], heading=10)
        res = MaritimeToolEngine(str(self.path)).calculate_cii_and_emissions(
            SCOPE["ship_id"], SCOPE["start_time"], SCOPE["end_time"]
        )
        self.assertAlmostEqual(res["stats"]["heading"]["mean"], 0.0)
        self.assertEqual(rule_guidance.vessel_scopes("로로화물선"), {"로로선"})
        self.assertEqual(rule_guidance.vessel_scopes("ro-ro passenger ship"), {"로로선"})

    def test_replaced_pdf_is_preserved(self):
        from remove_pdf_from_index import _retire_pdf
        src = self.root / "edition.pdf"
        old_digest = hashlib.sha256(b"old edition").hexdigest()
        src.write_bytes(b"new edition")
        action = _retire_pdf(self.root, src.name, old_digest, None, "regression")
        self.assertEqual(action, "kept_new_version")
        self.assertEqual(src.read_bytes(), b"new edition")

    def test_ready_status(self):
        empty = self.root / "empty.db"
        self.assertEqual(db_init.get_db_status(empty)["status"], "NOT_FOUND")
        empty.touch()
        self.assertNotEqual(db_init.get_db_status(empty)["status"], "READY")
        self.assertEqual(db_init.get_db_status(self.path)["status"], "READY")

    def test_live_worker_and_orphan(self):
        jobs = self.root / "jobs.db"
        first = app.JobStore(jobs)
        self.addCleanup(first.executor.shutdown)
        with first.connect() as c:
            c.execute("INSERT INTO ui_jobs(id,owner,kind,state,created,updated,payload,worker) VALUES"
                      "('test','test','copilot','running','0','0','{}',?)", (first.worker,))
        second = app.JobStore(jobs)
        self.addCleanup(second.executor.shutdown)
        self.addCleanup(second.lease.close)
        self.assertEqual(second.get("test", "test")["state"], "running")
        first.lease.close()
        third = app.JobStore(jobs)
        self.addCleanup(third.executor.shutdown)
        self.addCleanup(third.lease.close)
        self.assertEqual(third.get("test", "test")["state"], "interrupted")


if __name__ == "__main__":
    unittest.main()
