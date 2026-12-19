"""One answer across many documents (1 to 200), from the full OCR or the extracted data.

Pipeline for a question:
  1. Understand: rewrite a follow-up into a standalone question and list search
     keywords, including spelling variants and related historical terms (small model).
  2. Gather passages:
       ocr        page-local OCR chunks (text, layout blocks, table rows) from DynamoDB
       extracted  the latest extraction run of each document: evidence, events,
                  relationships, governance entries and theme summaries
       both       the two together
  3. Rank every passage of every selected document with BM25 (question words count
     fully, expansion keywords at half weight, section headings help).
  4. Answer:
       focused   the best passages overall (at most a few per document) in one call
       thorough  every document with a match is read in batches (map), each batch
                 returns cited notes, and a final call writes the answer (reduce).
                 Use it for "what do all these documents say about X".
  5. Cite: [S#] markers are checked against the passages actually given, and each
     cited passage gets the boxes (paragraph, heading, table) that best match the
     sentences that cite it, so the viewer can open the page and draw them.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import bedrock_model

_LOG = logging.getLogger(__name__)

EXTRACTION_API_BASE_URL = os.environ.get(
    "EXTRACTION_API_BASE_URL", os.environ.get("OCR_API_BASE_URL", "")
).rstrip("/")
FOCUSED_PASSAGES = int(os.environ.get("CORPUS_FOCUSED_PASSAGES", "18"))
FOCUSED_PER_DOC = int(os.environ.get("CORPUS_FOCUSED_PER_DOC", "4"))
THOROUGH_PER_DOC = int(os.environ.get("CORPUS_THOROUGH_PER_DOC", "3"))
THOROUGH_BATCH_PASSAGES = int(os.environ.get("CORPUS_BATCH_PASSAGES", "18"))
THOROUGH_PARALLEL = int(os.environ.get("CORPUS_PARALLEL_CALLS", "4"))
PASSAGE_CHARS = int(os.environ.get("CORPUS_PASSAGE_CHARS", "2400"))
SOURCE_EXCERPT_CHARS = 900
MAX_RETURNED_SOURCES = 60

STOP_WORDS = set("""
a about above after again all also am an and any are as at be because been before being below between both
but by can could did do does doing down during each few for from further had has have having he her here hers
him his how i if in into is it its itself just me more most my no nor not now of off on once only or other
our out over own same she should so some such than that the their them then there these they this those
through to too under until up very was we were what when where which while who whom why will with would you
your yours give tell show list explain describe document documents mention mentioned say says said page pages
""".split())

_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
_MARKER = re.compile(r"\[(S\d+(?:\s*[,;]\s*S\d+)*)\]", re.IGNORECASE)


# ── text helpers ──────────────────────────────────────────────────────────────

def _stem(word: str) -> str:
    for suffix in ("ies", "ing", "ed", "es", "s"):
        if len(word) > len(suffix) + 3 and word.endswith(suffix):
            return word[: -len(suffix)] + ("y" if suffix == "ies" else "")
    return word


def tokens(text: str) -> list[str]:
    return [_stem(w) for w in _TOKEN.findall(str(text or "").lower()) if w not in STOP_WORDS and len(w) > 1]


def _json_object(text: str):
    text = re.sub(r"^```(?:json)?|```$", "", str(text or "").strip(), flags=re.M).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except ValueError:
        return None


# ── 1. understand the question ───────────────────────────────────────────────

UNDERSTAND_SYSTEM = """You prepare searches over OCR text of historical and policy documents
(colonial India, princely states such as Mysore and Hyderabad, district reports, speeches,
gazetteers, statistical tables). Return ONLY JSON:
{"standalone_question": "...", "keywords": ["...", ...]}
- standalone_question: the user's latest question rewritten so it makes sense without the
  conversation (resolve "it", "they", "that year", "these documents"). Keep its meaning.
