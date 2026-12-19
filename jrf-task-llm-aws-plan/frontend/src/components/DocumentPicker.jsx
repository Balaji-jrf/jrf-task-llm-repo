import React, { useEffect, useMemo, useState } from 'react';
import Icon, { IconButton } from './Icon';
import { shortName } from '../lib/answers';

export const MAX_DOCUMENTS = 200;
const UNTAGGED = '__none__';

/**
 * Choose which documents the questions run across: search, filter by tag,
 * select all that match, and see which are ready for OCR search or have
 * extracted data.
 */
export default function DocumentPicker({ documents, tags, selected, onChange, onClose, status, extraction, loading }) {
  const [query, setQuery] = useState('');
  const [tag, setTag] = useState('all');
  const [show, setShow] = useState('all'); // all | selected
  const [draft, setDraft] = useState(() => new Set(selected));

  useEffect(() => {
    const onKey = e => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  const tagOptions = useMemo(() => {
    const used = new Set(documents.map(d => d.doc_tag).filter(Boolean));
    return [...new Set([...(tags || []), ...used])];
  }, [documents, tags]);

  const visible = useMemo(() => {
    const q = query.trim().toLowerCase();
    return documents.filter(d => {
      if (show === 'selected' && !draft.has(d.document_id)) return false;
      if (tag === UNTAGGED ? d.doc_tag : tag !== 'all' && d.doc_tag !== tag) return false;
      return !q || `${d.doc_name || ''} ${d.filename || ''}`.toLowerCase().includes(q);
    });
  }, [documents, query, tag, show, draft]);

  const toggle = id => setDraft(prev => {
    const next = new Set(prev);
    if (next.has(id)) next.delete(id); else if (next.size < MAX_DOCUMENTS) next.add(id);
    return next;
  });
  const allVisibleSelected = visible.length > 0 && visible.every(d => draft.has(d.document_id));
  const selectVisible = () => setDraft(prev => {
    const next = new Set(prev);
    if (allVisibleSelected) visible.forEach(d => next.delete(d.document_id));
    else for (const d of visible) { if (next.size >= MAX_DOCUMENTS) break; next.add(d.document_id); }
    return next;
  });
  const pages = documents.filter(d => draft.has(d.document_id)).reduce((n, d) => n + (Number(d.total_pages) || 0), 0);

  return (
    <div className="modal-scrim" onMouseDown={e => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="modal picker" role="dialog" aria-modal="true" aria-label="Choose documents">
        <header className="modal-head">
          <div>
            <h2>Documents to ask across</h2>
            <p>Pick 1 to {MAX_DOCUMENTS}. Answers search every page, table and extracted item of the ones you pick.</p>
          </div>
          <IconButton icon="close" label="Close" onClick={onClose} />
        </header>

        <div className="picker-tools">
          <label className="search-field grow">
            <Icon name="search" size={14} />
            <input autoFocus value={query} onChange={e => setQuery(e.target.value)} placeholder="Search by name" />
          </label>
          <div className="segmented small">
            <button type="button" className={show === 'all' ? 'is-active' : ''} onClick={() => setShow('all')}>All</button>
            <button type="button" className={show === 'selected' ? 'is-active' : ''} onClick={() => setShow('selected')}>Selected ({draft.size})</button>
          </div>
        </div>
        <div className="tag-row">
          {[['all', 'All tags'], ...tagOptions.map(t => [t, t]), [UNTAGGED, 'No tag']].map(([value, label]) => (
            <button key={value} type="button" className={`tag-chip${tag === value ? ' is-active' : ''}`} onClick={() => setTag(value)}>{label}</button>
          ))}
        </div>

        <div className="picker-bar">
          <label className="check">
            <input type="checkbox" checked={allVisibleSelected} onChange={selectVisible} disabled={!visible.length} />
            <span>{allVisibleSelected ? 'Unselect' : 'Select'} the {visible.length} shown</span>
          </label>
          <span className="spacer" />
          {draft.size > 0 && <button type="button" className="link-btn" onClick={() => setDraft(new Set())}>Clear selection</button>}
        </div>

        <div className="picker-list" role="listbox" aria-multiselectable="true">
          {loading && <div className="empty-note"><span className="spinner" /> Loading documents…</div>}
          {!loading && !visible.length && <div className="empty-note">No documents match. Upload and digitise documents in the main app first.</div>}
          {visible.map(d => {
            const on = draft.has(d.document_id);
            const st = status[d.document_id];
            const ex = extraction[d.document_id];
            return (
              <label key={d.document_id} className={`doc-row${on ? ' is-on' : ''}`} role="option" aria-selected={on}>
                <input type="checkbox" checked={on} onChange={() => toggle(d.document_id)} />
                <Icon name="file" size={16} className="doc-row-icon" />
                <span className="doc-row-main">
                  <strong title={d.doc_name || d.filename}>{shortName(d.doc_name || d.filename)}</strong>
                  <small>{[d.doc_tag, d.total_pages ? `${d.total_pages} pages` : '', d.table_count ? `${d.table_count} table${d.table_count > 1 ? 's' : ''}` : ''].filter(Boolean).join(' · ')}</small>
                </span>
                <span className="doc-row-badges">
                  {st?.indexed && st.current
                    ? <span className="badge ok" title={`${st.chunks} passages`}>Search ready</span>
                    : st ? <span className="badge" title="Prepared automatically the first time you ask">Not prepared</span> : null}
                  {ex && (ex.runs
                    ? <span className="badge blue" title={`Latest run: ${ex.latest_model || ''}`}>{ex.runs} extraction{ex.runs > 1 ? 's' : ''}</span>
                    : <span className="badge muted-badge">No extraction</span>)}
                </span>
              </label>
            );
          })}
        </div>

        <footer className="modal-foot">
          <span className="muted">{draft.size} selected{pages ? ` · ${pages.toLocaleString()} pages` : ''}{draft.size >= MAX_DOCUMENTS ? ` · limit is ${MAX_DOCUMENTS}` : ''}</span>
          <span className="spacer" />
          <button type="button" className="btn-quiet" onClick={onClose}>Cancel</button>
          <button type="button" className="btn-primary" disabled={!draft.size} onClick={() => { onChange([...draft]); onClose(); }}>
            Use {draft.size || ''} document{draft.size === 1 ? '' : 's'}
          </button>
        </footer>
      </div>
    </div>
  );
}
