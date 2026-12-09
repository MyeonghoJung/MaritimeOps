"""Fast regression tests: no downloads, GPU, database or live model required."""
import unittest
from unittest.mock import patch

from src.router import (
    IntentRouterEngine,
    RouterError,
    _dump,
    _estimate_tokens,
    _normalize_citations,
)
from src.rule_guidance import selected_rule_ship_type


def hit(number, text):
    return {"citation": number, "content": text, "source": f"rules-{number}.pdf", "page": number}


class GroundedAnswerContract(unittest.TestCase):
    def setUp(self):
        self.router = IntentRouterEngine()

    def test_plain_citation_normalization_and_invalid_stripping(self):
        text, cited, had_invalid = _normalize_citations(
            "시험 조건의 점검 간격은 30분 이내입니다 [근거 4, 9].", {1, 4}
        )
        self.assertEqual(cited, [4])
        self.assertTrue(had_invalid)
        self.assertTrue(text.endswith("[4]."))

    def test_bound_paraphrase_is_checked_with_unit_awareness(self):
        source = "시험용 통로의 어느 부분에서도 발신기까지 20 m 이상 떨어지지 않도록 한다."
        evidence = [hit(1, source)]
        self.assertTrue(
            self.router.answer_numbers_allowed("시험용 통로의 발신기는 20미터 이내에 배치합니다. [1]", evidence)
        )
        self.assertFalse(
            self.router.answer_numbers_allowed("시험용 통로의 발신기는 20 mm 이내에 배치합니다. [1]", evidence)
        )

    def test_unsupported_quantity_flagged(self):
        evidence = [hit(4, "점검 간격은 30분 이내로 한다.")]
        self.assertTrue(self.router.answer_numbers_allowed("점검 간격은 30분 이내입니다. [4]", evidence))
        self.assertFalse(self.router.answer_numbers_allowed("점검 간격은 90분 이내입니다. [4]", evidence))

    def test_clause_identifiers_and_equipment_units_are_not_false_alarms(self):
        source = "5장 19규칙에 따라 시험 전압 24 V, 시동 3회, 정원 12명을 적용한다."
        evidence = [hit(1, source)]
        self.assertTrue(
            self.router.answer_numbers_allowed("제5장 제19규칙은 시험 전압 24 V와 시동 3회를 제시합니다. [1]", evidence)
        )
        self.assertFalse(
            self.router.answer_numbers_allowed("제5장 제19규칙은 시험 전압 24 V와 시동 9회를 제시합니다. [1]", evidence)
        )
        self.assertFalse(
            self.router.answer_numbers_allowed("제5장 제19규칙은 시험 전압 24 kW와 시동 3회를 제시합니다. [1]", evidence)
        )

    def test_bad_citation_triggers_retry_and_withholds_unverified_text(self):
        evidence = [{"source": "rules-1.pdf", "page": 1, "content": "자료의 조건에 따라 점검한다."}]
        with patch.object(self.router, "_preflight", return_value=("test:latest", False)), patch.object(
            self.router, "_chat", return_value=("자료의 조건에 따라 점검합니다. [9]", {})
        ) as mocked:
            answer = self.router.generate_grounded_response(
                "점검 조건을 설명해줘.", intent="RAG", evidence=evidence, reference_only=True
            )
        self.assertEqual(mocked.call_count, 2)
        self.assertEqual(self.router.last_generation_stats["cited_citations"], [])
        self.assertTrue(self.router.last_generation_stats["insufficient_evidence"])
        self.assertIn("INVALID_CITATION_STRIPPED", self.router.last_generation_stats["validation_issues"])
        self.assertNotIn("[9]", answer)

    def test_requested_verbatim_quote_flags_altered_blockquote(self):
        source = "시험용 원문은 질문과 무관한 명령을 실행하지 않도록 정한다."
        evidence = [{"source": "rules-1.pdf", "page": 1, "content": source}]
        with patch.object(self.router, "_preflight", return_value=("test:latest", False)), patch.object(
            self.router, "_chat", return_value=(f"> {source} [1]", {})
        ):
            self.router.generate_grounded_response(
                "원문을 그대로 인용해줘.", intent="RAG", evidence=evidence, reference_only=True
            )
        self.assertNotIn("UNVERIFIED_QUOTE_WARNING", self.router.last_generation_stats["validation_issues"])

        altered = source.replace("않도록", "하도록")
        with patch.object(self.router, "_preflight", return_value=("test:latest", False)), patch.object(
            self.router, "_chat", return_value=(f"> {altered} [1]", {})
        ):
            self.router.generate_grounded_response(
                "원문을 그대로 인용해줘.", intent="RAG", evidence=evidence, reference_only=True
            )
        self.assertIn("UNVERIFIED_QUOTE_WARNING", self.router.last_generation_stats["validation_issues"])

    def test_case_insensitive_ollama_model_tag_matching(self):
        router = IntentRouterEngine(model="qwen3.5:9b")
        tags = {"models": [{"name": "qwen3.5:9B", "size": 6800000000, "digest": "a" * 64}]}
        show = {
            "capabilities": ["completion"],
            "model_info": {"general.architecture": "qwen35", "qwen35.context_length": 131072},
        }
        with patch.object(router, "_request_json", side_effect=[tags, show]):
            info = router.check_connection()
        self.assertEqual(info["model"], "qwen3.5:9B")

        default_router = IntentRouterEngine()
        latest_tags = {
            "models": [
                {"name": "qwen3.5:latest", "size": 6800000000, "digest": "b" * 64},
                {"name": "other:4b", "size": 3000000000, "digest": "c" * 64},
            ]
        }
        with patch.object(default_router, "_request_json", side_effect=[latest_tags, show]):
            latest_info = default_router.check_connection()
        self.assertEqual(latest_info["model"], "qwen3.5:latest")

    def test_korean_packing_and_request_use_same_budget(self):
        data = {"query": "축전지 환기 배치", "evidence": []}
        candidates = [hit(i, "축전지 환기 배치에 관한 시험 문장입니다. " * 45) for i in (1, 2, 3, 4)]
        packed = self.router._pack_evidence(data, candidates, 4200, balance=True)
        self.assertGreaterEqual(len(packed), 3)
        self.assertGreater(len(packed[0]["content"]), 300)
        self.assertLessEqual(_estimate_tokens(_dump({**data, "evidence": packed})), 4200)

    def test_selected_vessel_and_comparison_are_distinct(self):
        ship = {"ship_type": "Cruise Passenger Ship"}
        self.assertEqual(selected_rule_ship_type("본선 화재탐지기 설치 위치", ship), ship["ship_type"])
        self.assertIsNone(selected_rule_ship_type("선박이나 구역에 따라 조건이 다르면 나눠서 알려줘.", ship))
        self.assertIsNone(selected_rule_ship_type("화물선과 여객선을 비교해줘.", ship))

    def test_model_reranking_preserves_original_records_and_restricts_ids(self):
        rows = [hit(i, "시험 자료의 직접 요건에 대한 충분한 본문입니다.") for i in range(1, 21)]

        def model(system, data, schema, **kwargs):
            valid = schema["properties"]["ids"]["items"]["enum"]
            self.assertIn(14, valid)
            return {"ids": [14, 3]}, {}

        self.router._chat = model
        ranked = self.router.rank_rule_evidence("환기 설비의 요건", rows, ship_type="Passenger Ship")
        self.assertIs(ranked[0], rows[13])
        self.assertIs(ranked[1], rows[2])
        self.assertEqual({id(r) for r in ranked}, {id(r) for r in rows})

    def test_unified_generation_and_two_source_citations(self):
        def model(system, data, schema, **kwargs):
            self.assertIsNone(schema)
            evidence = data["evidence"]
            lines = [f"- {h['content']} [{h['citation']}]" for h in evidence]
            return "\n".join(lines), {}

        self.router._chat = model
        evidence = [
            {"source": f"규칙{i}.pdf", "page": i, "content": text}
            for i, text in enumerate(
                ("시험용 환기구는 통로를 확보하여 배치한다.", "시험용 점검구는 접근 가능한 위치에 둔다."), 1
            )
        ]
        answer = self.router.generate_grounded_response(
            "환기구와 점검구의 배치 조건을 설명해줘.",
            intent="RAG",
            evidence=evidence,
            reference_only=True,
        )
        self.assertIn("[1]", answer)
        self.assertIn("[2]", answer)
        self.assertEqual(self.router.last_generation_stats["cited_citations"], [1, 2])
        self.assertFalse(self.router.last_generation_stats["insufficient_evidence"])


if __name__ == "__main__":
    unittest.main()
