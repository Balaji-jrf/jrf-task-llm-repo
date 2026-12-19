"""Fetch OCR documents, create searchable chunks, and persist them in DynamoDB.

Flow:
1. Validate the selected document IDs and create an asynchronous job.
2. Fetch document metadata, then fetch its OCR JSON from the presigned URL.
3. Hash and chunk the page-local text and table rows.
4. Reuse unchanged chunks or replace old chunks, then save per-document results.

Routes:
  POST /api/llm/documents/index          Start an indexing job (1 to 200 documents).
       body {"action": "status", "document_ids": [...], "include_extraction": bool}
       instead returns, per document, whether it is indexed (and whether it has
       extraction runs), without starting anything.
  GET  /api/llm/documents/index/{job_id} Poll the job result.

Large jobs are split into batches of BATCH_SIZE documents; each batch runs in its
own asynchronous invocation and adds its results to the job, so 100+ documents
index in about the time of one batch.

Each indexed document also gets a "#META" row (chunk count, pages, chunker
version, time) in the chunks table, which the status action reads.
"""

import hashlib
import json
import logging
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import boto3
from boto3.dynamodb.conditions import Key

from chunker import CHUNKER_VERSION, chunk_document

MAX_DOCUMENTS = int(os.environ.get("MAX_INDEX_DOCUMENTS", "200"))
BATCH_SIZE = int(os.environ.get("INDEX_BATCH_SIZE", "8"))
META_ID = "#META"

_LOG = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

CHUNKS_TABLE    = os.environ["CHUNKS_TABLE"]           # jrf-task-llm-Chunks
JOBS_TABLE      = os.environ["JOBS_TABLE"]             # jrf-task-llm-Jobs
OCR_API_BASE_URL = os.environ["OCR_API_BASE_URL"].rstrip("/")
ALLOWED_ORIGIN  = os.environ.get("ALLOWED_ORIGIN", "*")
FUNCTION_NAME   = os.environ.get("AWS_LAMBDA_FUNCTION_NAME", "")

_dynamo        = boto3.resource("dynamodb")
_lambda_client = boto3.client("lambda")
_chunks_table  = _dynamo.Table(CHUNKS_TABLE)
_jobs_table    = _dynamo.Table(JOBS_TABLE)


# ── helpers ──────────────────────────────────────────────────────────────────

def _cors(body: dict, status: int = 200) -> dict:
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": ALLOWED_ORIGIN,
            "Access-Control-Allow-Headers": "Content-Type",
            "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
        },
        "body": json.dumps(body, default=str),
    }


def _http_get_json(url: str) -> dict:
    """Fetch a URL and return parsed JSON. Raises on HTTP or parse errors."""
    import urllib.request
    _LOG.info("[FETCH] GET %s", url[:120])
    with urllib.request.urlopen(url, timeout=60) as resp:
        raw = resp.read()
    _LOG.info("[FETCH] response size=%d bytes", len(raw))
    return json.loads(raw)


def _fetch_ocr_document(document_id: str) -> dict:
    """Fetch document metadata, then retrieve the OCR JSON from its signed URL."""
    meta_url = f"{OCR_API_BASE_URL}/document/{document_id}"
    _LOG.info("[OCR] Step 1 — fetching document metadata for %s", document_id)
    metadata = _http_get_json(meta_url)

    _LOG.info(
        "[OCR] metadata keys=%s  status=%s  filename=%s",
        list(metadata.keys()),
        metadata.get("status"),
        metadata.get("filename"),
    )

    if metadata.get("status") != "completed":
        raise ValueError(
            f"Document {document_id} is not completed (status={metadata.get('status')})"
        )

    ocr_url = metadata.get("ocr_presigned_url")
    if not ocr_url:
        raise ValueError(
            f"Document {document_id} has no ocr_presigned_url. "
            f"Available keys: {list(metadata.keys())}"
        )

    _LOG.info("[OCR] Step 2 — fetching OCR JSON from presigned URL")
    ocr_data = _http_get_json(ocr_url)

    _LOG.info(
        "[OCR] OCR JSON keys=%s  element_count=%s",
        list(ocr_data.keys()),
        len(ocr_data.get("elements", [])) if isinstance(ocr_data.get("elements"), list) else "N/A",
    )

    # Merge document_id and filename so chunker always has them
    return {
        **ocr_data,
        "document_id": document_id,
        "filename": metadata.get("filename") or ocr_data.get("filename") or document_id,
        "doc_name": metadata.get("doc_name") or metadata.get("filename") or document_id,
        "doc_tag": metadata.get("doc_tag") or "",
    }


