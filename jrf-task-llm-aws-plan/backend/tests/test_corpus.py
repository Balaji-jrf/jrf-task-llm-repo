import json
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("AWS_DEFAULT_REGION", "ap-southeast-2")
os.environ.setdefault("CHUNKS_TABLE", "test-chunks")
os.environ.setdefault("CHATS_TABLE", "test-chats")
os.environ.setdefault("JOBS_TABLE", "test-jobs")
os.environ.setdefault("OCR_API_BASE_URL", "https://api.example.test/prod")

import corpus
from chunker import chunk_document


def make_doc(doc_id, name, pages):
    """pages: {page: [(kind, text)]} -> OCR json with layout + a table on page 2."""
    layout = []
    for page, blocks in pages.items():
        for i, (kind, text) in enumerate(blocks):
            y = 0.1 + i * 0.1
            layout.append({"page": page, "type": kind, "text": text, "bbox": [0.1, y, 0.9, y + 0.08]})
    return {"document_id": doc_id, "filename": name, "layout": layout,
            "elements": [{"page": 1, "text": "line that layout covers", "bbox": [0.1, 0.9, 0.5, 0.95]}],
            "tables": [{"page": 2, "bbox": [0.1, 0.6, 0.9, 0.9],
                        "rows": [["Year", "Relief works", "Persons"], ["1876", "Bidar canal", "12,400"]]}]}


DOC_A = make_doc("doc-a", "Dewan Address 1914.pdf", {
    1: [("title", "Famine relief"), ("text", "Scarcity in Bidar district led to relief works on the canal."),
        ("page_number", "1"), ("text", "The Dewan praised the ryots of Mysore.")],
    2: [("section_header", "Irrigation"), ("text", "Tanks were repaired in Kolar.")],
})
DOC_B = make_doc("doc-b", "Dewan Address 1915.pdf", {
    1: [("text", "Railway extension to Shimoga was sanctioned."),
        ("text", "Famine was averted because rainfall was normal.")],
})


class ChunkerV3Tests(unittest.TestCase):
    def test_layout_blocks_keep_kind_span_and_box(self):
        chunks = chunk_document(DOC_A)
        page1 = [c for c in chunks if c["page"] == 1]
        self.assertTrue(page1)
        text = "\n".join(c["text"] for c in page1)
        self.assertNotIn("line that layout covers", text)  # lines skipped where layout exists
        self.assertNotIn("\n1\n", f"\n{text}\n")  # page numbers skipped
        block = page1[0]["blocks"][0]
        self.assertEqual("title", block["k"])
        self.assertEqual("Famine relief", page1[0]["text"][block["s"]:block["e"]])

    def test_table_rows_share_one_block_and_section_is_kept(self):
        chunks = chunk_document(DOC_A)
        page2 = [c for c in chunks if c["page"] == 2]
        table_blocks = [b for c in page2 for b in c["blocks"] if b["k"] == "table"]
        self.assertEqual(1, len(table_blocks))
        self.assertEqual("p2-t1", table_blocks[0]["t"])
        self.assertTrue(any(c.get("section") == "Irrigation" for c in page2))
        self.assertIn("1876 | Bidar canal | 12,400", "\n".join(c["text"] for c in page2))


class RankingTests(unittest.TestCase):
    def setUp(self):
        self.passages = corpus.ocr_passages(chunk_document(DOC_A) + chunk_document(DOC_B))

    def test_expansion_keywords_find_synonyms(self):
        plain = corpus.rank(self.passages, "famine", [])
        expanded = corpus.rank(self.passages, "famine", ["scarcity", "relief works"])
        top_plain = plain[0][1]["document_id"]
        self.assertIn(top_plain, {"doc-a", "doc-b"})
        scores = {p["chunk_id"]: s for s, p in expanded}
        relief = next(p for p in self.passages if "Scarcity" in p["text"])
        self.assertGreater(scores[relief["chunk_id"]], dict((p["chunk_id"], s) for s, p in plain)[relief["chunk_id"]])

    def test_focused_pick_caps_passages_per_document(self):
        ranked = corpus.rank(self.passages, "famine relief Bidar canal railway", [])
        picked = corpus.pick_focused(ranked, limit=10, per_doc=1)
        self.assertEqual(len(picked), len({p["document_id"] for p in picked}))

    def test_thorough_groups_each_matching_document(self):
        ranked = corpus.rank(self.passages, "famine", [])
        groups = corpus.pick_thorough(ranked, per_doc=2)
        self.assertEqual({"doc-a", "doc-b"}, {g[0]["document_id"] for g in groups})


class CitationTests(unittest.TestCase):
    def test_invalid_markers_are_dropped_and_boxes_follow_the_claim(self):
        passages = corpus.ocr_passages(chunk_document(DOC_A))
        p = next(x for x in passages if x["page"] == 1)
        p["source_id"] = "S1"
        text = "Relief works were opened on the canal in Bidar [S1, S9]. Unsupported [S4]."
        text = corpus._normalise_markers(text, {"S1"})
        self.assertNotIn("S9", text)
        self.assertNotIn("[S4]", text)
        sources = corpus.build_sources(text, [p])
        self.assertTrue(sources[0]["cited"])
        boxes = sources[0]["highlights"]
        self.assertTrue(boxes)
        # The paragraph about the canal, not the title or the Dewan sentence.
        self.assertEqual([0.1, 0.2, 0.9, 0.28], boxes[0]["bbox"])

    def test_table_claim_points_at_the_table(self):
        passages = corpus.ocr_passages(chunk_document(DOC_A))
        p = next(x for x in passages if x["page"] == 2 and "1876" in x["text"])
        hl = corpus.highlights_for(p, "In 1876 the Bidar canal relief works employed 12,400 persons")
        self.assertEqual("table", hl[0]["kind"])
        self.assertEqual("p2-t1", hl[0]["table"])


