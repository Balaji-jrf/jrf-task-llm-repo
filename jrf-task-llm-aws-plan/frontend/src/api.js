// API client: the LLM chat API (index, chat, history) and the OCR API (documents, files).
const DEFAULT_API = 'https://o0dqnexpsg.execute-api.ap-southeast-2.amazonaws.com/prod';
const LLM_API = (import.meta.env.VITE_LLM_API_URL || DEFAULT_API).replace(/\/$/, '');
const OCR_API = (import.meta.env.VITE_OCR_API_URL || DEFAULT_API).replace(/\/$/, '');

// Token handed over by the main app when this runs as its Research Assistant tab.
let embeddedToken = null;
export function setEmbeddedToken(token) { embeddedToken = token || null; }

async function request(url, { method = 'GET', body, auth = false } = {}) {
  const headers = {};
  if (body) headers['content-type'] = 'application/json';
  if (auth && embeddedToken) headers.Authorization = `Bearer ${embeddedToken}`;
  const resp = await fetch(url, { method, headers, body: body ? JSON.stringify(body) : undefined });
  let data = {};
  try { data = await resp.json(); } catch { /* empty body */ }
  if (!resp.ok) throw new Error(data.error || data.detail || `Request failed (${resp.status})`);
  return data;
}

export const api = {
  models: () => request(`${LLM_API}/api/llm/models`).then(d => d.models || []),
  chats: () => request(`${LLM_API}/api/llm/chats`).then(d => d.chats || []),
  chat: chatId => request(`${LLM_API}/api/llm/chats/${encodeURIComponent(chatId)}`),

  indexStatus: (documentIds, includeExtraction = false) =>
    request(`${LLM_API}/api/llm/documents/index`, {
      method: 'POST', body: { action: 'status', document_ids: documentIds, include_extraction: includeExtraction },
    }),
  startIndex: documentIds =>
    request(`${LLM_API}/api/llm/documents/index`, { method: 'POST', body: { document_ids: documentIds } }),
  indexJob: jobId => request(`${LLM_API}/api/llm/documents/index/${encodeURIComponent(jobId)}`),

  ask: payload => request(`${LLM_API}/api/llm/chat`, { method: 'POST', body: payload }),
  chatJob: jobId => request(`${LLM_API}/api/llm/chat-jobs/${encodeURIComponent(jobId)}`),

  documents: () => request(`${OCR_API}/documents`, { auth: true }).then(d => d.documents || []),
  documentFile: documentId => request(`${OCR_API}/document/${encodeURIComponent(documentId)}?lite=1`, { auth: true }),
  documentTags: () => request(`${OCR_API}/api/database/taxonomy`, { auth: true })
    .then(d => d?.settings?.document_tags).catch(() => null),
};

export const sleep = ms => new Promise(r => setTimeout(r, ms));

/** Poll a job until it leaves "running". onTick gets every poll result. */
export async function waitFor(poll, { onTick, intervalMs = 2500, timeoutMs = 15 * 60 * 1000, signal } = {}) {
  const started = Date.now();
  for (;;) {
    if (signal?.aborted) throw new Error('Stopped');
    let job;
    try {
      job = await poll();
    } catch (err) {
      // A dropped request is not a failed job: keep polling for a while.
      if (Date.now() - started > timeoutMs) throw err;
      await sleep(intervalMs * 2);
      continue;
    }
    onTick?.(job);
    if (job.status && job.status !== 'running') {
      if (job.status === 'failed' && job.error) throw new Error(job.error);
      return job;
    }
    if (Date.now() - started > timeoutMs) throw new Error('This is taking too long. Check History in a minute.');
    await sleep(intervalMs);
  }
}

// Presigned file URLs expire, so cache them briefly.
const fileCache = new Map();
export async function fileUrl(documentId) {
  const hit = fileCache.get(documentId);
  if (hit && Date.now() - hit.at < 8 * 60 * 1000) return hit.data;
  const data = await api.documentFile(documentId);
  if (!data.s3_presigned_url) throw new Error('No source file is available for this document.');
  const out = { url: data.s3_presigned_url, filename: data.filename || data.doc_name || '', pages: Number(data.total_pages) || 0 };
  fileCache.set(documentId, { data: out, at: Date.now() });
  return out;
}