def _floats_to_decimal(obj):
    """Recursively convert float values to Decimal for DynamoDB compatibility."""
    from decimal import Decimal
    if isinstance(obj, float):
        # Round to 10dp to avoid DynamoDB precision issues
        return Decimal(str(round(obj, 10)))
    if isinstance(obj, dict):
        return {k: _floats_to_decimal(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_floats_to_decimal(i) for i in obj]
    return obj


def _write_chunks(chunks: list[dict]) -> None:
    _LOG.info("[DDB] Writing %d chunks to %s", len(chunks), CHUNKS_TABLE)
    with _chunks_table.batch_writer() as batch:
        for chunk in chunks:
            # Filter nulls, convert floats → Decimal (DynamoDB requirement)
            item = _floats_to_decimal({k: v for k, v in chunk.items() if v is not None})
            batch.put_item(Item=item)
    _LOG.info("[DDB] Batch write complete")


def _write_meta(document_id: str, filename: str, chunks: list[dict], source_hash: str) -> None:
    _chunks_table.put_item(Item=_floats_to_decimal({
        "document_id": document_id,
        "chunk_id": META_ID,
        "filename": filename,
        "chunk_count": len(chunks),
        "pages": len({c["page"] for c in chunks}),
        "tables": len({t for c in chunks for t in c.get("tables", [])}),
        "source_hash": source_hash,
        "chunker_version": CHUNKER_VERSION,
        "indexed_at": int(time.time()),
    }))


def _meta(document_id: str) -> dict | None:
    resp = _chunks_table.query(
        KeyConditionExpression=Key("document_id").eq(document_id) & Key("chunk_id").eq(META_ID),
    )
    items = resp.get("Items", [])
    return items[0] if items else None


def index_status(document_ids: list[str]) -> dict:
    def one(doc_id):
        try:
            meta = _meta(doc_id)
        except Exception as exc:  # noqa: BLE001
            return doc_id, {"indexed": False, "error": str(exc)[:120]}
        if not meta:
            return doc_id, {"indexed": False}
        version = int(meta.get("chunker_version", 0))
        return doc_id, {
            "indexed": True,
            "current": version >= CHUNKER_VERSION,
            "chunks": int(meta.get("chunk_count", 0)),
            "pages": int(meta.get("pages", 0)),
            "tables": int(meta.get("tables", 0)),
            "indexed_at": int(meta.get("indexed_at", 0)),
        }
    with ThreadPoolExecutor(max_workers=min(16, max(1, len(document_ids)))) as pool:
        return dict(pool.map(one, document_ids))


def _existing_chunks(document_id: str) -> list[dict]:
    items = []
    kwargs = {
        "KeyConditionExpression": Key("document_id").eq(document_id),
        "ProjectionExpression": "document_id, chunk_id, source_hash, chunker_version",
    }
    while True:
        response = _chunks_table.query(**kwargs)
        items.extend(response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            return items
        kwargs["ExclusiveStartKey"] = last_key


def _delete_existing_chunks(document_id: str, items: list[dict] | None = None) -> None:
    items = items if items is not None else _existing_chunks(document_id)
    _LOG.info("[DDB] Deleting %d existing chunks for document_id=%s", len(items), document_id)
    with _chunks_table.batch_writer() as batch:
        for item in items:
            batch.delete_item(Key={"document_id": item["document_id"], "chunk_id": item["chunk_id"]})


# ── async worker ─────────────────────────────────────────────────────────────

def _index_one(doc_id: str) -> tuple[bool, dict]:
    """Index one document. Returns (ok, result-or-error)."""
    _LOG.info("[DOC] Processing document_id=%s", doc_id)
    try:
        ocr = _fetch_ocr_document(doc_id)
        filename = ocr.get("doc_name") or ocr.get("filename") or doc_id
        source_hash = hashlib.sha256(
            json.dumps(ocr, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        chunks = chunk_document(ocr, source_hash=source_hash)
        _LOG.info("[DOC] Chunked — document_id=%s  chunks=%d", doc_id, len(chunks))
        if not chunks:
            raise ValueError(f"{filename} has no searchable OCR text or table rows.")

        existing = _existing_chunks(doc_id)
        has_meta = any(item.get("chunk_id") == META_ID for item in existing)
        existing = [item for item in existing if item.get("chunk_id") != META_ID]
        pages = len({c["page"] for c in chunks})
        if (
            has_meta
            and len(existing) == len(chunks)
            and all(
                item.get("source_hash") == source_hash
                and item.get("chunker_version") == chunks[0]["chunker_version"]
                for item in existing
            )
        ):
            _LOG.info("[DOC] Reusing %d unchanged chunks for %s", len(existing), doc_id)
            return True, {"document_id": doc_id, "filename": filename, "pages": pages,
                          "chunks_indexed": 0, "chunks_reused": len(existing), "unchanged": True}

        _delete_existing_chunks(doc_id, existing)
        _write_chunks(chunks)
        _write_meta(doc_id, filename, chunks, source_hash)
        _LOG.info("[DOC] SUCCESS document_id=%s  chunks_indexed=%d", doc_id, len(chunks))
        return True, {"document_id": doc_id, "filename": filename, "pages": pages,
                      "chunks_indexed": len(chunks), "chunks_reused": 0, "unchanged": False}
    except Exception as exc:
        _LOG.exception("[DOC] FAILED document_id=%s  error=%s", doc_id, exc)
        return False, {"document_id": doc_id, "error": str(exc)[:300]}


def _run_indexing(job_id: str, document_ids: list[str]) -> None:
    """Index one batch of a job and add its results to the job record."""
    _LOG.info("[JOB] job_id=%s batch of %d documents", job_id, len(document_ids))
    with ThreadPoolExecutor(max_workers=min(4, len(document_ids))) as pool:
        outcomes = list(pool.map(_index_one, document_ids))
    indexed = [info for ok, info in outcomes if ok]
    errors = [info for ok, info in outcomes if not ok]

    item = _jobs_table.update_item(
        Key={"job_id": job_id},
        UpdateExpression=(
            "SET indexed_documents = list_append(if_not_exists(indexed_documents, :empty), :i), "
            "errors = list_append(if_not_exists(errors, :empty), :e) ADD done_count :n"
        ),
        ExpressionAttributeValues={":i": indexed, ":e": errors, ":empty": [], ":n": len(document_ids)},
        ReturnValues="ALL_NEW",
    )["Attributes"]
    total = int(item.get("total", len(document_ids)))
    if int(item.get("done_count", 0)) >= total:
        all_errors = item.get("errors") or []
        all_indexed = item.get("indexed_documents") or []
        final_status = "completed" if not all_errors else ("partial" if all_indexed else "failed")
        _jobs_table.update_item(
            Key={"job_id": job_id},
            UpdateExpression="SET #s = :s, completed_at = :t",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":s": final_status, ":t": int(time.time())},
        )
        _LOG.info("[JOB] Finished job_id=%s status=%s", job_id, final_status)


# ── handler ───────────────────────────────────────────────────────────────────

def lambda_handler(event, context):
    _LOG.info("[HANDLER] event keys=%s", list(event.keys()))

    # Async worker invocation (no httpMethod)
    if "job_id" in event and "document_ids" in event and "httpMethod" not in event:
        _LOG.info("[HANDLER] Async worker invocation — job_id=%s", event["job_id"])
        _run_indexing(event["job_id"], event["document_ids"])
        return

    method = event.get("httpMethod", "")
    path   = event.get("path", "")
    _LOG.info("[HANDLER] HTTP %s %s", method, path)

    if method == "OPTIONS":
        return _cors({})

    # POST /api/llm/documents/index
    if method == "POST":
        try:
            body         = json.loads(event.get("body") or "{}")
            document_ids = body.get("document_ids", [])
            _LOG.info("[POST] index request document_ids=%s", document_ids)

            if (
                not isinstance(document_ids, list)
                or not document_ids
                or len(document_ids) > MAX_DOCUMENTS
                or any(not isinstance(doc_id, str) or not doc_id.strip() for doc_id in document_ids)
            ):
                return _cors({"error": f"document_ids must contain between 1 and {MAX_DOCUMENTS} document IDs"}, 400)
            document_ids = list(dict.fromkeys(doc_id.strip() for doc_id in document_ids))

            if body.get("action") == "status":
                result = {"documents": index_status(document_ids), "chunker_version": CHUNKER_VERSION}
                if body.get("include_extraction"):
                    import corpus  # only needed for this lookup
                    result["extraction"] = corpus.extraction_summary(document_ids)
                return _cors(result)

            job_id = str(uuid.uuid4())
            batches = [document_ids[i:i + BATCH_SIZE] for i in range(0, len(document_ids), BATCH_SIZE)]
            _LOG.info("[POST] Creating job job_id=%s (%d batches)", job_id, len(batches))
            _jobs_table.put_item(Item={
                "job_id":       job_id,
                "status":       "running",
                "document_ids": document_ids,
                "total":        len(document_ids),
                "done_count":   0,
                "indexed_documents": [],
                "errors":       [],
                "created_at":   int(time.time()),
                "expires_at":   int(time.time()) + 86400,
            })

            for batch in batches:
                _lambda_client.invoke(
                    FunctionName=FUNCTION_NAME,
                    InvocationType="Event",
                    Payload=json.dumps({"job_id": job_id, "document_ids": batch}),
                )
            _LOG.info("[POST] Async invokes dispatched job_id=%s", job_id)
            return _cors({"job_id": job_id, "status": "running"}, 202)

        except Exception as exc:
            _LOG.exception("[POST] /index failed: %s", exc)
            return _cors({"error": str(exc)}, 500)

    # GET /api/llm/documents/index/{job_id}
    if method == "GET":
        job_id = (event.get("pathParameters") or {}).get("job_id", "")
        _LOG.info("[GET] polling job_id=%s", job_id)
        if not job_id:
            return _cors({"error": "job_id required"}, 400)
        item = _jobs_table.get_item(Key={"job_id": job_id}).get("Item")
        if not item:
            _LOG.warning("[GET] job not found job_id=%s", job_id)
            return _cors({"error": "job not found"}, 404)
        _LOG.info("[GET] job_id=%s  status=%s", job_id, item.get("status"))
        return _cors(item)

    _LOG.warning("[HANDLER] Unmatched route method=%s path=%s", method, path)
    return _cors({"error": "not found"}, 404)
