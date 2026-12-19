// Turn saved or live chat answers into one shape the UI renders.
//
// Multi-document ("corpus") answers already carry `sources` with highlights.
// Per-document summaries (older mode) carry `document_summaries[].citations` with
// src1.. ids that are local to each document; they are mapped to the same shape.

const MARKER = /\[((?:S|src)\d+(?:\s*[,;]\s*(?:S|src)\d+)*)\]/gi;

/** Replace [S1, S4] markers with markdown links the renderer turns into chips. */
export function linkMarkers(text, prefix = '') {
  return String(text || '').replace(MARKER, (_m, group) =>
    group.split(/[,;]/).map(s => s.trim()).filter(Boolean)
      .map(id => `[${id.replace(/^(S|src)/i, '')}](cite:${prefix}${id.toUpperCase()})`).join(''));
}

function legacyCitation(c, docId, filename) {
  return {
    source_id: String(c.source_id || '').toUpperCase(),
    cited: true,
    origin: 'ocr',
    kind: c.content_type || 'text',
    document_id: c.document_id || docId,
    filename: c.filename || filename,
    page: Number(c.page || c.page_start) || 1,
    excerpt: c.text || '',
    highlights: Array.isArray(c.bbox) && c.bbox.length === 4 ? [{ bbox: c.bbox.map(Number), kind: 'text', approximate: true }] : [],
  };
}

/** Normalise one answer object (as saved in a turn or returned by a job). */
export function normaliseAnswer(answer, mode) {
  if (!answer) return null;
  if (answer.mode === 'corpus' || mode === 'corpus' || Array.isArray(answer.sources) && answer.sources.length) {
    return { kind: 'corpus', ...answer, sources: (answer.sources || []).map(s => ({ ...s, page: Number(s.page) || 1 })) };
  }
  const parts = (answer.document_summaries || []).map((d, i) => ({
    document_id: d.document_id,
    filename: d.filename || d.document_id,
    text: d.text || '',
    error: d.error,
    prefix: `d${i}-`,
    sources: (d.citations || []).map(c => legacyCitation(c, d.document_id, d.filename)),
  }));
  return { kind: 'per-document', model_id: answer.model_id, display_name: answer.display_name, parts, mode, error: answer.error };
}

export function turnsFromHistory(data) {
  return (data.turns || []).map((t, i) => ({
    id: `h${i}`,
    question: t.question,
    mode: t.mode || 'chat',
    status: 'done',
    answer: normaliseAnswer((t.answers || [])[0], t.mode),
  }));
}

/** All sources of an answer, flattened, with a key that is unique across parts. */
export function answerSources(answer) {
  if (!answer) return [];
  if (answer.kind === 'corpus') return answer.sources.map(s => ({ ...s, key: s.source_id }));
  return answer.parts.flatMap(p => p.sources.map(s => ({ ...s, key: `${p.prefix}${s.source_id}` })));
}

export const KIND_LABEL = {
  text: 'Paragraph', line: 'Text', title: 'Title', section_header: 'Heading', list: 'List',
  table: 'Table', mixed: 'Text and table', figure: 'Figure text', key_value: 'Form field',
  evidence: 'Extracted evidence', event: 'Extracted event', relationship: 'Relationship',
  governance: 'Governance entry', theme: 'Theme summary', overview: 'Document overview', entities: 'Named people and places',
};

export function shortName(name) {
  return String(name || '').replace(/\.(pdf|png|jpe?g|tiff?)$/i, '');
}

export function timeAgo(seconds) {
  const t = Number(seconds) * 1000;
  if (!t) return '';
  const diff = Date.now() - t;
  if (diff < 60e3) return 'just now';
  if (diff < 3600e3) return `${Math.round(diff / 60e3)} min ago`;
  if (diff < 86400e3) return `${Math.round(diff / 3600e3)} h ago`;
  return new Date(t).toLocaleDateString(undefined, { day: 'numeric', month: 'short' });
}
