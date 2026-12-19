import json
import os
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("AWS_DEFAULT_REGION", "ap-southeast-2")
os.environ.setdefault("CHUNKS_TABLE", "test-chunks")
os.environ.setdefault("JOBS_TABLE", "test-jobs")
os.environ.setdefault("OCR_API_BASE_URL", "https://api.example.test/prod")

import lambda_indexer


class IndexerBatchTests(unittest.TestCase):
    def test_post_splits_large_jobs_into_batches(self):
        ids = [f"doc-{i}" for i in range(20)]
        jobs, client = MagicMock(), MagicMock()
        with patch.object(lambda_indexer, "_jobs_table", jobs), \
                patch.object(lambda_indexer, "_lambda_client", client), \
                patch.object(lambda_indexer, "BATCH_SIZE", 8):
            resp = lambda_indexer.lambda_handler(
                {"httpMethod": "POST", "body": json.dumps({"document_ids": ids})}, None)
        self.assertEqual(202, resp["statusCode"])
        self.assertEqual(3, client.invoke.call_count)
        self.assertEqual(20, jobs.put_item.call_args.kwargs["Item"]["total"])
        sent = [json.loads(c.kwargs["Payload"])["document_ids"] for c in client.invoke.call_args_list]
        self.assertEqual(ids, [d for batch in sent for d in batch])

    def test_rejects_more_than_the_limit(self):
        ids = [f"doc-{i}" for i in range(lambda_indexer.MAX_DOCUMENTS + 1)]
        resp = lambda_indexer.lambda_handler({"httpMethod": "POST", "body": json.dumps({"document_ids": ids})}, None)
        self.assertEqual(400, resp["statusCode"])

    def test_last_batch_sets_final_status(self):
        jobs = MagicMock()
        jobs.update_item.side_effect = [
            {"Attributes": {"total": 3, "done_count": 3, "errors": [{"document_id": "b"}],
                            "indexed_documents": [{"document_id": "a"}]}},
            {},
        ]
        outcomes = {"a": (True, {"document_id": "a"}), "b": (False, {"document_id": "b", "error": "x"})}
        with patch.object(lambda_indexer, "_jobs_table", jobs), \
                patch.object(lambda_indexer, "_index_one", side_effect=lambda d: outcomes[d]):
            lambda_indexer._run_indexing("job-1", ["a", "b"])
        final = jobs.update_item.call_args_list[-1].kwargs
        self.assertEqual("partial", final["ExpressionAttributeValues"][":s"])

    def test_status_action_reads_meta_rows(self):
        def meta(doc_id):
            return {"chunk_count": 12, "pages": 4, "tables": 1, "chunker_version": 3, "indexed_at": 1} if doc_id == "a" else None
        with patch.object(lambda_indexer, "_meta", side_effect=meta):
            resp = lambda_indexer.lambda_handler({"httpMethod": "POST", "body": json.dumps(
                {"action": "status", "document_ids": ["a", "b"]})}, None)
        body = json.loads(resp["body"])
        self.assertTrue(body["documents"]["a"]["indexed"])
        self.assertTrue(body["documents"]["a"]["current"])
        self.assertFalse(body["documents"]["b"]["indexed"])


if __name__ == "__main__":
    unittest.main()
