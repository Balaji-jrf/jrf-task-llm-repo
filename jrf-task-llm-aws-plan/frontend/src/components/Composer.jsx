import React, { useEffect, useRef, useState } from 'react';
import Icon from './Icon';

const SOURCES = [
  ['ocr', 'Full OCR', 'Every page: paragraphs, headings and table rows'],
  ['extracted', 'Extracted data', 'Evidence, events, relationships and theme summaries from the latest extraction run'],
  ['both', 'Both', 'OCR text and extracted data together'],
];
const DEPTHS = [
  ['focused', 'Focused', 'The best passages across all documents. Fast; good for specific questions.'],
  ['thorough', 'Thorough', 'Reads every document that matches, in batches, then writes one answer. Use for "what do all of these say about…".'],
];
const SUMMARIES = [
  ['summarize_doc', 'Summary of each document'],
  ['summarize_chapter', 'Chapter by chapter'],
];

export default function Composer({
  busy, onAsk, onSummarise, settings, onSettings, models, selectedCount, selectedLabel, onPickDocuments, compact,
}) {
  const [text, setText] = useState('');
  const [menu, setMenu] = useState(false);
  const [range, setRange] = useState('');
  const ref = useRef(null);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(220, el.scrollHeight)}px`;
  }, [text]);

  const send = () => {
    const q = text.trim();
    if (!q || busy || !selectedCount) return;
    onAsk(q);
    setText('');
  };
  const set = patch => onSettings({ ...settings, ...patch });

  return (
    <div className={`composer${compact ? ' is-compact' : ''}`}>
      <div className="scope-row">
        <button type="button" className={`scope-btn${selectedCount ? '' : ' is-empty'}`} onClick={onPickDocuments}>
          <Icon name="docs" size={15} />
          <span>{selectedCount ? selectedLabel : 'Choose documents'}</span>
          <Icon name="chevDown" size={14} />
        </button>
        <div className="segmented small" role="radiogroup" aria-label="Answer from">
          {SOURCES.map(([value, label, hint]) => (
            <button key={value} type="button" title={hint} className={settings.source === value ? 'is-active' : ''}
              onClick={() => set({ source: value })} role="radio" aria-checked={settings.source === value}>{label}</button>
          ))}
        </div>
        <div className="segmented small" role="radiogroup" aria-label="Depth">
          {DEPTHS.map(([value, label, hint]) => (
            <button key={value} type="button" title={hint} className={settings.depth === value ? 'is-active' : ''}
              onClick={() => set({ depth: value })} role="radio" aria-checked={settings.depth === value}>{label}</button>
          ))}
        </div>
      </div>

      <div className="input-shell">
        <textarea
          ref={ref}
          rows={1}
          value={text}
          onChange={e => setText(e.target.value)}
          onKeyDown={e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); } }}
          placeholder={selectedCount ? `Ask across ${selectedCount} document${selectedCount > 1 ? 's' : ''}…` : 'Choose documents to start'}
          aria-label="Question"
        />
        <div className="input-actions">
          <select className="model-select" value={settings.modelId} onChange={e => set({ modelId: e.target.value })} aria-label="Model" title="Model that writes the answer">
            {models.map(m => <option key={m.model_id} value={m.model_id}>{m.display_name}</option>)}
          </select>
          <div className="menu-wrap">
            <button type="button" className="btn-quiet" disabled={busy || !selectedCount || selectedCount > 5}
              title={selectedCount > 5 ? 'Summaries run per document: choose 5 or fewer' : 'Summarise each selected document separately'}
              onClick={() => setMenu(m => !m)}>
              <Icon name="book" size={14} /> Summarise
            </button>
            {menu && (
              <div className="menu">
                {SUMMARIES.filter(([mode]) => mode !== 'summarize_page').map(([mode, label]) => (
                  <button key={mode} type="button" onClick={() => { setMenu(false); onSummarise(mode); }}>{label}</button>
                ))}
                <form className="menu-range" onSubmit={e => {
                  e.preventDefault();
                  if (/^\s*\d+\s*(-\s*\d+\s*)?$/.test(range)) { setMenu(false); onSummarise('summarize_page', range.trim()); }
                }}>
                  <input value={range} onChange={e => setRange(e.target.value)} placeholder="Pages, e.g. 5-20" aria-label="Page range" />
                  <button type="submit" className="btn-quiet">Go</button>
                </form>
              </div>
            )}
          </div>
          <button type="button" className="send-btn" onClick={send} disabled={busy || !text.trim() || !selectedCount} aria-label="Ask">
            {busy ? <span className="spinner light" /> : <Icon name="send" size={16} />}
          </button>
        </div>
      </div>
    </div>
  );
}