EXTRACTION = {
    "model_id": "amazon.nova-pro-v1:0",
    "theme_catalogue": [{"theme_id": "T05", "theme_name": "Famine and scarcity"}],
    "themes": [{"theme_id": "T05", "status": "PRESENT", "summary": "Relief works in Bidar.", "page_refs": [1]}],
    "evidence": [{"theme_id": "T05", "statement": "Relief works opened in Bidar.", "quotation": "relief works on the canal",
                  "page": 1, "bbox": [0.1, 0.2, 0.9, 0.28], "evidence_id": "E0001", "confidence": 0.9}],
    "events": [{"description": "Canal works", "date": "1876", "page": 2, "quotation": "Bidar canal"}],
    "entities": [{"name": "Kolar", "type": "location", "page": 2}],
}


class ExtractedTests(unittest.TestCase):
    def test_extracted_result_becomes_citable_passages(self):
        run = {"job_id": "j1", "model_id": "amazon.nova-pro-v1:0", "result": EXTRACTION}
        passages = corpus.extracted_passages("doc-a", "Dewan Address 1914.pdf", run)
        kinds = {p["kind"] for p in passages}
        self.assertTrue({"theme", "evidence", "event", "entities"} <= kinds)
        ev = next(p for p in passages if p["kind"] == "evidence")
        self.assertEqual([0.1, 0.2, 0.9, 0.28], ev["bbox"])
        self.assertIn("Famine and scarcity", ev["text"])

    def test_latest_extraction_prefers_requested_model(self):
        listing = {"results": [
            {"job_id": "new", "model_id": "amazon.nova-lite-v1:0", "completed_at": "2026-12-18"},
            {"job_id": "old", "model_id": "amazon.nova-pro-v1:0", "completed_at": "2026-12-10"},
        ]}
        calls = []

        def fake(url, timeout=25):
            calls.append(url)
            return listing if url.endswith("/doc-a") else {"result": EXTRACTION}
        with patch.object(corpus, "_http_json", side_effect=fake), \
                patch.object(corpus, "EXTRACTION_API_BASE_URL", "https://api.example.test/prod"):
            run = corpus.latest_extraction("doc-a", "amazon.nova-pro-v1:0")
        self.assertEqual("old", run["job_id"])
        self.assertTrue(calls[-1].endswith("/doc-a/old"))


class AnswerTests(unittest.TestCase):
    def fake_converse(self, model_id, system, messages, max_tokens=1500, temperature=0.1):
        prompt = messages[-1]["content"][0]["text"]
        self.prompts.append((system, prompt))
        if system == corpus.UNDERSTAND_SYSTEM:
            if "zeppelin" in prompt:
                text = json.dumps({"standalone_question": "zeppelin?", "keywords": ["airship"]})
            else:
                text = json.dumps({"standalone_question": "What famine relief was given?",
                                   "keywords": ["scarcity", "relief works"]})
        elif system == corpus.MAP_SYSTEM:
            ids = [line.split("]")[0][1:] for line in prompt.split("\n") if line.startswith("[S")]
            text = "\n".join(f"- note from {sid} [{sid}]" for sid in ids[:1])
        else:
            text = "Relief works opened on the Bidar canal [S1]. Famine was averted in 1915 [S2, S99]."
        return {"text": text, "usage": {"input_tokens": 10, "output_tokens": 5}, "seconds": 0.1}

    def setUp(self):
        self.prompts = []
        self.chunks = chunk_document(DOC_A) + chunk_document(DOC_B)

    def run_answer(self, depth, source="ocr", docs=("doc-a", "doc-b", "doc-missing")):
        stages = []
        with patch.object(corpus.bedrock_model, "converse", side_effect=self.fake_converse):
            out = corpus.answer(model_id="amazon.nova-pro-v1:0", question="famine relief?",
                                document_ids=list(docs), source=source, depth=depth, history=[],
                                load_chunks=lambda ids: [c for c in self.chunks if c["document_id"] in ids],
                                progress=stages.append)
        return out, stages

    def test_focused_answer_cites_across_documents(self):
        out, stages = self.run_answer("focused")
        self.assertEqual(["doc-missing"], out["not_indexed"])
        self.assertNotIn("S99", out["text"])
        cited = [s for s in out["sources"] if s["cited"]]
        self.assertTrue(cited)
        self.assertTrue(all(s["highlights"] for s in cited))
        self.assertIn("Searching", " ".join(stages))
        self.assertEqual(2, out["usage"]["calls"]["helper"] + out["usage"]["calls"]["answer"])

    def test_thorough_answer_reads_batches_then_writes(self):
        out, stages = self.run_answer("thorough")
        self.assertGreaterEqual(out["batches"], 1)
        self.assertIn("read", out["usage"]["calls"])
        self.assertTrue(any(s.startswith("Read ") for s in stages))

    def test_no_match_short_circuits_without_answer_call(self):
        with patch.object(corpus.bedrock_model, "converse", side_effect=self.fake_converse):
            out = corpus.answer(model_id="amazon.nova-pro-v1:0", question="zeppelin",
                                document_ids=["doc-b"], source="ocr", depth="focused", history=[],
                                load_chunks=lambda ids: chunk_document(DOC_B))
        self.assertEqual([], out["sources"])
        self.assertNotIn("answer", out["usage"].get("calls", {}))


if __name__ == "__main__":
    unittest.main()