- keywords: 6 to 16 single words or short phrases that would appear in the source text:
  the key nouns, names, places and years of the question, synonyms, old or variant spellings
  (e.g. Mysore/Mysuru, ryot/raiyat, Bijapur/Vijayapura), and closely related terms
  (e.g. famine -> scarcity, relief works, distress). No explanations."""


def understand(question: str, history: list[dict], usage: dict) -> dict:
    convo = "\n".join(
        f"User: {t.get('question', '')}\nAssistant: {str(t.get('answer', ''))[:600]}"
        for t in history[-3:]
    )
    prompt = (f"Conversation so far:\n{convo}\n\n" if convo else "") + f"Latest question: {question}"
    try:
        out = bedrock_model.converse(
            bedrock_model.HELPER_MODEL_ID, UNDERSTAND_SYSTEM,
            [{"role": "user", "content": [{"text": prompt}]}], max_tokens=400, temperature=0,
        )
        _add_usage(usage, out["usage"], "helper")
        obj = _json_object(out["text"]) or {}
    except Exception as exc:  # the answer still works with the plain question
        _LOG.warning("Question understanding skipped: %s", exc)
        obj = {}
    standalone = str(obj.get("standalone_question") or "").strip() or question
    keywords = [str(k).strip() for k in (obj.get("keywords") or []) if str(k).strip()][:16]
    return {"standalone": standalone[:600], "keywords": keywords}


# ── 2. gather passages ───────────────────────────────────────────────────────

def ocr_passages(chunks: list[dict]) -> list[dict]:
    out = []
    for c in chunks:
        if c.get("chunk_id", "").startswith("#"):
            continue
        out.append({
            "origin": "ocr",
            "kind": c.get("content_type") or "text",
            "document_id": c["document_id"],
            "filename": c.get("filename") or c["document_id"],
            "page": int(c.get("page") or c.get("page_start") or 1),
            "section": c.get("section") or "",
            "text": c.get("text") or "",
            "bbox": c.get("bbox"),
            "blocks": c.get("blocks") or [],
            "tables": c.get("tables") or [],
            "chunk_id": c.get("chunk_id"),
        })
    return out


def _http_json(url: str, timeout: int = 25):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def latest_extraction(document_id: str, model_id: str = "") -> dict | None:
    """Latest completed extraction run of a document (optionally of one model)."""
    if not EXTRACTION_API_BASE_URL:
        return None
    listing = _http_json(f"{EXTRACTION_API_BASE_URL}/api/extraction/results/{document_id}")
    runs = [r for r in listing.get("results") or [] if r.get("job_id")]
    runs = [r for r in runs if str(r.get("status", "completed")).lower() in ("completed", "complete", "")]
    if model_id:
        runs = [r for r in runs if r.get("model_id") == model_id] or runs
    runs.sort(key=lambda r: str(r.get("completed_at", "")), reverse=True)
    for run in runs[:3]:
        try:
            full = _http_json(f"{EXTRACTION_API_BASE_URL}/api/extraction/results/{document_id}/{run['job_id']}", 40)
        except Exception as exc:
            _LOG.warning("Could not load extraction %s/%s: %s", document_id, run.get("job_id"), exc)
            continue
        result = full.get("result")
        if isinstance(result, dict):
            return {"job_id": run["job_id"], "model_id": run.get("model_id") or result.get("model_id"),
                    "completed_at": run.get("completed_at"), "result": result}
    return None


def extraction_summary(document_ids: list[str]) -> dict:
    """{document_id: {runs, latest_model, latest_at}} for the picker (no full results)."""
    def one(doc_id):
        try:
            listing = _http_json(f"{EXTRACTION_API_BASE_URL}/api/extraction/results/{doc_id}", 15)
            runs = [r for r in listing.get("results") or [] if r.get("job_id")]
            runs.sort(key=lambda r: str(r.get("completed_at", "")), reverse=True)
            return doc_id, {"runs": len(runs), "latest_model": runs[0].get("model_id") if runs else None,
                            "latest_at": runs[0].get("completed_at") if runs else None}
        except Exception as exc:
            return doc_id, {"runs": 0, "error": str(exc)[:120]}
    if not EXTRACTION_API_BASE_URL:
        return {}
    with ThreadPoolExecutor(max_workers=12) as pool:
        return dict(pool.map(one, document_ids))


def _page(value) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 1


def extracted_passages(document_id: str, filename: str, run: dict) -> list[dict]:
    """Turn one extraction result into searchable, citable passages."""
    result = run["result"]
    names = {t.get("theme_id"): t.get("theme_name") for t in result.get("theme_catalogue") or []}
    for t in result.get("themes") or []:
        names.setdefault(t.get("theme_id"), t.get("theme_name"))
    base = {"origin": "extracted", "document_id": document_id, "filename": filename,
            "run_model": run.get("model_id"), "run_job": run.get("job_id"), "blocks": [], "section": ""}
    out = []

    understanding = result.get("document_understanding") or {}
    overview = " ".join(str(understanding.get(k) or "") for k in ("title", "summary", "document_type", "period", "region")).strip()
    if overview:
        out.append({**base, "kind": "overview", "page": 1, "text": f"Document overview: {overview}", "bbox": None})

    for t in result.get("themes") or []:
        if str(t.get("status", "")).upper() in ("NOT_FOUND", "") or not t.get("summary"):
            continue
        refs = t.get("page_refs") or []
        out.append({**base, "kind": "theme", "theme_id": t.get("theme_id"),
                    "section": f"{t.get('theme_id')} {names.get(t.get('theme_id')) or ''}".strip(),
                    "page": _page(refs[0] if refs else 1), "bbox": None,
                    "text": f"Theme {t.get('theme_id')} {names.get(t.get('theme_id')) or ''} "
                            f"({t.get('status')}): {t.get('summary')}"})

    for e in result.get("evidence") or []:
        theme = f"{e.get('theme_id')} {names.get(e.get('theme_id')) or ''}".strip()
        out.append({**base, "kind": "table" if e.get("source_type") == "table" else "evidence",
                    "theme_id": e.get("theme_id"), "section": theme, "item_id": e.get("evidence_id"),
                    "page": _page(e.get("page")), "bbox": e.get("bbox"),
                    "tables": [e["table_id"]] if e.get("table_id") else [],
                    "quotation": e.get("quotation") or "",
                    "text": f"Evidence for {theme}: {e.get('statement', '')}\nQuote: \"{e.get('quotation', '')}\""})

    for ev in result.get("events") or []:
        detail = ", ".join(x for x in [ev.get("date"), ev.get("location"), "; ".join(ev.get("actors") or [])] if x)
        out.append({**base, "kind": "event", "item_id": ev.get("event_id"), "page": _page(ev.get("page")),
                    "bbox": ev.get("bbox"), "quotation": ev.get("quotation") or "",
                    "text": f"Event ({detail}): {ev.get('description', '')}\nQuote: \"{ev.get('quotation', '')}\""})

    for r in result.get("relationships") or []:
        out.append({**base, "kind": "relationship", "item_id": r.get("rel_id"), "page": _page(r.get("page")),
                    "bbox": r.get("bbox"), "quotation": r.get("quotation") or "",
                    "text": f"Relationship: {r.get('subject')} {r.get('action')} {r.get('object')}\n"
                            f"Quote: \"{r.get('quotation', '')}\""})

    for g in result.get("governance_matrix") or []:
        out.append({**base, "kind": "governance", "item_id": g.get("matrix_id"), "page": _page(g.get("page")),
                    "bbox": g.get("bbox"), "quotation": g.get("quotation") or "",
                    "text": f"Governance: resource {g.get('resource')}; actor {g.get('actor')}; "
                            f"arrangement {g.get('arrangement')}\nQuote: \"{g.get('quotation', '')}\""})

    people = {}
    for en in result.get("entities") or []:
        people.setdefault(_page(en.get("page")), []).append(f"{en.get('name')} ({en.get('type')})")
    for page, items in sorted(people.items()):
        out.append({**base, "kind": "entities", "page": page, "bbox": None,
                    "text": f"Named on page {page}: " + "; ".join(items[:40])})
    return out


# ── 3. rank ──────────────────────────────────────────────────────────────────

def rank(passages: list[dict], question: str, keywords: list[str]) -> list[tuple[float, dict]]:
    """BM25 over all passages; question terms weigh 1, expansion keywords 0.5."""
    if not passages:
        return []
    weights: dict[str, float] = {}
    for term in tokens(question):
        weights[term] = 1.0
    for phrase in keywords:
        for term in tokens(phrase):
            weights.setdefault(term, 0.5)
    docs_tokens = []
    df: dict[str, int] = {}
    for p in passages:
        toks = tokens(f"{p.get('section', '')} {p['text']}")
        docs_tokens.append(toks)
        for t in set(toks) & weights.keys():
            df[t] = df.get(t, 0) + 1
    n = len(passages)
    avg = sum(len(t) for t in docs_tokens) / max(1, n)
    k1, b = 1.4, 0.75
    phrases = [k.lower() for k in keywords if " " in k.strip()]
    scored = []
    for p, toks in zip(passages, docs_tokens):
        tf: dict[str, int] = {}
        for t in toks:
            if t in weights:
                tf[t] = tf.get(t, 0) + 1
        score = 0.0
        for t, f in tf.items():
            idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
            score += weights[t] * idf * f * (k1 + 1) / (f + k1 * (1 - b + b * len(toks) / max(avg, 1)))
        if phrases:
            low = p["text"].lower()
            score += sum(1.5 for ph in phrases if ph in low)
        if p.get("origin") == "extracted" and p.get("kind") in ("evidence", "table", "theme"):
            score *= 1.15  # already judged relevant to a research theme
        scored.append((score, p))
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored


def pick_focused(ranked, limit=FOCUSED_PASSAGES, per_doc=FOCUSED_PER_DOC):
    picked, per = [], {}
    for score, p in ranked:
        if score <= 0:
            break
        if per.get(p["document_id"], 0) >= per_doc:
            continue
        per[p["document_id"]] = per.get(p["document_id"], 0) + 1
        picked.append(p)
        if len(picked) >= limit:
            break
    return picked


def pick_thorough(ranked, per_doc=THOROUGH_PER_DOC):
    """Best few passages of every document that matches at all, best documents first."""
    by_doc: dict[str, list] = {}
    best: dict[str, float] = {}
    for score, p in ranked:
        if score <= 0:
            break
        lst = by_doc.setdefault(p["document_id"], [])
        if len(lst) < per_doc:
            lst.append(p)
            best[p["document_id"]] = max(best.get(p["document_id"], 0), score)
    order = sorted(by_doc, key=lambda d: best[d], reverse=True)
    return [by_doc[d] for d in order]


# ── 4. answer ────────────────────────────────────────────────────────────────

ANSWER_RULES = """CITATIONS: after every factual sentence or bullet put the source marker(s) it rests on,
exactly as given, e.g. [S3] or [S2, S7]. Cite only sources whose text supports the claim. Never
collect citations at the end and never invent a marker.
GROUNDING: use only the sources. Quote short phrases, names, figures and dates exactly. If the
sources do not answer something, say so plainly instead of guessing. Do not add background knowledge.
ACROSS DOCUMENTS: name the document when it matters (by its file name), compare documents when they
differ or change over time, and point out disagreements between sources. Tables: read the row and
column carefully and give the figure with its unit and year.
FORMAT: Markdown. Start with a direct answer of one to three sentences, then the supporting points
as short paragraphs or bullets, grouped by document, theme or period, whichever reads best."""

ANSWER_SYSTEM = ("You are a research assistant for historians working with digitised archival documents "
                 "(OCR text, layout and tables).\n" + ANSWER_RULES)

MAP_SYSTEM = """You read excerpts from a few archival documents for a historian's question.
Write the facts from these excerpts that help answer the question, one per line, each starting with
"- ", naming the document file, quoting key words, figures and dates exactly, and ending with the
source marker(s), e.g. [S12]. Keep markers exactly as given. Include facts that partly answer or that
contradict. If nothing in the excerpts is relevant, reply with exactly: NONE"""

REDUCE_SYSTEM = ("You are a research assistant for historians. You get research notes gathered from many "
                 "archival documents, each ending with source markers, and you write the answer.\n" + ANSWER_RULES +
                 "\nThe notes are your only sources: keep their markers on the claims you take from them.")


def _source_block(p: dict) -> str:
    where = f"{p['filename']}, page {p['page']}"
    label = {"table": "table rows", "evidence": "extracted evidence", "event": "extracted event",
             "relationship": "extracted relationship", "governance": "extracted governance entry",
             "theme": "extracted theme summary", "overview": "extracted document overview",
             "entities": "extracted names"}.get(p["kind"], "OCR text")
    if p["origin"] == "ocr" and p["kind"] == "mixed":
        label = "OCR text and table rows"
    section = f" | section: {p['section']}" if p.get("section") else ""
    return f"[{p['source_id']}] {where} | {label}{section}\n{p['text'][:PASSAGE_CHARS]}"


def _history_messages(history: list[dict]) -> list[dict]:
    msgs = []
    for turn in history[-3:]:
        if turn.get("question") and turn.get("answer"):
            msgs.append({"role": "user", "content": [{"text": turn["question"]}]})
            msgs.append({"role": "assistant", "content": [{"text": re.sub(_MARKER, "", turn["answer"])[:1500]}]})
    return msgs


def _add_usage(total: dict, usage: dict, step: str):
    total["input_tokens"] = total.get("input_tokens", 0) + int(usage.get("input_tokens", 0))
    total["output_tokens"] = total.get("output_tokens", 0) + int(usage.get("output_tokens", 0))
    total.setdefault("calls", {})
    total["calls"][step] = total["calls"].get(step, 0) + 1


def answer_focused(model_id, question, passages, history, usage):
    context = "\n\n---\n\n".join(_source_block(p) for p in passages)
    messages = _history_messages(history) + [{"role": "user", "content": [{
        "text": f"SOURCES ({len({p['document_id'] for p in passages})} documents):\n\n{context}\n\n---\n\nQUESTION: {question}"}]}]
    out = bedrock_model.converse(model_id, ANSWER_SYSTEM, messages, max_tokens=2500)
    _add_usage(usage, out["usage"], "answer")
    return out["text"]


def answer_thorough(model_id, question, groups, history, usage, progress=None):
    """Map over batches of documents, then reduce the cited notes into one answer."""
    batches, current = [], []
    for group in groups:
        if current and sum(len(g) for g in current) + len(group) > THOROUGH_BATCH_PASSAGES:
            batches.append(current)
            current = []
        current.append(group)
    if current:
        batches.append(current)

    done = [0]

    def read(batch):
        passages = [p for g in batch for p in g]
        context = "\n\n---\n\n".join(_source_block(p) for p in passages)
        try:
            out = bedrock_model.converse(
                model_id,
                MAP_SYSTEM,
                [{"role": "user", "content": [{"text": f"QUESTION: {question}\n\nEXCERPTS:\n\n{context}"}]}],
                max_tokens=1200, temperature=0,
            )
            _add_usage(usage, out["usage"], "read")
            text = out["text"].strip()
        except Exception as exc:
            _LOG.warning("Batch read failed: %s", exc)
            text = ""
        done[0] += 1
        if progress:
            progress(f"Read {done[0]} of {len(batches)} batches of documents")
        return "" if text.upper().startswith("NONE") else text

    with ThreadPoolExecutor(max_workers=THOROUGH_PARALLEL) as pool:
        notes = [n for n in pool.map(read, batches) if n]
    if not notes:
        return "", 0
    if progress:
        progress("Writing the answer from the notes")
    joined = "\n".join(notes)
    messages = _history_messages(history) + [{"role": "user", "content": [{
        "text": f"NOTES from {sum(len(b) for b in batches)} documents:\n{joined}\n\n---\n\nQUESTION: {question}"}]}]
    out = bedrock_model.converse(model_id, REDUCE_SYSTEM, messages, max_tokens=3000)
    _add_usage(usage, out["usage"], "answer")
    return out["text"], len(batches)


# ── 5. citations and boxes ───────────────────────────────────────────────────

def _cited_ids(text: str) -> list[str]:
    return [sid.strip().upper() for group in _MARKER.findall(text) for sid in re.split(r"[,;]", group)]


def _normalise_markers(text: str, valid: set[str]) -> str:
    def fix(match):
        ids = [sid.strip().upper() for sid in re.split(r"[,;]", match.group(1))]
        ids = [sid for sid in dict.fromkeys(ids) if sid in valid]
        return f"[{', '.join(ids)}]" if ids else ""
    return _MARKER.sub(fix, text)


def _claims_by_source(text: str) -> dict[str, str]:
    """For each source id, the text of the sentences/bullets that cite it."""
    claims: dict[str, list[str]] = {}
    for piece in re.split(r"(?<=[.!?\]])\s+|\n+", text):
        for sid in _cited_ids(piece):
            claims.setdefault(sid, []).append(_MARKER.sub("", piece))
    return {sid: " ".join(parts) for sid, parts in claims.items()}


def highlights_for(passage: dict, claim: str) -> list[dict]:
    """The blocks of a passage that best match the claim citing it (max 3)."""
    blocks = passage.get("blocks") or []
    claim_words = set(tokens(claim))
    if blocks and claim_words:
        scored = []
        for blk in blocks:
            words = set(tokens(passage["text"][int(blk.get("s", 0)):int(blk.get("e", 0))]))
            overlap = len(claim_words & words)
            if overlap:
                scored.append((overlap / (len(claim_words) ** 0.5 * max(1, len(words)) ** 0.25), blk))
        scored.sort(key=lambda x: x[0], reverse=True)
        if scored:
            top = scored[0][0]
            chosen = [blk for s, blk in scored[:3] if s >= top * 0.6]
            return [{"bbox": [float(v) for v in blk["b"]], "kind": blk.get("k", "text"),
                     **({"table": blk["t"]} if blk.get("t") else {})} for blk in chosen]
    if blocks and len(blocks) == 1:
        blk = blocks[0]
        return [{"bbox": [float(v) for v in blk["b"]], "kind": blk.get("k", "text")}]
    if passage.get("bbox"):
        return [{"bbox": [float(v) for v in passage["bbox"]], "kind": passage.get("kind", "text"),
                 "approximate": passage["origin"] == "ocr"}]
    return []


def _excerpt(passage: dict, claim: str) -> str:
    text = passage.get("quotation") or passage["text"]
    if len(text) <= SOURCE_EXCERPT_CHARS:
        return text
    # Centre the excerpt on the best matching block when there is one.
    hl_words = set(tokens(claim))
    best, best_score = 0, -1
    for blk in passage.get("blocks") or []:
        s = int(blk.get("s", 0))
        score = len(hl_words & set(tokens(passage["text"][s:int(blk.get("e", 0))])))
        if score > best_score:
            best, best_score = s, score
    start = max(0, best - 120)
    return ("…" if start else "") + text[start:start + SOURCE_EXCERPT_CHARS] + "…"


def build_sources(text: str, passages: list[dict]) -> list[dict]:
    claims = _claims_by_source(text)
    cited = set(claims)
    out = []
    for p in passages:
        sid = p["source_id"]
        if sid not in cited and len(out) >= MAX_RETURNED_SOURCES:
            continue
        claim = claims.get(sid, "")
        out.append({
            "source_id": sid,
            "cited": sid in cited,
            "origin": p["origin"],
            "kind": p["kind"],
            "document_id": p["document_id"],
            "filename": p["filename"],
            "page": p["page"],
            "section": p.get("section") or "",
            "excerpt": _excerpt(p, claim),
            "highlights": highlights_for(p, claim or p["text"][:400]),
            "tables": p.get("tables") or [],
            **({"item_id": p["item_id"]} if p.get("item_id") else {}),
            **({"theme_id": p["theme_id"]} if p.get("theme_id") else {}),
            **({"run_model": p["run_model"]} if p.get("run_model") else {}),
        })
    out.sort(key=lambda s: (not s["cited"], int(s["source_id"][1:])))
    return out


# ── entry point ──────────────────────────────────────────────────────────────

def answer(*, model_id: str, question: str, document_ids: list[str], source: str, depth: str,
           history: list[dict], load_chunks, document_names: dict | None = None,
           extraction_model: str = "", progress=None) -> dict:
    """Answer one question across the selected documents. Returns the turn's answer dict."""
    t0 = time.perf_counter()
    usage: dict = {}
    document_names = document_names or {}
    say = progress or (lambda _msg: None)

    say("Understanding the question")
    understood = understand(question, history, usage)
    search_q = understood["standalone"]

    passages: list[dict] = []
    not_indexed, no_extraction, runs_used = [], [], {}
    if source in ("ocr", "both"):
        say(f"Reading the OCR of {len(document_ids)} documents")
        chunks = load_chunks(document_ids)
        found = {c["document_id"] for c in chunks}
        not_indexed = [d for d in document_ids if d not in found]
        passages += ocr_passages(chunks)
        for c in chunks:
            document_names.setdefault(c["document_id"], c.get("filename") or c["document_id"])
    if source in ("extracted", "both"):
        say(f"Loading extracted data of {len(document_ids)} documents")

        def load(doc_id):
            try:
                return doc_id, latest_extraction(doc_id, extraction_model)
            except Exception as exc:
                _LOG.warning("Extraction lookup failed for %s: %s", doc_id, exc)
                return doc_id, None
        with ThreadPoolExecutor(max_workers=12) as pool:
            for doc_id, run in pool.map(load, document_ids):
                if not run:
                    no_extraction.append(doc_id)
                    continue
                runs_used[doc_id] = {"model_id": run.get("model_id"), "job_id": run.get("job_id"),
                                     "completed_at": run.get("completed_at")}
                passages += extracted_passages(doc_id, document_names.get(doc_id) or doc_id, run)

    say(f"Searching {len(passages)} passages")
    ranked = rank(passages, search_q, understood["keywords"])
    matched_docs = {p["document_id"] for s, p in ranked if s > 0}
    base = {
        "mode": "corpus", "source": source, "depth": depth, "model_id": model_id,
        "display_name": bedrock_model.display_name(model_id),
        "standalone_question": search_q, "keywords": understood["keywords"],
        "documents_selected": len(document_ids), "documents_matched": len(matched_docs),
        "passages_searched": len(passages), "not_indexed": not_indexed, "no_extraction": no_extraction,
        "extraction_runs": runs_used,
    }
    if not matched_docs:
        return {**base, "text": ("None of the selected documents contain words related to this question. "
                                 "Try other words, a different spelling, or another source."),
                "sources": [], "documents_cited": [], "usage": usage,
                "performance": {"seconds": round(time.perf_counter() - t0, 1)}}

    if depth == "thorough":
        groups = pick_thorough(ranked)
        chosen = [p for g in groups for p in g]
    else:
        chosen = pick_focused(ranked)
        groups = None
    for i, p in enumerate(chosen, start=1):
        p["source_id"] = f"S{i}"

    if depth == "thorough":
        say(f"Reading {len(groups)} matching documents")
        text, batches = answer_thorough(model_id, search_q, groups, history, usage, say)
        base["batches"] = batches
        if not text:
            text = "The matching passages did not contain an answer to this question."
    else:
        say(f"Writing the answer from {len(chosen)} passages in {len({p['document_id'] for p in chosen})} documents")
        text = answer_focused(model_id, question if not history else search_q, chosen, history, usage)

    valid = {p["source_id"] for p in chosen}
    text = _normalise_markers(text, valid)
    sources = build_sources(text, chosen)
    cited_docs = list(dict.fromkeys(s["document_id"] for s in sources if s["cited"]))
    return {
        **base,
        "text": text,
        "sources": sources,
        "documents_read": len({p["document_id"] for p in chosen}),
        "documents_cited": cited_docs,
        "usage": usage,
        "performance": {"seconds": round(time.perf_counter() - t0, 1)},
    }
