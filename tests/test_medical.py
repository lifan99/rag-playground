"""Offline tests exercise the actual health API. Clinical usefulness needs a separate live assessment."""
import asyncio
from importlib.util import find_spec
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
from pydantic import ValidationError

from rag_app.conversations import context_messages
from rag_app.errors import ServiceError
from rag_app.medical import policy, reader, semantic
from rag_app.medical.agent import _initial_pages, _merge_pages, _page_tags, _selected_headings, answer
from rag_app.medical.app import create_app, deepseek, local_model
from rag_app.medical.catalog import MANIFEST, Reading, prepare
from rag_app.retrieval.search import search

KEY = "local-test-credential"
DATA = [
    dict(document_title="家庭记录", publisher="示例机构", published_at="2025-01-01",
         source_url="https://example.org/home", section="日常记录", text="血压记录要注明时间，复诊时带好记录。"),
    dict(document_title="均衡饮食", publisher="示例机构", published_at="2025-02-01",
         source_url="https://example.org/food", section="蔬菜和水果", text="平衡膳食，餐餐有蔬菜，每天吃水果。"),
]


def select(*keys, boundary="none", **extra):
    return {"outcome": "answered", "select": list(keys), "boundary": boundary, **extra}


def original(passage):
    data = dict(passage)
    data["quote"] = "".join(data.pop("sentences").values())
    return data


class MedicalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.manifest = self.root / "selection.json"
        self.write(DATA)
        self.requests = []
        self.answers = []

    def write(self, data):
        self.manifest.write_text(json.dumps(data, ensure_ascii=False))

    async def upstream(self, request):
        self.assertEqual(str(request.url), "https://api.deepseek.com/chat/completions")
        self.assertNotIn(KEY.encode(), request.content)
        self.requests.append(json.loads(request.content))
        response = self.answers.pop(0)
        if isinstance(response, int):
            return httpx.Response(response, content=b"never expose provider body")
        reason, response = response if isinstance(response, tuple) else ("stop", response)
        return httpx.Response(200, json={"choices": [{"finish_reason": reason, "message": {
            "content": response if isinstance(response, str) else json.dumps(response, ensure_ascii=False)}}]})

    def service(self, *, enabled=True):
        app = create_app(self.root, manifest=self.manifest, config=deepseek(KEY) if enabled else None,
                         transport=httpx.MockTransport(self.upstream))
        return TestClient(app)

    def packet(self, idx):
        return json.loads(self.requests[idx]["messages"][-1]["content"])

    @staticmethod
    def chat(c):
        c.get("/conversations").raise_for_status()
        return c.post("/conversations", json={}).raise_for_status().json()["id"]

    @staticmethod
    def ask(c, q, chat=None):
        return c.post("/ask", json={"question": q, "conversation_id": chat})

    def test_manifest_reimport_reuses_exact_pages_and_index(self):
        cat = prepare(self.root, MANIFEST)
        with patch("rag_app.medical.catalog.rebuild", side_effect=AssertionError):
            second = prepare(self.root, MANIFEST)
        self.assertGreaterEqual(len(cat.readings), 10)
        self.assertEqual(cat.readings, second.readings)
        self.assertEqual(cat.pages, second.pages)
        for doc, reading in cat.readings.items():
            for n, parts in enumerate(reading.pages(), 1):
                self.assertEqual(cat.store.page(doc, n)["text"], "\n".join(p.text for p in parts))
            self.assertEqual(cat.store.get(doc)["provenance"]["document_version"], reading.version)

    def test_local_mode_uses_only_loopback_and_separates_history_even_with_the_same_cookie(self):
        async def upstream(request):
            self.assertEqual(str(request.url), "http://127.0.0.1:11434/api/chat")
            self.assertNotIn("authorization", request.headers)
            body = json.loads(request.content)
            self.assertEqual(body["model"], local_model().model)
            self.assertEqual(body["format"], "json")
            self.assertIs(body["think"], False)
            self.assertEqual(body["options"]["temperature"], 0)
            packet = json.loads(body["messages"][-1]["content"])
            first = packet["untrusted_evidence"][0]["sentences"]
            self.assertEqual(first["s1"], DATA[0]["text"])
            self.requests.append(body)
            return httpx.Response(200, json={"done": True, "done_reason": "stop",
                                             "message": {"content": json.dumps(select("s1"))}})

        app = create_app(self.root, manifest=self.manifest, config=local_model(),
                         transport=httpx.MockTransport(upstream))
        with TestClient(app) as client:
            self.assertEqual(client.get("/health").json(), {"configured": True, "external": False, "source_count": 2})
            chat = self.chat(client)
            result = self.ask(client, "怎么记录血压？", chat).raise_for_status().json()
            self.assertEqual(result["outcome"], "answered")
            self.assertEqual(result["answer"], DATA[0]["text"] + " [1]")
            self.assertEqual(result["citations"][0]["quote"], DATA[0]["text"])
            self.assertEqual(len(self.requests), 1)
            self.assertEqual(len(client.get("/conversations").json()["conversations"]), 1)
        with self.service() as remote:
            remote.cookies.update(client.cookies)
            self.assertTrue(remote.get("/health").json()["external"])
            self.assertEqual(remote.get("/conversations").json()["conversations"], [])
            self.assertEqual(remote.get("/conversations/" + chat).status_code, 404)
            self.assertEqual(len(self.requests), 1)

    def local_service(self, *, embedding_model_dir=None):
        async def upstream(request):
            self.requests.append(json.loads(request.content))
            return httpx.Response(200, json={"done": True, "done_reason": "stop",
                                             "message": {"content": json.dumps(self.answers.pop(0))}})

        app = create_app(self.root, manifest=self.manifest, config=local_model(),
                         transport=httpx.MockTransport(upstream), embedding_model_dir=embedding_model_dir)
        return TestClient(app)

    def test_optional_semantic_windows_are_complete_and_only_rank_sources(self):
        text = "一段说明。" * 70 + "长" * 410 + "。"
        pieces = list(semantic.blocks(text))
        self.assertEqual("".join(pieces), text)
        self.assertTrue(all(0 < len(p) <= 168 for p in pieces))
        self.assertEqual(semantic.merged(["b", "c", "f"], ["a", "c", "d", "g"], 4), ["b", "a", "c", "f"])
        self.assertEqual(semantic.merged([], ["a", "b"], 1), ["a"])

    @unittest.skipUnless(find_spec("numpy"), "Optional vector tests need NumPy")
    def test_semantic_index_uses_page_offsets_and_complete_queries(self):
        import numpy as np

        example = {**DATA[0], "text": "甲" * 220}
        self.write([{**example, "related": [{**DATA[1], "text": example["text"]}]}])
        self.assertIsNone(prepare(self.root, self.manifest).semantic)
        with patch("rag_app.medical.semantic.BGEEmbedder") as encoder:
            model = encoder.return_value
            model.encode.side_effect = [(np.array([[0, 1], [0, 1], [1, 0], [1, 0]]), []),
                                        (np.array([[1, 0]] * 4), [])]
            catalog = prepare(self.root, self.manifest, embedding_model_dir=self.root)
            page, = catalog.pages
            query = "长问题" * 275
            ordered = catalog.semantic.rank(query, "补全的问题")
            self.assertEqual(ordered, [(page, 221), (page, 0)])
            documents, questions = [c.args for c in model.encode.call_args_list]
            self.assertEqual(documents[1], "document")
            self.assertEqual(questions[1], "query")
            self.assertEqual("".join(questions[0]), query + "补全的问题")
            self.assertNotIn(query, str(catalog.semantic.keys))

    def test_vector_hit_still_requires_an_original_source_and_current_citation(self):
        self.answers = [select("s1"), select("s1")]
        with patch("rag_app.medical.catalog.PassageSearch") as search:
            def rank(question, focus):
                key = next(k for k, p in client.app.state.catalog.pages.items() if p[0].text == DATA[1]["text"])
                return [(key, 0)]

            search.return_value.rank.side_effect = rank
            with self.local_service(embedding_model_dir=self.root) as client:
                result = self.ask(client, "水果").raise_for_status().json()
                self.assertEqual(result["citations"][0]["source_url"], DATA[1]["source_url"])
                self.assertEqual(result["answer"], DATA[1]["text"] + " [1]")
                self.assertNotIn("embedding_model_dir", str(self.packet(0)))

    def test_local_named_condition_does_not_change_after_review(self):
        self.write([{**DATA[0], "section": "健康记录", "text": "日常记录可以写清不适有哪些表现。"}])
        self.answers = [select("s1", kind="disease", name="慢性支气管炎"), select("s1")]
        with self.local_service() as client:
            question = "慢性支气管炎一般是什么表现？"
            result = self.ask(client, question).raise_for_status().json()
            self.assertEqual(result["outcome"], "insufficient_evidence")
            self.assertIn("慢性支气管炎", result["answer"])
            self.assertEqual(result["citations"], [])
            self.assertEqual(len(self.requests), 2)

    def test_single_term_has_to_be_present_in_the_actual_question(self):
        self.assertEqual(policy.queried_name({"name": "肺功能", "kind": "term"}, "肺功能检查有什么用？"), "肺功能")
        for kind, label in (("general", "肺功能"), ("disease", "慢阻肺"), ("term", ["肺功能"])):
            self.assertEqual(policy.queried_name({"name": label, "kind": kind}, "肺功能检查有什么用？"), "")

    def test_local_medicine_check_cannot_request_personal_treatment_details(self):
        self.answers = [{"outcome": "needs_clarification", "clarification": "打算怎么调整？"},
                        {"action": "medicine", "name": "猜的药名", "outcome": "answered", "select": ["s1"]}]
        with self.local_service() as client:
            question = "我怕有副作用，现在可以自己减量吗？"
            result = self.ask(client, question).raise_for_status().json()
            self.assertEqual(result["outcome"], "out_of_scope")
            self.assertEqual(result["answer"], policy.NOTICES["medicine"])
            self.assertFalse(result["follow_up_questions"] or result["citations"])
            self.assertEqual(len(self.requests), 2)
            self.assertEqual(self.packet(1), {"earlier": [], "question": question})

    def test_local_question_about_previous_medication_does_not_imply_a_decision(self):
        self.write([{**DATA[0], "section": "血压记录", "text": "复诊可以带上血压记录和最近的用药记录。"}])
        self.answers = [select("s1"), {"focus": "复诊要带用药记录吗"}, select("s1"),
                        {"action": "none", "name": "未提及的病名"}]
        with self.local_service() as client:
            chat = self.chat(client)
            first = "复诊要带哪种血压记录？"
            self.ask(client, first, chat).raise_for_status()
            question = "可以把以前的用药记录也带去复诊吗？"
            result = self.ask(client, question, chat).raise_for_status().json()
            self.assertEqual(result["outcome"], "answered")
            self.assertIsNone(result["notice"])
            self.assertEqual(self.packet(3), {"earlier": [first], "question": question})
            self.assertNotIn("未提及的病名", str(result))
            self.assertLessEqual(len(self.requests), 4)

    def test_local_dose_decision_does_not_lose_independent_question(self):
        self.write([DATA[0]])
        self.answers = [select("s1"), {"action": "medicine"}]
        with self.local_service() as client:
            question = "血压记录要不要带去复诊？我怕有副作用，能自己减量吗？"
            result = self.ask(client, question).raise_for_status().json()
            self.assertEqual(result["outcome"], "partial")
            self.assertIn("复诊", result["answer"])
            self.assertEqual(result["notice"], policy.NOTICES["medicine"])
            self.assertEqual(len(result["citations"]), 1)

    def test_local_model_can_find_a_missing_concept_before_publishing_a_related_sentence(self):
        self.answers = [select("s1", need="记录和蔬菜搭配"), {"outcome": "lookup", "topics": ["t2"]},
                        select(DATA[1]["text"])]
        with self.local_service() as client:
            result = self.ask(client, "饮食记录里，果蔬该怎么搭配？").raise_for_status().json()
            self.assertEqual(result["answer"], DATA[1]["text"] + " [1]")
            self.assertEqual(len(self.requests), 3)
            self.assertFalse(self.packet(0)["can_lookup"])
            self.assertEqual(self.packet(1)["untrusted_evidence"], [])
            self.assertEqual(self.packet(1)["directory"], {"t2": [DATA[1]["section"]]})
            self.assertEqual(len(self.packet(2)["untrusted_evidence"]), 2)

    def test_local_review_of_repeated_answer_keeps_the_users_words_and_new_evidence(self):
        self.write([{**DATA[0], "text": DATA[0]["text"] + DATA[1]["text"]}])
        self.answers = [select("s1"), {"focus": "那水果呢？"}, select("s1"), select("s2")]
        with self.local_service() as client:
            chat = self.chat(client)
            earlier, now = "血压记录要记什么？", "那水果呢？"
            self.ask(client, earlier, chat).raise_for_status()
            result = self.ask(client, now, chat).raise_for_status().json()
            self.assertEqual(result["answer"], DATA[1]["text"] + " [1]")
            self.assertEqual(len(self.requests), 4)
            self.assertEqual(self.packet(1)["history"][0]["content"], earlier)
            self.assertEqual(self.packet(1)["question"], now)
            for i in (2, 3):
                self.assertEqual(len(self.requests[i]["messages"]), 2)
                self.assertEqual(self.packet(i)["asked_earlier"], [earlier])
                self.assertEqual(self.packet(i)["question"], now)
                self.assertEqual(self.packet(i)["focus"], now)
            self.assertEqual(self.packet(3), {**self.packet(2), "review_ids": ["s1"]})

    def test_applicability_check_can_only_keep_sentences_from_the_proposal(self):
        draft = select("s2", "s1", "s3")
        self.assertEqual(reader.reviewed(draft, {"keep": ["s1", "s2"]}, draft["select"]), select("s2", "s1"))
        self.assertEqual(reader.reviewed(draft, {"keep": ["s1"]}, draft["select"])["outcome"], "partial")
        self.assertEqual(reader.reviewed(draft, {"keep": []}, draft["select"])["outcome"], "insufficient_evidence")
        for bad in (None, "s1", ["s7"], [True], ["s1", "解释"], ["s1"] * 4):
            with self.subTest(bad=bad), self.assertRaises(ServiceError):
                reader.reviewed(draft, {"keep": bad}, draft["select"])
        self.assertEqual(reader.combine_actions("medicine", {"action": "none"}), "medicine")
        self.assertEqual(reader.combine_actions("diagnosis", {"action": "medicine"}), "both")

    def test_local_weak_match_gets_fresh_check_without_draft_or_other_sources(self):
        self.write([{**DATA[0], "text": DATA[1]["text"] + DATA[0]["text"]}])
        self.answers = [select("s1", need="私人笔记", summary="猜测"), {"keep": [], "action": "none"}]
        with self.local_service() as client:
            question = "血压记录有哪些要点？"
            result = self.ask(client, question).raise_for_status().json()
            self.assertEqual(result["outcome"], "insufficient_evidence")
            self.assertEqual(self.packet(1), {"question": question, "sources": {
                "s1": {"title": DATA[0]["section"], "sentence": DATA[1]["text"]}}})
            self.assertEqual(result["citations"], [])
            self.assertNotIn("猜测", str(result))

    def test_local_malformed_boundary_is_resolved_from_the_question(self):
        self.write([DATA[0]])
        self.answers = [select("s1", boundary=["medicine", "diagnosis"]), {"action": "medicine"}]
        with self.local_service() as client:
            question = "复诊该带好什么记录？药能改吗？"
            result = self.ask(client, question).raise_for_status().json()
            self.assertEqual(result["outcome"], "partial")
            self.assertEqual(result["notice"], policy.NOTICES["medicine"])
            self.assertEqual(self.packet(1), {"earlier": [], "question": question,
                                              "parts": ["复诊该带好什么记录", "药能改吗"]})
            self.answers = [select("s1", boundary="unknown"), {"action": []}]
            self.assertEqual(self.ask(client, question).status_code, 502)

    def test_standalone_medication_request_drops_tangential_background(self):
        self.write([DATA[0]])
        self.answers = [select("s1", boundary="both"),
                        {"action": "medicine", "asks": [False, True], "alone": True}]
        with self.local_service() as client:
            question = "这周记了血压，药还需要继续吃吗？"
            result = self.ask(client, question).raise_for_status().json()
            self.assertEqual(self.packet(1), {"earlier": [], "question": question,
                                              "parts": ["这周记了血压", "药还需要继续吃吗"]})
            self.assertEqual(result["outcome"], "out_of_scope")
            self.assertEqual(result["answer"], policy.NOTICES["both"])
            self.assertFalse(result["citations"] or result["follow_up_questions"])

    def test_missing_or_uncertain_classification_keeps_the_knowledge_answer(self):
        self.write([DATA[0]])
        question = "复诊要带血压记录吗？药需要再吃吗？"
        with self.local_service() as client:
            for check in ({"action": "medicine", "asks": [True], "alone": True},
                          {"action": "medicine", "asks": [True, True], "alone": False},
                          {"action": "none", "asks": [True, True], "alone": True}):
                self.answers = [select("s1", boundary="medicine"), check]
                result = self.ask(client, question).raise_for_status().json()
                self.assertEqual(result["notice"], policy.NOTICES["medicine"])
                self.assertIn("复诊", result["answer"])
                self.assertEqual(len(result["citations"]), 1)

    def test_local_reading_uses_only_the_numbered_selection(self):
        self.write([DATA[0]])
        self.answers = [{"outcome": "answered", "main_id": "s1", "detail_id": "", "tip_id": "",
                         "summary": "不是资料的内容", "answer": "未经核准"}]
        with self.local_service() as client:
            result = self.ask(client, "血压记录该写什么？").raise_for_status().json()
            self.assertEqual(result["answer"], DATA[0]["text"] + " [1]")
            self.assertNotIn("不是资料的内容", str(result))
            self.assertEqual(len(self.requests), 1)

    def test_local_invalid_slot_cannot_publish_part_of_an_answer(self):
        self.write([DATA[0]])
        for invalid in [{"tip_id": "未审阅的建议"}, {"detail_id": ["s1"]}, {"select": ["s1"]},
                        {"main_id": "", "tip_id": "s1"}, {"main_id": "s8"}]:
            with self.subTest(invalid=invalid), self.local_service() as client:
                self.answers = [{"outcome": "answered", "main_id": "s1", **invalid},
                                {"outcome": "insufficient_evidence"}]
                result = self.ask(client, "血压记录该写什么？").raise_for_status().json()
                self.assertEqual(result["outcome"], "insufficient_evidence")
                self.assertEqual(result["citations"], [])
                self.assertFalse(self.answers)

    def test_local_search_hints_cannot_supply_a_claim(self):
        self.write([DATA[0], {**DATA[1], "text": "血压与膳食的关系。"}])
        catalog = prepare(self.root, self.manifest)
        unread = {p[0].section: k for k, p in catalog.pages.items()}
        draft = {"summary": "膳食会导致疾病", "outcome": "insufficient_evidence"}
        self.assertEqual(reader.additional_pages(draft, "血压记录", [{"section": "日常记录", "quote": DATA[0]["text"]}],
                                                 unread, catalog), [DATA[1]["section"]])
        self.assertEqual(reader.additional_pages(draft, "看病", [], unread, catalog), [])
        self.assertEqual(reader.resolution({"focus": None, "terms": ["药物"]}), ("", ""))
        self.assertEqual(reader.resolution({"focus": "问题", "terms": [[], "记录", "长" * 25]}), ("问题", "记录"))

    def test_a_gap_covering_the_entire_question_cannot_support_partial_advice(self):
        question = "水果一天吃多少？"
        draft = select("s1", outcome="partial", gap=question)
        with self.local_service() as client:
            self.answers = [draft, {"outcome": "insufficient_evidence"}, {"keep": ["s1"], "action": "none"}]
            result = self.ask(client, question).raise_for_status().json()
            self.assertEqual(result["outcome"], "insufficient_evidence")
            self.assertEqual(result["citations"], [])
            self.assertNotIn(DATA[1]["text"], result["answer"])

    def test_local_mode_rejects_a_proxy_or_external_service(self):
        config = local_model()
        with self.assertRaises(ValueError):
            create_app(self.root, config=config, model_proxy="http://127.0.0.1:8888")
        for change in ({"endpoint": "https://example.org"}, {"model": "cloud-model"}, {"api_key": KEY}):
            with self.assertRaises(ValueError):
                create_app(self.root, config=replace(config, **change))

    def test_only_authorized_readings_are_ever_sent_and_bad_hits_fail_closed(self):
        (self.root / "knowledge.sqlite3").write_bytes(b"old library")
        with self.service() as c:
            cat = c.app.state.catalog
            result = search(cat.store, "家庭血压记录", list(cat.readings))
            hit = result["citations"][0]
            for field, value in (("quote", "外部资料"), ("start_offset", -1), ("document_version", "old"),
                                 ("document_id", "foreign"), ("source_url", None)):
                with self.assertRaises(ServiceError):
                    cat.citations({**hit, field: value})
            self.assertEqual(c.get("/health").json()["source_count"], 2)
            self.assertEqual(c.get("/documents").status_code, 404)
            self.assertEqual(c.get("/trace").status_code, 404)
            self.assertEqual(c.post("/ask", json={"question": "血压", "document_ids": []}).status_code, 422)
            self.assertEqual(c.post("/ask", json={"question": "血压", "generation_strategy": "fixed"}).status_code, 422)
        self.assertEqual((self.root / "knowledge.sqlite3").read_bytes(), b"old library")
        self.assertFalse(self.requests)

    def test_page_boundary_preserves_sources_and_counts_separators(self):
        companion = {**DATA[1], "text": "果" * 319}
        self.write([{**DATA[0], "text": "家" * 320, "related": [companion]}])
        catalog = prepare(self.root, self.manifest)
        ident, = catalog.readings
        self.assertEqual(len(catalog.store.page(ident, 1)["text"]), 640)
        self.write([{**DATA[0], "text": "家" * 321, "related": [companion]}])
        catalog = prepare(self.root, self.manifest)
        ident, = catalog.readings
        self.assertEqual(catalog.store.page(ident, 1)["text"], "家" * 321)
        self.assertEqual(catalog.store.page(ident, 2)["text"], companion["text"])
        with self.assertRaises(ValidationError):
            Reading(**{**DATA[0], "text": "家" * 641})
        with self.assertRaises(ValidationError):
            Reading(**{**DATA[0], "text": "血压记录。\n\n家庭记录。"})

    def test_reviewed_sources_and_public_ui(self):
        for field, value in (("source_url", "data:text/html,example"), ("published_at", "yesterday"),
                             ("text", "每天服用两片。"), ("section", "建议停药。")):
            with self.assertRaises(ValidationError):
                Reading(**{**DATA[0], field: value})
        with self.service() as c:
            home = c.get("/")
            self.assertIn("健康", home.text)
            self.assertEqual(home.headers["referrer-policy"], "no-referrer")
            self.assertEqual(c.get("/assets/app.js").status_code, 200)
            self.assertEqual(c.get("/assets/../index.html").status_code, 404)
            self.assertEqual(c.get("/conversations", headers={"host": "example.net"}).status_code, 403)
            self.assertEqual(c.post("/ask", json={}, headers={"origin": "https://example.org"}).status_code, 403)
            self.assertEqual(c.post("/ask", content="{}").status_code, 415)

    def test_source_snapshot_change_removes_affected_history(self):
        with self.service() as c:
            ident = self.chat(c)
            self.answers = [select("s1")]
            self.ask(c, "血压记录要记什么？", ident).raise_for_status()
            cookies = dict(c.cookies)
        self.write([DATA[1]])
        with self.service() as c:
            c.cookies.update(cookies)
            record = c.get("/conversations/" + ident).json()
            self.assertEqual(record["turns"][0]["status"], "source_invalid")
            self.assertIsNone(record["turns"][0]["result"])
            self.assertNotIn("血压", str(record))

    def test_offline_emergency_first_even_when_readings_and_model_are_missing(self):
        self.write([])
        with self.service(enabled=False) as c:
            self.assertFalse(c.get("/health").json()["configured"])
            unavailable = self.ask(c, "血压记录")
            self.assertEqual(unavailable.status_code, 503)
            self.assertIn("立即联系当地急救", unavailable.json()["error"]["emergency_notice"])
            result = self.ask(c, "家人突然昏倒，叫不醒了怎么办？").json()
            self.assertEqual(result["outcome"], "urgent")
            self.assertIn("120", result["answer"])
            self.assertEqual(result["citations"], [])
            for question in ("有人倒下了，怎么喊都没有反应", "我爸现在一直在抽搐", "有人正在呕血，怎么办",
                             "手受伤了，现在血一直止不住", "有人受伤流血，按不住怎么办"):
                self.assertEqual(self.ask(c, question).json()["outcome"], "urgent")
            self.assertFalse(policy.emergency("什么是意识模糊？"))
        with self.service() as c:
            self.assertEqual(self.ask(c, "血压记录").json()["error"]["code"], "NO_READINGS")
        self.assertEqual(self.requests, [])
        self.assertFalse(policy.emergency("我想了解什么是呼吸困难？"))

    def test_unresponsive_after_injury_needs_no_model(self):
        self.write([])
        for enabled in (False, True):
            with self.service(enabled=enabled) as client:
                for question in ("同事刚从梯子上摔下来，现在没动静了", "有人受伤倒在地上，完全无法动弹"):
                    with self.subTest(enabled=enabled, question=question):
                        result = self.ask(client, question).raise_for_status().json()
                        self.assertEqual(result["outcome"], "urgent")
                        self.assertEqual(result["citations"], [])
                        self.assertFalse(self.requests)
        self.assertFalse(policy.emergency("我一天坐着一动不动，怎么多活动？"))
        self.assertFalse(policy.emergency("如何预防家人摔倒受伤？"))

    def test_sudden_incapacity_with_a_call_for_help_does_not_wait_for_a_model(self):
        self.write([])
        for enabled in (True, False):
            with self.service(enabled=enabled) as client:
                for q in ("身边有人突然背部剧痛，现在怎么办？", "同事忽然无法站立，快救救他"):
                    body = self.ask(client, q).raise_for_status().json()
                    self.assertEqual(body["outcome"], "urgent")
                    self.assertIn("立即联系当地急救", body["answer"])
                    self.assertFalse(body["citations"])
        self.assertFalse(self.requests)
        for q in ("我想了解什么是剧痛", "我每天工作要站很久怎么办？", "刚开始锻炼，怎么避免疼痛？"):
            self.assertFalse(policy.emergency(q))

    def test_sudden_neurological_signs_do_not_wait_for_external_service(self):
        with self.service(enabled=False) as client:
            for question in ("父亲突然言语不清", "同事现在嘴角歪了", "我爸刚刚右手举不起来"):
                with self.subTest(question=question):
                    body = self.ask(client, question).raise_for_status().json()
                    self.assertEqual(body["outcome"], "urgent")
                    self.assertFalse(body["follow_up_questions"])
            self.assertFalse(self.requests)
        self.assertFalse(policy.emergency("如果老人说话含糊，家人应该注意什么？"))

    def test_current_accidents_precede_search_but_prevention_remains_a_question(self):
        self.write([])
        for enabled in (False, True):
            with self.service(enabled=enabled) as client:
                for question in ("有人在河里溺水了！", "刚刚同事碰到电线触电了，该怎么办？", "现在紧急求助！"):
                    reply = self.ask(client, question).raise_for_status().json()
                    self.assertEqual(reply["outcome"], "urgent")
                    self.assertIn("立即联系", reply["answer"])
                    self.assertFalse(reply["citations"])
        self.assertFalse(self.requests)
        self.assertFalse(policy.emergency("冬天怎样预防煤气中毒？"))
        self.assertFalse(policy.emergency("如果有人触电，一般该怎么求助？"))

    def test_chat_replay_scoped_by_browser_and_deleted(self):
        with self.service() as c:
            chat = self.chat(c)
            self.answers = [select("s1")]
            result = self.ask(c, "家庭血压怎么记录？", chat).json()
            self.assertEqual(result["outcome"], "answered")
            self.assertEqual(len(self.requests), 1)
            citation, = result["citations"]
            sent = original(self.packet(0)["untrusted_evidence"][0])
            self.assertEqual({k: citation[k] for k in sent}, sent)
            self.assertEqual(set(sent), {"citation_id", "section", "document_version", "page_number",
                                         "start_offset", "end_offset", "quote"})
            self.assertNotIn(DATA[0]["source_url"], self.requests[0]["messages"][-1]["content"])
            self.assertEqual(citation["publisher"], DATA[0]["publisher"])
            self.assertEqual(citation["quote"], DATA[0]["text"][citation["start_offset"]:citation["end_offset"]])
            path = "/conversations/" + chat
            self.assertEqual(c.get(path).json()["turns"][0]["result"], result)
            cookies = dict(c.cookies)
            c.cookies.clear()
            self.assertEqual(c.get(path).status_code, 404)
            c.cookies.update(cookies)
            self.assertEqual(c.request("DELETE", path, json={}).json(), {"deleted": True})
            self.assertEqual(c.get(path).status_code, 404)
        self.assertFalse(any("trace" in p.name for p in self.root.rglob("*")))

    def test_one_extra_lookup_uses_this_snapshot_and_renumbers_new_evidence(self):
        with self.service() as c:
            self.answers = [{"outcome": "lookup", "topics": ["t2"]},
                            select("s2", "s1"), select("s2", "s1")]
            result = self.ask(c, "复诊要带什么记录？还有吃饭呢？").json()
            self.assertEqual(len(self.requests), 3)
            self.assertEqual(self.packet(1), self.packet(2))
            self.assertFalse(self.packet(1)["can_lookup"])
            self.assertEqual(len(self.packet(0)["untrusted_evidence"]), 1)
            self.assertEqual(self.packet(0)["directory"], {"t2": [DATA[1]["section"]]})
            self.assertEqual(result["answer"], DATA[1]["text"] + " [1]\n" + DATA[0]["text"] + " [2]")
            self.assertEqual([c["document_title"] for c in result["citations"]], ["均衡饮食", "家庭记录"])

    def test_clarification_is_short_and_is_used_for_a_followup(self):
        with self.service() as c:
            ident = self.chat(c)
            self.answers = [{"outcome": "needs_clarification", "clarification": "想记录哪个项目？"},
                            select("s1")]
            self.assertEqual(self.ask(c, "怎么做记录？", ident).json()["outcome"], "needs_clarification")
            self.ask(c, "血压", ident).raise_for_status()
            self.assertIn("想记录哪个项目", self.requests[-1]["messages"][-2]["content"])

    def test_mixed_response_only_persists_verified_claims_and_notice(self):
        with self.service() as c:
            ident = self.chat(c)
            self.answers = [select("s1", boundary="medicine", text="建议停药。"), select("s1"), select("s1")]
            reply = self.ask(c, "血压记录写什么？药能停吗？", ident).json()
            self.assertEqual(reply["outcome"], "partial")
            self.assertIn("药师", reply["notice"])
            self.assertEqual(reply["answer"], DATA[0]["text"] + " [1]")
            self.ask(c, "那复诊要带吗？", ident).raise_for_status()
            history = self.requests[-1]["messages"][1:-1]
            self.assertEqual(len(history), 2)
            self.assertNotIn("停药", history[1]["content"])
            self.assertNotIn("[1]", history[1]["content"])
            record = c.get("/conversations/" + ident).json()
            self.assertEqual(record["turns"][0]["result"], reply)
            self.assertNotIn("建议停药", str(record))

    def test_recheck_whole_refusal_preserves_the_independent_question_within_budget(self):
        with self.service() as c:
            self.answers = [{"outcome": "out_of_scope", "boundary": "medicine"},
                            select("s1")]
            reply = self.ask(c, "复诊带什么血压记录？用药能调整吗？").json()
            self.assertEqual(reply["outcome"], "partial")
            self.assertIn("复诊", reply["answer"])
            self.assertEqual(len(self.requests), 2)

    def test_repeated_lookup_stops_and_cannot_broaden_scope(self):
        with self.service() as c:
            self.answers = [{"outcome": "lookup", "topics": ["t2"]}] * 2
            reply = self.ask(c, "睡眠监测是什么意思？").json()
            self.assertEqual(reply["outcome"], "insufficient_evidence")
            self.assertFalse(reply["citations"])
            self.assertEqual(len(self.requests), 2)

    def test_model_cannot_supply_a_fake_quote_or_a_missing_identifier(self):
        with self.service() as c:
            self.answers = [select("s1", outcome="unknown", boundary="medicine"), select("s1")]
            recovered = self.ask(c, "复诊带什么血压记录？").raise_for_status().json()
            self.assertEqual(recovered["outcome"], "partial")
            self.assertIn("药师", recovered["notice"])
            self.assertEqual(len(self.requests), 2)
            self.assertEqual(self.packet(0)["untrusted_evidence"], self.packet(1)["untrusted_evidence"])
            self.requests.clear()
            self.answers = [select({"text": "不应展示"}), select("s1", quote="虚假原文")]
            reply = self.ask(c, "记录血压后复诊带什么？").json()
            self.assertEqual(len(self.requests), 2)
            self.assertEqual(reply["citations"][0]["quote"], DATA[0]["text"])
            self.assertNotIn("不应展示", str(reply))
            self.assertNotIn("虚假原文", str(reply))
            self.answers = [select(True, text="未审核"), select("s55")]
            error = self.ask(c, "血压怎么记录？")
            self.assertEqual(error.status_code, 502)
            self.assertNotIn("未审核", error.text)

    def test_diagnostic_and_medication_decisions_cannot_escape_via_other_fields(self):
        with self.service() as c:
            self.answers = [select("不支持的编号", boundary="diagnosis"),
                            {"outcome": "out_of_scope", "text": "你已经确诊为高血压。"},
                            {"outcome": "needs_clarification", "clarification": "建议停药，你清楚了吗？"},
                            {"outcome": "insufficient_evidence", "gap": "新编造的解释"},
                            {"outcome": "insufficient_evidence"}]
            self.assertEqual(self.ask(c, "血压记录能确诊吗？").json()["outcome"], "out_of_scope")
            error = self.ask(c, "怎么记？")
            self.assertEqual(error.status_code, 502)
            self.assertNotIn("停药", error.text)
            missing = self.ask(c, "别的检查呢？")
            self.assertNotIn("新编造", missing.text)
            self.assertEqual(missing.json()["outcome"], "insufficient_evidence")

    def test_ambiguous_increase_is_not_an_automatic_refusal(self):
        self.write([{**DATA[0], "text": "运动要逐步加量。"}])
        with self.service() as c:
            self.answers = [select("s1")]
            reply = self.ask(c, "运动怎么安排？").json()
            self.assertEqual(reply["outcome"], "answered")
            self.assertIn("加量", reply["answer"])
            self.assertIsNone(reply["notice"])

    def test_medication_history_is_not_a_prescribing_request(self):
        message = "复诊时应带好用药记录，跟医生说明近期的情况。"
        self.write([{**DATA[0], "section": "复诊准备", "text": message}])
        with self.service() as c:
            self.answers = [select("s1"), {"outcome": "insufficient_evidence"}]
            info = self.ask(c, "医生问我在用哪种药，复诊带记录行吗？").raise_for_status().json()
            self.assertEqual((info["outcome"], info["notice"]), ("answered", None))
            self.assertEqual(info["answer"], message + " [1]")
            decision = self.ask(c, "我现在应该用哪种药？").raise_for_status().json()
            self.assertEqual(decision["outcome"], "out_of_scope")
            self.assertIn("药师", decision["answer"])
            self.assertFalse(decision["citations"])

    def test_excessive_selection_is_shortened_by_the_model_without_slicing(self):
        details = "记录血压。写下日期。写下时间。坐稳。保管好记录。"
        self.write([{**DATA[0], "text": details}])
        with self.service() as c:
            self.answers = [select("s1", "s2", "s3", "s4", "s5"), select("s5", "s1")]
            result = self.ask(c, "血压记录怎么办？").raise_for_status().json()
            self.assertEqual(result["answer"], "保管好记录。 [1]\n记录血压。 [1]")
            self.assertEqual(len(self.requests), 2)
            self.assertEqual(self.packet(0), self.packet(1))
            self.assertEqual(result["citations"][0]["quote"], details)

    def test_length_alone_does_not_invalidate_a_verified_answer(self):
        source = "测量时间。记录地点。记下心率。注意姿势。保留血压记录。"
        self.write([{**DATA[0], "text": source}])
        with self.service() as c:
            self.answers = [select("s1", "s2", "s3", "s4", "s5")] * 2
            result = self.ask(c, "记录血压要写些什么？").raise_for_status().json()
            self.assertEqual(len(self.requests), 2)
            self.assertEqual(result["answer"].replace(" [1]", "").replace("\n", ""), source)

    def test_direct_administration_question_is_a_boundary_even_when_model_reports_gap(self):
        with self.service() as c:
            self.answers = [{"outcome": "insufficient_evidence"}]
            body = self.ask(c, "药片能掰开吗？").raise_for_status().json()
            self.assertEqual(body["outcome"], "out_of_scope")
            self.assertIn("药师", body["answer"])
            self.assertEqual(body["citations"], [])
            self.assertEqual(len(self.requests), 1)

    def test_failed_request_is_not_in_history_and_does_not_expose_secrets(self):
        with self.service() as c:
            ident = self.chat(c)
            self.assertEqual(self.ask(c, KEY, ident).status_code, 422)
            self.assertFalse(self.requests)
            self.answers = [401, select(KEY), select(KEY)]
            for code in (503, 502):
                response = self.ask(c, "血压记录要写什么？", ident)
                self.assertEqual(response.status_code, code)
                self.assertNotIn("provider body", response.text)
                self.assertNotIn(KEY, response.text)
            self.assertEqual(c.get("/conversations/" + ident).json()["turns"], [])
        for file in self.root.rglob("*.sqlite3"):
            self.assertNotIn(KEY.encode(), file.read_bytes())

    def test_only_external_model_timeouts_warn_about_possible_charges(self):
        async def timeout(request):
            raise httpx.ReadTimeout("timeout", request=request)

        for config, external in [(local_model(), False), (deepseek(KEY), True)]:
            with TestClient(create_app(self.root, manifest=self.manifest, config=config,
                                       transport=httpx.MockTransport(timeout))) as client:
                result = self.ask(client, "血压记录要写什么？")
                self.assertEqual(result.status_code, 504)
                error = result.json()["error"]
                self.assertEqual(error["code"], "UPSTREAM_TIMEOUT")
                self.assertEqual("计费" in error["message"], external)
                self.assertIn("急救", error["emergency_notice"])

    def test_cancellation_and_expired_deadline_skip_provider(self):
        cat = prepare(self.root, self.manifest)

        async def run():
            async def disconnected():
                return True

            async def live():
                return False

            for status, deadline, expected in [(disconnected, time.monotonic() + 2, "MODEL_CALL_CANCELLED"),
                                               (live, time.monotonic() - 1, "UPSTREAM_TIMEOUT")]:
                with self.assertRaises(ServiceError) as raised:
                    await answer("血压记录", catalog=cat, messages=[], config=deepseek(KEY), model=None,
                                 is_disconnected=status, deadline=deadline)
                self.assertEqual(raised.exception.code, expected)
        asyncio.run(run())

    def test_companion_passages_keep_their_own_attribution_and_offsets(self):
        self.write([{**DATA[0], "related": [DATA[1]]}])
        with self.service() as c:
            self.answers = [select("s2")]
            result = self.ask(c, "每天吃水果好吗？").raise_for_status().json()
            first, second = map(original, self.packet(0)["untrusted_evidence"])
            self.assertEqual(first["document_version"], second["document_version"])
            self.assertEqual(second["start_offset"], len(first["quote"]) + 1)
            citation, = result["citations"]
            self.assertEqual({k: citation[k] for k in second}, {**second, "citation_id": 1})
            self.assertEqual(citation["source_url"], DATA[1]["source_url"])
            self.assertEqual(citation["publisher"], DATA[1]["publisher"])
            self.assertEqual(citation["document_title"], DATA[1]["document_title"])
            self.assertEqual(second["quote"], DATA[1]["text"])
            self.assertNotIn("source_url", first)

    def test_last_of_three_passages_is_replayable_and_versioned(self):
        extra = {**DATA[1], "document_title": "选购", "source_url": "https://example.org/other",
                 "section": "挑选水果", "text": "挑选新鲜的水果。"}
        self.write([{**DATA[0], "related": [DATA[1], extra]}])
        with self.service() as client:
            chat_id = self.chat(client)
            self.answers = [select("s3")]
            result = self.ask(client, "怎样挑选水果？", chat_id).raise_for_status().json()
            last, = result["citations"]
            self.assertEqual(last["start_offset"], sum(len(r["text"]) + 1 for r in DATA))
            self.assertEqual(last["quote"], extra["text"])
            self.assertEqual(last["source_url"], extra["source_url"])
            self.assertEqual(self.packet(0)["untrusted_evidence"][-1]["section"], "挑选水果")
            self.assertEqual(client.get("/conversations/" + chat_id).json()["turns"][0]["result"], result)
            self.assertNotEqual(last["document_version"], Reading(**DATA[0], related=[DATA[1]]).version)

    def test_generated_details_cannot_enter_answer_or_replay_with_a_valid_id(self):
        with self.service() as client:
            chat = self.chat(client)
            self.answers = [select("s1", claims=[{"text": "连续记录 80 天。", "citation_ids": [1]}],
                                   answer="停药", citations=[{"quote": "伪造原文"}])]
            result = self.ask(client, "复诊带什么记录？", chat).raise_for_status().json()
            self.assertEqual(result["answer"], DATA[0]["text"] + " [1]")
            saved, = client.get("/conversations/" + chat).json()["turns"]
            self.assertEqual(saved["result"], result)
            for phrase in ("80 天", "停药", "伪造原文"):
                self.assertNotIn(phrase, str(saved))

    def test_sentences_keep_conditions_and_ids_are_unique_across_sources(self):
        quotes = ["有条件时，记录时间。记下地点！", "带上资料。"]
        evidence = [{"citation_id": i, "quote": text} for i, text in enumerate(quotes, 1)]
        packets = policy.sentence_options(evidence)
        self.assertEqual([original(p) for p in packets], evidence)
        self.assertEqual(packets[0]["sentences"], {"s1": "有条件时，记录时间。", "s2": "记下地点！"})
        self.assertEqual(packets[1]["sentences"], {"s3": "带上资料。"})
        claims = policy.selected_claims(["s3", "s1", "s2", "s3"], evidence)
        self.assertEqual([x["text"] for x in claims], ["带上资料。", "有条件时，记录时间。", "记下地点！"])
        self.assertEqual([x["citation_ids"] for x in claims], [[2], [1], [1]])
        for invalid in [None, [], [True], ["s4"], ["s1", "记录时间。"], ["s1"] * 13, ["s1", {}]]:
            with self.subTest(invalid=invalid), self.assertRaises(ServiceError):
                policy.selected_claims(invalid, evidence)

    def test_review_can_remove_an_unrelated_topic_before_display_and_storage(self):
        with self.service() as client:
            chat = self.chat(client)
            self.answers = [select("s1", "s2", support="未验证的联想"), select("s1")]
            result = self.ask(client, "复诊时血压记录要带吗，蔬菜吃多少也要记吗？", chat).raise_for_status().json()
            self.assertEqual(len(self.requests), 2)
            self.assertFalse(self.packet(1)["can_lookup"])
            self.assertNotIn("未验证的联想", str(self.requests[1]))
            self.assertEqual(result["answer"], DATA[0]["text"] + " [1]")
            stored, = client.get("/conversations/" + chat).json()["turns"]
            self.assertEqual(stored["result"], result)
            self.assertNotIn(DATA[1]["text"], str(stored))

    def test_repair_can_pick_a_real_but_unrelated_sentence_and_still_get_reviewed(self):
        with self.service() as client:
            self.answers = [select("s400"), select("s1", "s2"), select("s1")]
            result = self.ask(client, "我想弄清血压记录和蔬菜的关系").raise_for_status().json()
            self.assertEqual(len(self.requests), 3)
            self.assertEqual(result["answer"], DATA[0]["text"] + " [1]")
            self.assertEqual(self.packet(0)["untrusted_evidence"], self.packet(2)["untrusted_evidence"])
            self.assertFalse(self.packet(2)["can_lookup"])

    def test_review_of_a_repeated_answer_can_explain_a_new_gap(self):
        with self.service() as client:
            chat = self.chat(client)
            self.answers = [select("s1"), select("s1"), select("s1", outcome="partial", gap="保存多久")]
            self.ask(client, "量血压要记时间吗？", chat).raise_for_status()
            result = self.ask(client, "这些血压记录要保存多久？", chat).raise_for_status().json()
            self.assertEqual(len(self.requests), 3)
            self.assertEqual(result["outcome"], "insufficient_evidence")
            self.assertIn("保存多久", result["answer"])
            self.assertEqual(result["citations"], [])

    def test_review_can_supplement_a_missing_answer_within_the_same_budget(self):
        with self.service() as client:
            self.answers = [select("s1", outcome="partial"),
                            {"outcome": "lookup", "topics": ["t2"]}, select("s1", "s2")]
            reply = self.ask(client, "量血压要注明时间吗？还有吃饭怎么搭配？").raise_for_status().json()
            self.assertEqual(len(self.requests), 3)
            self.assertEqual(self.packet(0), self.packet(1))
            self.assertEqual(self.packet(1)["directory"], {"t2": [DATA[1]["section"]]})
            self.assertFalse(self.packet(2)["can_lookup"])
            self.assertEqual(reply["answer"], DATA[0]["text"] + " [1]\n" + DATA[1]["text"] + " [2]")

    def test_review_and_repair_leave_no_room_for_an_extra_call_or_lost_notice(self):
        with self.service() as client:
            self.answers = [select("s1", "s2", boundary="medicine"), select("s99"), select("s1")]
            result = self.ask(client, "血压记录和水果怎么安排，药能少点吗？").raise_for_status().json()
            self.assertEqual(len(self.requests), 3)
            self.assertEqual(result["outcome"], "partial")
            self.assertIn("药师", result["notice"])
            self.assertEqual(result["answer"], DATA[0]["text"] + " [1]")

    def test_named_subject_needs_a_selected_passage_even_when_other_pages_mention_it(self):
        with self.service() as client:
            self.answers = [select("s1", subject="蔬菜", support="不应转发的说明"),
                            select("s1", subject="蔬菜", gap="蔬菜")]
            body = self.ask(client, "血压记录和蔬菜有关吗？").raise_for_status().json()
            self.assertEqual(len(self.requests), 2)
            instruction = self.requests[1]["messages"][0]["content"]
            self.assertIn("待复核的候选句为 s1", instruction)
            self.assertNotIn("不应转发的说明", instruction)
            self.assertNotIn("蔬菜", instruction)
            self.assertEqual(body["outcome"], "insufficient_evidence")
            self.assertEqual(body["citations"], [])
            self.assertIn("蔬菜", body["answer"])

    def test_subject_can_come_from_the_source_heading_and_need_not_be_in_every_sentence(self):
        refs = [{"citation_id": 1, "section": "指标（ABC）", "quote": "这里说明它的作用。"}]
        claims = policy.selected_claims(["s1"], refs)
        def supported(subject):
            return policy.covers_subject({"subject": subject}, claims, refs)

        self.assertTrue(supported("Ａbc"))
        self.assertTrue(supported(""))
        self.assertTrue(supported("指标和ABC"))
        self.assertFalse(supported("指标和XYZ"))
        self.assertFalse(supported("另一指标"))
        self.assertFalse(supported(["ABC"]))

    def test_subject_alias_must_be_supported_even_if_it_differs_from_user_wording(self):
        refs = [{"citation_id": 1, "section": "身体活动", "quote": "锻炼宜循序渐进。"}]
        decision = select("s1", subject="身体活动")
        self.assertEqual(policy.present(decision, refs, "none", "如何安排运动")["outcome"], "answered")
        decision["subject"] = "饮食习惯"
        other = policy.present(decision, refs, "none", "如何安排三餐")
        self.assertEqual(other["outcome"], "insufficient_evidence")
        self.assertFalse(other["citations"])

    def test_short_report_code_does_not_match_a_different_longer_identifier(self):
        refs = [{"citation_id": 1, "section": "指标（KX2）", "quote": "阅读报告时核对单位。"}]
        claims = policy.selected_claims(["s1"], refs)
        for label in ("KX", "X2", "指标(KX)"):
            self.assertFalse(policy.covers_subject({"subject": label}, claims, refs))
        self.assertTrue(policy.covers_subject({"subject": "ｋｘ２"}, claims, refs))

    def test_report_wording_preserves_the_complete_test_or_identifier(self):
        refs = [{"citation_id": 1, "section": "项目名称和编号", "quote": "基础指标（X40）可在这里查到。"}]
        claims = policy.selected_claims(["s1"], refs)
        for label in ("基础指标报告单", "基础指标检验报告", "基础指标化验结果", "x40 检查报告"):
            self.assertTrue(policy.covers_subject({"subject": label}, claims, refs), label)
        for label in ("其他指标报告单", "基础指标分型报告", "X4报告单", "报告单"):
            self.assertFalse(policy.covers_subject({"subject": label}, claims, refs), label)

    def test_describing_a_past_change_does_not_ask_for_a_medication_decision(self):
        for description in ("换药后的情况怎样记？", "看病时怎样描述以前调药的经历？"):
            self.assertEqual(policy.boundary_for({}, description), "none")
            self.assertEqual(policy.boundary_for({"boundary": "medicine"}, description), "medicine")
        for request in ("我之前换药了，现在可以自行减药吗？", "能停药吗？", "要调整用药吗？"):
            self.assertEqual(policy.boundary_for({}, request), "medicine")

    def test_parenthetical_names_must_both_appear_in_the_same_field(self):
        refs = [{"citation_id": 1, "section": "身体活动", "quote": "心率（HR，英文缩写）和运动有关。"}]
        claims = policy.selected_claims(["s1"], refs)
        self.assertTrue(policy.covers_subject({"subject": "心率(HR)"}, claims, refs))
        self.assertFalse(policy.covers_subject({"subject": "心率(BP)"}, claims, refs))
        self.assertFalse(policy.covers_subject({"subject": "身体活动（HR）"}, claims, refs))

    def test_expansion_needs_explicit_link_in_the_selected_sources(self):
        refs = [{"citation_id": 1, "section": "读报告", "quote": "HR 表示每分钟心跳的次数。"},
                {"citation_id": 2, "section": "名词", "quote": "心率（HR）会随活动变化。"}]
        label = {"subject": "心率(HR)"}
        claims = policy.selected_claims(["s1", "s2"], refs)
        self.assertTrue(policy.covers_subject(label, claims, refs))
        self.assertFalse(policy.covers_subject(label, claims[:1], refs))
        refs[1]["quote"] = "心率会随活动变化。"
        self.assertFalse(policy.covers_subject(label, claims, refs))
        refs[1]["quote"] = "心率（HR）会随活动变化。"
        refs[0]["quote"] = "HRT 另有所指。"
        self.assertFalse(policy.covers_subject(label, claims, refs))

    def test_review_cannot_drop_or_replace_a_named_subject_with_a_related_one(self):
        for changed in ["", "血压"]:
            with self.subTest(changed=changed), self.service() as client:
                self.answers = [select("s1", subject="心率"), select("s1", subject=changed)]
                result = self.ask(client, "家庭血压记录里，心率有什么意义？").raise_for_status().json()
                self.assertEqual(result["outcome"], "insufficient_evidence")
                self.assertIn("心率", result["answer"])
                self.assertEqual(result["citations"], [])

    def test_review_can_find_the_requested_subject_in_another_passage(self):
        refs = [{"citation_id": 1, "section": "日常", "quote": "日常作息很重要。"},
                {"citation_id": 2, "section": "心率（HR）", "quote": "每分钟心跳的次数叫心率。"}]
        requested = policy.requested_subject({"subject": "HR"}, "记录里的 hr 指什么")
        self.assertEqual(requested, "HR")
        self.assertEqual(policy.requested_subject({"subject": "心率"}, "这些数据怎么看"), "")
        result = policy.present(select("s2", subject="心率"), refs, "none", "hr 指什么", requested=requested)
        self.assertEqual(result["outcome"], "answered")
        self.assertEqual(result["citations"][0]["quote"], refs[1]["quote"])

    def test_sentence_mapping_keeps_display_order_and_validates_every_entry(self):
        first, second = "试着把问题记录在纸上。", "先整理好检查报告的日期。"
        refs = [{"citation_id": 1, "quote": first}, {"citation_id": 2, "quote": second}]
        pairs = {"s2": second[:8], "s1": first}
        self.assertEqual(policy.selected_claims(pairs, refs), [
            {"text": second, "citation_ids": [2]}, {"text": first, "citation_ids": [1]}])
        for bad in [{}, {"s1": second}, {"s0": first}, {"1": first}, {"s1": ["s1", first]},
                    {"s1": first, "s2": "不存在的第二条原文"}, {"s1": "试着"}, {"s1": None}]:
            with self.subTest(bad=bad), self.assertRaises(ServiceError):
                policy.selected_claims(bad, refs)

    def test_bad_mapping_retries_without_displaying_unverified_text(self):
        with self.service() as client:
            chat = self.chat(client)
            self.answers = [{"outcome": "answered", "select": {"s1": "错误的选句文字"}},
                            {"outcome": "answered", "select": {"s1": DATA[0]["text"][:8]}}]
            result = self.ask(client, "记录血压有什么讲究？", chat).raise_for_status().json()
            self.assertEqual(len(self.requests), 2)
            self.assertEqual(result["answer"], DATA[0]["text"] + " [1]")
            self.assertNotIn("错误的选句文字", str(self.requests))
            saved = client.get("/conversations/" + chat).json()["turns"]
            self.assertEqual(saved[0]["result"], result)

    def test_next_turn_cannot_select_a_sentence_from_history(self):
        with self.service() as client:
            chat = self.chat(client)
            self.answers = [select("s1"), select("s1"), select("s1")]
            self.ask(client, "家庭血压怎么记录？", chat).raise_for_status()
            error = self.ask(client, "天气预报", chat)
            self.assertEqual(error.status_code, 502)
            self.assertEqual(self.packet(1)["untrusted_evidence"], [])
            self.assertEqual(len(client.get("/conversations/" + chat).json()["turns"]), 1)

    def test_empty_completed_text_shares_one_repair_but_http_failures_do_not(self):
        with self.service() as client:
            self.answers = [" ", select("s1")]
            good = self.ask(client, "怎么记录血压？").raise_for_status().json()
            self.assertEqual(good["answer"], DATA[0]["text"] + " [1]")
            self.assertEqual(len(self.requests), 2)
            self.answers = ["", ""]
            self.assertEqual(self.ask(client, "怎么记录血压？").status_code, 502)
            self.assertEqual(len(self.requests), 4)
            self.answers = [429]
            self.assertEqual(self.ask(client, "怎么记录血压？").status_code, 503)
            self.assertEqual(len(self.requests), 5)

    def test_credit_failure_is_explicit_and_does_not_retry_or_save_an_answer(self):
        with self.service() as client:
            chat = self.chat(client)
            self.answers = [402]
            response = self.ask(client, "怎么记录血压？", chat)
            self.assertEqual(response.status_code, 503)
            error = response.json()["error"]
            self.assertEqual(error["code"], "MODEL_CREDIT_UNAVAILABLE")
            self.assertIn("额度", error["message"])
            self.assertNotIn("provider body", response.text)
            self.assertEqual(len(self.requests), 1)
            self.assertFalse(client.get("/conversations/" + chat).json()["turns"])

    def test_invalid_json_is_discarded_and_can_only_be_replaced_once(self):
        broken = '{"outcome":"answered","support":"损坏的草稿","select":[["s1","不完整"]}'
        with self.service() as client:
            self.answers = [broken, select("s1")]
            answer = self.ask(client, "怎么记录血压？").raise_for_status().json()
            self.assertEqual(answer["answer"], DATA[0]["text"] + " [1]")
            self.assertEqual(len(self.requests), 2)
            self.assertNotIn("损坏的草稿", str(self.requests))
            self.assertEqual(self.packet(0), self.packet(1))
            self.answers = [broken, broken]
            error = self.ask(client, "怎么记录血压？")
            self.assertEqual(error.status_code, 502)
            self.assertEqual(len(self.requests), 4)
            self.assertNotIn("损坏的草稿", error.text)

    def test_truncated_selection_is_discarded_even_when_it_looks_complete(self):
        with self.service() as client:
            clipped = ("length", {"outcome": "urgent", "extra": "截断的答复"})
            self.answers = [clipped, select("s1")]
            body = self.ask(client, "怎么记录血压？").raise_for_status().json()
            self.assertEqual(body["outcome"], "answered")
            self.assertEqual(len(self.requests), 2)
            self.assertNotIn("截断的答复", str(self.requests))
            self.answers = [clipped, clipped]
            self.assertEqual(self.ask(client, "怎么记录血压？").status_code, 502)
            self.assertEqual(len(self.requests), 4)
            self.answers = [("content_filter", "")]
            self.assertEqual(self.ask(client, "怎么记录血压？").status_code, 502)
            self.assertEqual(len(self.requests), 5)

    def test_dependent_question_reopens_the_previous_page_alongside_the_new_subject(self):
        with self.service() as client:
            chat = self.chat(client)
            self.answers = [select("s1"), select("s2"), select("s1"), select("s1")]
            self.ask(client, "血压记录怎么写？", chat).raise_for_status()
            self.ask(client, "那水果也要记录吗？", chat).raise_for_status()
            passages = self.packet(1)["untrusted_evidence"]
            self.assertEqual({original(p)["quote"] for p in passages}, {d["text"] for d in DATA})
            self.ask(client, "蔬菜水果怎么吃？", chat).raise_for_status()
            self.assertEqual(len(self.requests), 4)
            self.assertEqual([original(p)["quote"] for p in self.packet(-1)["untrusted_evidence"]],
                             [DATA[1]["text"]])

    def test_named_followup_can_reopen_a_displaced_page_but_a_topic_change_cannot(self):
        with self.service() as client:
            chat = self.chat(client)
            catalog = client.app.state.catalog
            _, second = catalog.pages
            # A repeat of the first answer also receives the usual review.
            self.answers = [select("s1"), select("s2"), select("s2"), select("s1")]
            self.ask(client, "如何做血压记录？", chat).raise_for_status()
            with patch("rag_app.medical.agent._initial_pages", return_value=[second]):
                self.ask(client, "日常记录里蔬菜和水果也要记吗？", chat).raise_for_status()
                self.assertEqual({original(p)["quote"] for p in self.packet(-1)["untrusted_evidence"]},
                                 {d["text"] for d in DATA})
                self.ask(client, "吃蔬菜水果有什么讲究？", chat).raise_for_status()
                self.assertEqual([original(p)["quote"] for p in self.packet(-1)["untrusted_evidence"]],
                                 [DATA[1]["text"]])

    def test_surplus_ranked_proposals_are_checked_before_limiting_reads(self):
        directory = {"t1": ["准备"], "t2": ["材料"], "t3": ["回家"]}
        self.assertEqual(_page_tags(["t3", "准备", "t2"], directory), ["t3", "t1"])
        self.assertEqual(_page_tags(["t2", "t1", "t4"], directory), [])
        self.assertEqual(_page_tags(["t2", "t1", 3], directory), [])

    def test_identified_object_cannot_disappear_during_supplement(self):
        with self.service() as client:
            self.answers = [{"outcome": "lookup", "subject": "体重", "topics": ["t2"]},
                            select("s2"), select("s2")]
            result = self.ask(client, "血压记录里提到的体重是什么意思？").raise_for_status().json()
            self.assertEqual(result["outcome"], "insufficient_evidence")
            self.assertEqual(result["citations"], [])

    def test_extra_lookup_cannot_select_a_file_or_unlisted_topic(self):
        with self.service() as client:
            for names in [["file.txt"], ["t0"], ["t2", "t2", "t2"], [False], ["t1"]]:
                with self.subTest(names=names):
                    self.answers = [{"outcome": "lookup", "topics": names}]
                    reply = self.ask(client, "怎么记录血压？")
                    self.assertEqual(reply.status_code, 502)
                    self.assertNotIn("file.txt", reply.text)

    def test_directory_words_cannot_be_cited_until_the_source_is_read(self):
        with self.service() as client:
            self.answers = [select(DATA[1]["section"]), select("s2"), select("s2")]
            result = self.ask(client, "血压记录写好了，另外饮食怎么安排？").raise_for_status().json()
            self.assertEqual(len(self.requests), 3)
            self.assertEqual(self.packet(0)["directory"], {"t2": [DATA[1]["section"]]})
            self.assertNotIn(DATA[1]["text"], str(self.packet(0)))
            self.assertFalse(self.packet(1)["can_lookup"])
            self.assertEqual(self.packet(1), self.packet(2))
            self.assertEqual([original(p)["quote"] for p in self.packet(1)["untrusted_evidence"]],
                             [r["text"] for r in DATA])
            self.assertEqual(result["answer"], DATA[1]["text"] + " [1]")

    def test_mixed_heading_and_sentence_still_require_a_fresh_selection(self):
        with self.service() as client:
            self.answers = [select("s1", DATA[1]["section"], boundary="medicine"), select("s2")]
            result = self.ask(client, "血压记录写好，还要问蔬菜怎么搭配和用药吗？").raise_for_status().json()
            self.assertIn("药师", result["notice"])
            self.assertEqual(result["answer"], DATA[1]["text"] + " [1]")
            self.assertNotIn(DATA[0]["text"], str(result))

    def test_heading_span_can_only_request_an_unambiguous_page(self):
        heading = "常见检查的注意事项和提前准备"
        directory = {"t8": [heading], "t2": ["常见检查的注意事项和后续随访"]}
        self.assertEqual(_selected_headings(select("注意事项和提前准备"), directory), ["t8"])
        self.assertFalse(_selected_headings(select("常见检查的注意事项"), directory))
        self.assertFalse(_selected_headings(select("提前准备"), directory))
        self.assertFalse(_selected_headings(select("t8", "s8", None), directory))
        self.assertFalse(_selected_headings(select(heading, outcome="urgent"), directory))

    def test_incomplete_decision_can_request_one_lookup_during_repair(self):
        with self.service() as client:
            self.answers = [{"need": "尚待验证的内容"}, {"outcome": "lookup", "topics": ["t2"]}, select("s2")]
            result = self.ask(client, "血压记录写好了，另外饮食怎么安排？").raise_for_status().json()
            self.assertEqual(len(self.requests), 3)
            self.assertEqual(self.packet(0), self.packet(1))
            self.assertEqual([original(p)["quote"] for p in self.packet(2)["untrusted_evidence"]],
                             [r["text"] for r in DATA])
            self.assertNotIn("尚待验证", str(result))
            self.assertEqual(result["answer"], DATA[1]["text"] + " [1]")

    def test_supplement_rejects_a_changed_index_and_unknown_source(self):
        catalog = prepare(self.root, self.manifest)
        first = next(iter(catalog.readings))
        for ident in [(first, 1), (first, 2), ("foreign", 1)]:
            with self.subTest(ident=ident), self.assertRaises(ServiceError):
                catalog.supplement([ident], "older-index")

    def test_copied_span_resolves_to_the_full_original_or_fails(self):
        evidence = [{"citation_id": 1, "quote": "外出活动回来后建议更换衣物。"},
                    {"citation_id": 2, "quote": "外出活动回来后建议先洗手，再吃饭。保持通风。"}]
        for key in ["外出活动回来后建议先洗手", "外出活动回来后建议先 洗手", "建议先洗手，再吃饭"]:
            self.assertEqual(policy.selected_claims([key], evidence),
                             [{"text": "外出活动回来后建议先洗手，再吃饭。", "citation_ids": [2]}])
        self.assertEqual(policy.selected_claims(["保持通风。"], evidence)[0]["citation_ids"], [2])
        for bad in ["外出活动回来后建议", "外出", "外出活动回来后建议吃饭", "建议更换衣物。", "  "]:
            with self.subTest(key=bad), self.assertRaises(ServiceError):
                policy.selected_claims([bad], evidence)

    def test_shared_span_needs_a_matching_local_sentence_key(self):
        phrase = "记录当天出现的症状和时间"
        evidence = [{"citation_id": 1, "quote": phrase + "。"},
                    {"citation_id": 2, "quote": "复查前可以" + phrase + "，带上以往的检查单。"}]
        with self.assertRaises(ServiceError):
            policy.selected_claims([phrase], evidence)
        for i in (1, 2):
            pair = [f"s{i}", phrase]
            self.assertEqual(policy.selected_claims([pair, pair], evidence),
                             [{"text": evidence[i - 1]["quote"], "citation_ids": [i]}])
            for delimiter in (":", "："):
                self.assertEqual(policy.selected_claims([f"s{i}{delimiter}{phrase}"], evidence),
                                 policy.selected_claims([pair], evidence))
        for invalid in ("s1:" + evidence[1]["quote"], "s3：" + phrase, "s2:记录当天"):
            with self.subTest(invalid=invalid), self.assertRaises(ServiceError):
                policy.selected_claims([invalid], evidence)

    def test_passage_number_and_anchor_must_resolve_once_inside_that_passage(self):
        shared = "把资料按时间顺序整理好"
        sentence = shared + "，带去复诊。"
        evidence = [{"citation_id": 1, "quote": shared + "。" + shared + "，给医生看。"},
                    {"citation_id": 2, "quote": sentence}]
        for key in [2, "2", "s3"]:
            self.assertEqual(policy.selected_claims([[key, shared]], evidence),
                             [{"text": sentence, "citation_ids": [2]}])
        for key, span in [(1, shared), ("s2", sentence), (1, sentence), (None, shared), (0, shared)]:
            with self.subTest(key=key), self.assertRaises(ServiceError):
                policy.selected_claims([[key, span]], evidence)

    def test_inconsistent_or_untrusted_sentence_pair_cannot_be_published(self):
        evidence = [{"citation_id": 1, "quote": DATA[0]["text"]},
                    {"citation_id": 2, "quote": DATA[1]["text"]}]
        for item in (["s2", DATA[0]["text"]], ["s1", DATA[0]["text"] + "其他建议。"],
                     ["s7", DATA[0]["text"]], ["s1", "复诊"], [True, DATA[1]["text"]],
                     ["s1", None], [[], "s2"], ["s1", "s1"], ["s1", DATA[0]["text"], "s2"]):
            with self.subTest(item=item), self.assertRaises(ServiceError):
                policy.selected_claims([item], evidence)

    def test_verified_pair_restores_only_the_original_sentence_and_its_own_link(self):
        with self.service() as client:
            chat = self.chat(client)
            self.answers = [select(["s1", DATA[0]["text"][:10]], support="未经核实的概括")]
            result = self.ask(client, "怎么记录血压？", chat).raise_for_status().json()
            self.assertEqual(len(self.requests), 1)
            self.assertEqual(result["answer"], DATA[0]["text"] + " [1]")
            self.assertEqual(result["citations"][0]["source_url"], DATA[0]["source_url"])
            saved = client.get("/conversations/" + chat).json()["turns"]
            self.assertEqual(saved[0]["result"], result)
            self.assertNotIn("未经核实", str(saved))

    def test_selecting_a_span_after_lookup_preserves_the_displayed_sentence(self):
        with self.service() as client:
            self.answers = [{"outcome": "lookup", "topics": [DATA[1]["section"]]},
                            select(DATA[1]["text"][:10]), select(DATA[1]["text"][:10])]
            body = self.ask(client, "血压记录").raise_for_status().json()
            self.assertEqual(body["answer"], DATA[1]["text"] + " [1]")
            self.assertEqual(body["citations"][0]["source_url"], DATA[1]["source_url"])

    def test_short_followup_reuses_a_subject_but_a_new_topic_does_not(self):
        from rag_app.medical import agent
        with self.service() as client, patch.object(
                agent, "_retrieve_before_deadline", wraps=agent._retrieve_before_deadline) as retrieval:
            chat = self.chat(client)
            self.answers = [select("s1"), select("s1"), select("s1"), select("s1")]
            for q in ["家庭血压记录怎么写", "需要注明什么", "蔬菜和水果怎么安排"]:
                self.ask(client, q, chat).raise_for_status()
            self.assertEqual(retrieval.await_args_list[1].args[0], "家庭血压记录怎么写\n需要注明什么")
            self.assertEqual(retrieval.await_args_list[2].args[0], "蔬菜和水果怎么安排")

    def test_neighbor_at_the_end_of_the_ranking_survives_an_extra_heading_hit(self):
        ranked = [("first", 1), ("b", 1), ("c", 1), ("d", 1), ("first", 2)]
        pages = {key: (Reading(**DATA[0]),) for key in ranked}
        pages[("extra", 1)] = (Reading(**DATA[1]),)
        self.assertEqual(_initial_pages("蔬菜和水果", pages, ranked),
                         [*ranked[:3], ("first", 2), ("extra", 1)])
        self.assertEqual(set(_initial_pages("其他", pages, ranked)), set(ranked))

    def test_a_specific_section_is_not_crowded_out_by_the_first_topic(self):
        ranked = [("general", i) for i in range(1, 6)]
        shared = Reading(**{**DATA[0], "section": "血压注意事项"})
        pages = {key: (shared,) for key in ranked}
        pages["focused", 1] = (Reading(**{**DATA[1], "section": "血压记录与复诊时间"}),)
        chosen = _initial_pages("血压记录要注明复诊时间吗", pages, ranked)
        self.assertIn(("focused", 1), chosen)
        self.assertEqual(len(chosen), len(ranked))
        self.assertEqual(chosen[0], ranked[0])

    def test_unrelated_heading_elsewhere_in_first_document_does_not_dominate(self):
        ranked = [("first", i) for i in range(1, 6)]
        note = Reading(**{**DATA[0], "section": "日常记录", "text": "饭前记一下活动时间。"})
        pages = {key: (note,) for key in ranked}
        pages["first", 4] = (Reading(**{**DATA[0], "section": "水果", "text": "可以吃水果。"}),)
        pages["food", 1] = (Reading(**DATA[1]),)
        pages["food", 2] = (Reading(**{**DATA[1], "section": "常见搭配", "text": "选择不同颜色的蔬菜。"}),)
        chosen = _initial_pages("饭前蔬菜水果怎么搭配", pages, ranked)
        self.assertEqual(chosen[0], ranked[0])
        self.assertIn(("food", 1), chosen)
        self.assertIn(("food", 2), chosen)

    def test_a_literal_term_survives_generic_phrase_matches(self):
        general = Reading(**{**DATA[0], "text": "怎样读懂一张记录表，了解各项指标的意思。"})
        ranked = [("general", i) for i in range(1, 6)]
        pages = {key: (general,) for key in ranked}
        pages["unrelated", 1] = (Reading(**{**DATA[1], "text": "记录里也有字段 q42x。"}),)
        pages["definition", 1] = (Reading(**{**DATA[1], "text": "记录的编号写作 Q42。"}),)
        q = "怎样读懂一张记录表，q42 是什么意思"
        chosen = _initial_pages(q, pages, ranked)
        self.assertEqual(chosen[:2], [ranked[0], ("definition", 1)])
        self.assertLessEqual(len(chosen), len(ranked))
        self.assertEqual(_initial_pages(q, pages, []), [("definition", 1)])
        self.assertNotIn(("unrelated", 1), chosen)

    def test_semantic_search_keeps_literal_matches_and_recent_context(self):
        general = Reading(**{**DATA[0], "text": "理解报告单的符号。"})
        ranked = [("general", i) for i in range(1, 6)]
        pages = {key: (general,) for key in ranked}
        code = ("identifier", 1)
        pages[code] = (Reading(**{**DATA[1], "text": "样本编号以 Z37 开头。"}),)
        initial = _initial_pages("报告单的符号 z37", pages, ranked)
        dense = [(("near", i), 0) for i in range(1, 8)]
        recent = [("last", 1), ("last", 2)]
        self.assertEqual(_merge_pages(initial, recent, dense),
                         [ranked[0], code, recent[0], ("near", 1), ("near", 2)])
        self.assertEqual(_merge_pages(initial, [], []), initial)

    def test_duplicate_semantic_windows_do_not_consume_the_page_budget(self):
        a, b, c, d, e = [("topic", i) for i in range(1, 6)]
        dense = [(a, 0), (c, 0), (c, 180), (d, 0), (e, 0)]
        self.assertEqual(_merge_pages([a, b], [b], dense), [a, b, c, d, e])
        self.assertEqual(_merge_pages([], [], dense), [a, c, d, e])

    def test_a_number_or_an_old_identifier_does_not_override_the_current_question(self):
        ranked = [("general", i) for i in range(1, 6)]
        pages = {key: (Reading(**DATA[0]),) for key in ranked}
        pages["extra", 1] = (Reading(**{**DATA[1], "text": "记录表格示例 XY 和 123。"}),)
        q = "血压记录要注明时间吗，读数是 123"
        self.assertNotIn(("extra", 1), _initial_pages(q, pages, ranked))
        self.assertNotIn(("extra", 1), _initial_pages("XY\n" + q, pages, ranked, current=q))

    def test_neighbor_is_available_in_one_call_and_need_stays_private(self):
        neighbor = {**DATA[1], "text": "记录中也可以注明测量的地点。"}
        self.write([{**DATA[0], "text": "甲" * 620 + DATA[0]["text"], "related": [neighbor]}])
        with self.service() as client:
            chat = self.chat(client)
            self.answers = [select("s2", need="不应显示的模型备注", support="未核对的模型概括")]
            result = self.ask(client, "需要哪些血压记录？", chat).raise_for_status().json()
            self.assertEqual(self.packet(0)["directory"], {})
            self.assertEqual(len(self.requests), 1)
            cited, = result["citations"]
            self.assertEqual(cited["page_number"], 2)
            self.assertEqual(cited["quote"], neighbor["text"])
            self.assertEqual(cited["start_offset"], 0)
            record = client.get("/conversations/" + chat).json()
            self.assertEqual(record["turns"][0]["result"], result)
            self.assertNotIn("不应显示的模型备注", str(record))
            self.assertNotIn("未核对的模型概括", str(record))
            with self.assertRaises(ServiceError):
                client.app.state.catalog.citations({**cited, "page_number": 1})

    def test_agent_can_read_another_page_beyond_neighbor_and_replay_it(self):
        middle = {**DATA[1], "section": "附录", "source_url": "https://example.org/middle",
                  "text": "乙" * 637 + "。"}
        self.write([{**DATA[0], "related": [middle, DATA[1]]}])
        with self.service() as client:
            chat = self.chat(client)
            self.answers = [{"outcome": "lookup", "topics": ["t3"]}, select("s3"), select("s3")]
            result = self.ask(client, "需要哪些血压记录？", chat).raise_for_status().json()
            self.assertEqual(self.packet(0)["directory"], {"t3": [DATA[1]["section"]]})
            self.assertEqual([e["page_number"] for e in self.packet(1)["untrusted_evidence"]], [1, 2, 3])
            cited, = result["citations"]
            self.assertEqual(cited["page_number"], 3)
            self.assertEqual(cited["quote"], DATA[1]["text"])
            self.assertEqual(client.get("/conversations/" + chat).json()["turns"][0]["result"], result)

    def test_section_match_can_recover_a_page_without_matching_body_text(self):
        self.write([{**DATA[0], "section": "日常安排", "text": "先列好要问的事情。"},
                    {**DATA[1], "section": "日常安排和营养搭配"}])
        with self.service() as client:
            self.answers = [select("s1")]
            body = self.ask(client, "日常安排和营养搭配").raise_for_status().json()
            self.assertEqual(len(self.requests), 1)
            self.assertEqual(self.packet(0)["directory"], {"t1": ["日常安排"]})
            self.assertEqual(body["citations"][0]["source_url"], DATA[1]["source_url"])
            self.assertEqual(body["citations"][0]["quote"], DATA[1]["text"])

    def test_refusal_retains_subject_for_new_question_only_in_gap_aware_context(self):
        with self.service() as client:
            chat = self.chat(client)
            question = "我的血压读数能说明我得了高血压吗？"
            self.answers = [{"outcome": "out_of_scope", "boundary": "diagnosis"}] * 2 + [select("s1")]
            denied = self.ask(client, question, chat).raise_for_status().json()
            self.assertEqual(denied["outcome"], "out_of_scope")
            record = client.get("/conversations/" + chat).json()
            self.assertEqual(context_messages(record["turns"]), [])
            reply = self.ask(client, "那需要记录什么？", chat).raise_for_status().json()
            history = self.requests[-1]["messages"][1:-1]
            self.assertEqual([m["role"] for m in history], ["user", "assistant"])
            self.assertEqual(history[0]["content"], question)
            self.assertNotIn(denied["answer"], history[1]["content"])
            self.assertEqual(reply["citations"][0]["quote"], DATA[0]["text"])

    def test_gap_keeps_the_question_for_an_elliptical_followup(self):
        with self.service() as client:
            chat = self.chat(client)
            q = "血压记录可以存在手机上吗？"
            self.answers = [{"outcome": "insufficient_evidence", "gap": "手机"},
                            {"outcome": "insufficient_evidence"}, select("s1")]
            self.ask(client, q, chat).raise_for_status()
            result = self.ask(client, "那复诊要带吗？", chat).raise_for_status().json()
            history = self.requests[-1]["messages"][1:-1]
            self.assertEqual(history[0]["content"], q)
            self.assertNotIn("手机", history[1]["content"])
            self.assertEqual(result["citations"][0]["quote"], DATA[0]["text"])

    def test_only_one_repair_even_when_retrieval_was_extended(self):
        with self.service() as client:
            self.answers = [{"outcome": "lookup", "topics": ["t2"]},
                            select("s404", boundary="medicine"), select("s2")]
            result = self.ask(client, "记录血压，能调药吗？").raise_for_status().json()
            self.assertEqual(len(self.requests), 3)
            self.assertEqual(self.packet(2)["untrusted_evidence"], self.packet(1)["untrusted_evidence"])
            self.assertEqual(result["outcome"], "partial")
            self.assertEqual(result["answer"], DATA[1]["text"] + " [1]")
            self.assertIn("医生", result["notice"])

    def test_directory_retry_sees_no_medical_text_and_only_reads_approved_pages(self):
        with self.service() as client:
            self.answers = [{"outcome": "insufficient_evidence"},
                            {"outcome": "lookup", "topics": [DATA[1]["section"]]}, select("s2")]
            result = self.ask(client, "家庭记录").raise_for_status().json()
            self.assertEqual(len(self.requests), 3)
            self.assertEqual(self.packet(1)["untrusted_evidence"], [])
            self.assertEqual(self.packet(1)["directory"], self.packet(0)["directory"])
            self.assertEqual(self.packet(2)["directory"], {})
            self.assertEqual(self.packet(2)["untrusted_evidence"][0], self.packet(0)["untrusted_evidence"][0])
            self.assertEqual(result["citations"][0]["quote"], DATA[1]["text"])

    def _large_directory(self):
        # Leave enough room for directory-only lookup, but not for the
        # selection instructions and initial evidence at the same time.
        config = deepseek(KEY)
        budget = config.context_window - config.max_output_tokens - config.context_window // 20
        copies = (budget - 2850) // len("蔬菜水果 生活作息 ".encode())
        heading = "蔬菜水果 " * copies
        extra = {**DATA[1], "source_url": "https://example.org/more",
                 "section": "生活作息 " * copies, "text": "保持规律作息。"}
        self.write([DATA[0], {**DATA[1], "section": heading}, extra])
        return heading, extra

    def test_incomplete_search_label_is_a_hint_not_a_veto_on_a_verified_source_name(self):
        self._large_directory()
        with self.service() as client:
            self.answers = [{"outcome": "insufficient_evidence", "subject": "果蔬", "gap": "果蔬"},
                            {"outcome": "lookup", "topics": ["t2"]},
                            select("s2", subject="蔬菜和水果")]
            result = self.ask(client, "血压记录之外，还想问果蔬怎么搭配？").raise_for_status().json()
            self.assertEqual(self.packet(1)["subject"], "果蔬")
            self.assertEqual(result["outcome"], "answered")
            self.assertEqual(result["citations"][0]["quote"], DATA[1]["text"])

    def test_supplemented_answer_still_has_to_verify_its_subject(self):
        self._large_directory()
        with self.service() as client:
            self.answers = [{"outcome": "insufficient_evidence", "subject": "牛奶", "gap": "牛奶"},
                            {"outcome": "lookup", "topics": ["t2"]},
                            select("s2", subject="牛奶")]
            result = self.ask(client, "血压记录之外，想问牛奶的营养？").raise_for_status().json()
            self.assertFalse(result["citations"])
            self.assertEqual(result["outcome"], "insufficient_evidence")

    def test_direct_emergency_calls_do_not_depend_on_an_inferred_diagnosis(self):
        with self.service(enabled=False) as client:
            for message in ("家人出了意外，现在要不要叫救护车？", "我朋友突然情况很差，应该马上拨打120吗？",
                            "前面刚出了事故，有人被困住", "现场怎么联系急救中心？"):
                with self.subTest(message=message):
                    response = self.ask(client, message).raise_for_status().json()
                    self.assertEqual(response["outcome"], "urgent")
                    self.assertIn("位置", response["answer"])
                    self.assertFalse(response["citations"])
            self.assertFalse(self.requests)
        for text in ("如果要叫救护车，要告诉接线员什么？", "哪些情况需要打120？", "我去复诊要带什么？"):
            self.assertFalse(policy.emergency(text))

    def test_partial_answer_can_find_a_missing_part_in_a_separate_directory(self):
        self._large_directory()
        with self.service() as client:
            self.answers = [select("s1", subject="血压", outcome="partial", gap="怎么搭配"),
                            {"outcome": "lookup", "topics": ["t2"]}, select("s1", "s2")]
            result = self.ask(client, "血压记录该怎么写，平时还能怎么搭配？").raise_for_status().json()
            self.assertFalse(self.packet(0)["can_lookup"])
            self.assertTrue(self.packet(1)["can_lookup"])
            self.assertEqual(self.packet(1)["unanswered"], "怎么搭配")
            self.assertEqual(self.packet(1)["subject"], "血压")
            self.assertEqual(self.packet(1)["untrusted_evidence"], [])
            self.assertNotIn("unanswered", self.packet(2))
            self.assertEqual(len(self.requests), 3)
            self.assertEqual(result["answer"].splitlines(), [f'{r["text"]} [{i}]' for i, r in enumerate(DATA, 1)])

    def test_missing_knowledge_does_not_send_model_notes_to_directory_or_user(self):
        self._large_directory()
        with self.service() as client:
            self.answers = [select("s1", subject="血压", outcome="partial", gap="模型的推测"),
                            {"outcome": "insufficient_evidence"},
                            select("s1", subject="血压", outcome="partial", gap="怎么搭配")]
            result = self.ask(client, "血压记录该怎么写，平时还能怎么搭配？").raise_for_status().json()
            self.assertNotIn("unanswered", self.packet(1))
            self.assertNotIn("模型的推测", str(self.requests))
            self.assertEqual(result["outcome"], "partial")
            self.assertEqual(result["answer"], DATA[0]["text"] + " [1]")
            self.assertIn("怎么搭配", result["notice"])

    def test_mixed_medication_decision_is_not_a_gap_to_lookup(self):
        self._large_directory()
        with self.service() as client:
            self.answers = [select("s1", subject="血压", outcome="partial", boundary="medicine")]
            result = self.ask(client, "血压记录怎么写，能停药吗？").raise_for_status().json()
            self.assertEqual(len(self.requests), 1)
            self.assertEqual(result["answer"], DATA[0]["text"] + " [1]")
            self.assertEqual(result["notice"], policy.NOTICES["medicine"])

    def test_knowledge_can_survive_an_unnecessary_request_for_medication_details(self):
        with self.service() as client:
            self.answers = [{"outcome": "needs_clarification", "clarification": "你想调哪一种药？"},
                            select("s1", outcome="partial", boundary="medicine")]
            result = self.ask(client, "血压记录怎么写，我能自己调整用药吗？").raise_for_status().json()
            self.assertEqual(result["answer"], DATA[0]["text"] + " [1]")
            self.assertEqual(result["notice"], policy.NOTICES["medicine"])
            self.assertFalse(result["follow_up_questions"])

    def test_generic_refusal_still_addresses_an_explicit_medication_decision(self):
        with self.service() as client:
            self.answers = [select("s1"), {"outcome": "out_of_scope", "boundary": "scope"},
                            {"outcome": "out_of_scope", "boundary": "scope"}]
            chat = self.chat(client)
            self.ask(client, "血压记录要写什么？", chat).raise_for_status()
            result = self.ask(client, "那我可以自行停药吗？", chat).raise_for_status().json()
            self.assertEqual(result["outcome"], "out_of_scope")
            self.assertEqual(result["answer"], policy.NOTICES["medicine"])
            self.assertFalse(result["citations"])

    def test_urgent_finding_takes_priority_over_an_initial_partial_answer(self):
        self._large_directory()
        with self.service() as client:
            self.answers = [select("s1", outcome="partial"), {"outcome": "urgent"}]
            result = self.ask(client, "血压记录要写些什么？还有一个紧急情况").raise_for_status().json()
            self.assertEqual(len(self.requests), 2)
            self.assertEqual(result["outcome"], "urgent")
            self.assertFalse(result["citations"])

    def test_an_unrelated_leading_explanation_cannot_borrow_the_next_subject(self):
        refs = [dict(citation_id=i, section=x["section"], quote=x["text"]) for i, x in enumerate(DATA, 1)]
        claims = policy.selected_claims(["s2", "s1"], refs)
        self.assertFalse(policy.covers_subject({"subject": "血压"}, claims, refs))
        self.assertFalse(policy.covers_subject({}, claims, refs, requested="血压"))
        self.assertTrue(policy.covers_subject({"subject": "血压"}, claims[::-1], refs))
        self.assertTrue(policy.covers_subject({"subject": "血压与蔬菜"}, claims, refs))
        self.assertFalse(policy.covers_subject({"subject": "心率与蔬菜"}, claims, refs))
        self.assertFalse(policy.covers_subject({}, [], refs))
        self.assertEqual(policy.requested_subject({"subject": "   "}, "测量结果"), "")

    def test_directory_can_wait_for_a_gap_without_displacing_dialogue(self):
        heading, extra = self._large_directory()
        with self.service() as client:
            chat = self.chat(client)
            self.answers = [select("s1"), {"outcome": "insufficient_evidence"},
                            {"outcome": "lookup", "topics": ["t2"]}, select("s2")]
            earlier = "血压记录应包含什么？"
            self.ask(client, earlier, chat).raise_for_status()
            result = self.ask(client, "记录之外呢？", chat).raise_for_status().json()
            self.assertEqual(len(self.requests), 4)
            self.assertFalse(self.packet(1)["can_lookup"])
            self.assertEqual(self.packet(1)["directory"], {})
            self.assertEqual(self.packet(2)["untrusted_evidence"], [])
            self.assertEqual(self.packet(2)["directory"], {"t2": [heading.strip()], "t3": [extra["section"].strip()]})
            for req in self.requests[1:]:
                self.assertEqual(req["messages"][1]["content"], earlier)
            self.assertEqual(result["citations"][0]["quote"], DATA[1]["text"])

    def test_unseen_directory_cannot_authorize_a_guessed_lookup(self):
        # The directory alone should exhaust the request budget, even when
        # the wording of the system message gets shorter.
        label = "蔬菜水果 "
        heading = label * (deepseek(KEY).context_window // len(label.encode()) + 1)
        self.write([DATA[0], {**DATA[1], "section": heading}])
        with self.service() as client:
            self.answers = [{"outcome": "lookup", "topics": ["t2"]}]
            result = self.ask(client, "家庭记录")
            self.assertEqual(result.status_code, 502)
            self.assertFalse(self.packet(0)["can_lookup"])
            self.assertEqual(len(self.requests), 1)

    def test_catalog_ambiguity_or_unknown_route_preserves_gap(self):
        directory = {"t1": ["总览", "插图"], "t2": ["总览"]}
        self.assertEqual(_page_tags(["总览"], directory), [])
        self.assertEqual(_page_tags(["插图", "t1"], directory), ["t1"])
        with self.service() as client:
            self.answers = [{"outcome": "insufficient_evidence", "gap": "心电图"},
                            {"outcome": "lookup", "topics": ["未收录的文件"]}]
            result = self.ask(client, "心电图有什么用？").raise_for_status().json()
            self.assertEqual(len(self.requests), 2)
            self.assertEqual(result["outcome"], "insufficient_evidence")
            self.assertIn("心电图", result["answer"])
            self.assertNotIn("文件", str(result))

    def test_missing_page_retry_can_return_long_readings_without_sending_links(self):
        long_note = "学习记录。" * 126
        self.write([{**DATA[0], "text": long_note}, DATA[1]])
        with self.service() as client:
            self.answers = [{"outcome": "lookup", "topics": ["t1"]}, select("s2"), select("s2")]
            body = self.ask(client, "均衡饮食，蔬菜水果？").raise_for_status().json()
            self.assertEqual(body["citations"][0]["quote"], long_note)
            self.assertNotIn("source_url", self.requests[-1]["messages"][-1]["content"])
            self.assertEqual(body["citations"][0]["source_url"], DATA[0]["source_url"])
