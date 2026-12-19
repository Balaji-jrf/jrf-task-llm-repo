import React, { useMemo, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import Icon from './Icon';
import { KIND_LABEL, linkMarkers, shortName } from '../lib/answers';

const SOURCE_LABEL = { ocr: 'Full OCR', extracted: 'Extracted data', both: 'OCR and extracted data' };

/** Markdown with [S#] markers turned into chips that open the cited page. */
function AnswerText({ text, prefix = '', sources, activeKey, onCite }) {
  const byKey = useMemo(() => Object.fromEntries(sources.map(s => [s.key, s])), [sources]);
  return (
    <div className="answer-md">
      <ReactMarkdown
        urlTransform={url => url}
        components={{
          a: ({ href, children }) => {
            if (href?.startsWith('cite:')) {
              const key = href.slice(5);
              const src = byKey[key];
              return (
                <button type="button" className={`cite${key === activeKey ? ' is-active' : ''}`}
                  title={src ? `${shortName(src.filename)}, page ${src.page}` : 'Source'}
                  onClick={() => src && onCite(key)} disabled={!src}>
                  {children}
                </button>
              );
            }
            return <a href={href} target="_blank" rel="noreferrer">{children}</a>;
          },
        }}
      >
        {linkMarkers(text, prefix)}
      </ReactMarkdown>
    </div>
  );
}

/** Cited sources under an answer, grouped by document. */
function SourceStrip({ sources, activeKey, onCite }) {
  const groups = useMemo(() => {
    const m = new Map();
    sources.filter(s => s.cited !== false).forEach(s => {
      if (!m.has(s.document_id)) m.set(s.document_id, { filename: s.filename, items: [] });
      m.get(s.document_id).items.push(s);
    });
    return [...m.values()];
  }, [sources]);
  const [open, setOpen] = useState(groups.length <= 4);
  if (!groups.length) return null;
  return (
    <div className="source-strip">
      <button type="button" className="strip-head" onClick={() => setOpen(o => !o)}>
        <Icon name="docs" size={14} />
        <span>{sources.filter(s => s.cited !== false).length} sources from {groups.length} document{groups.length > 1 ? 's' : ''}</span>
        <Icon name="chevDown" size={14} className={`chev${open ? ' is-open' : ''}`} />
      </button>
      {open && groups.map(g => (
        <div key={g.filename} className="strip-doc">
          <span className="strip-doc-name" title={g.filename}>{shortName(g.filename)}</span>
          <span className="strip-chips">
            {g.items.map(s => (
              <button key={s.key} type="button" className={`src-chip${s.key === activeKey ? ' is-active' : ''}`} onClick={() => onCite(s.key)}>
                <b>{s.source_id.replace(/^(S|SRC)/, '')}</b> p. {s.page}<span>{KIND_LABEL[s.kind] || s.kind}</span>
              </button>
            ))}
          </span>
        </div>
      ))}
    </div>
  );
}

function AnswerMeta({ answer }) {
  const [open, setOpen] = useState(false);
  const notes = [];
  if (answer.not_indexed?.length) notes.push(`${answer.not_indexed.length} document${answer.not_indexed.length > 1 ? 's were' : ' was'} not prepared for search and left out.`);
  if (answer.no_extraction?.length) notes.push(`${answer.no_extraction.length} document${answer.no_extraction.length > 1 ? 's have' : ' has'} no extraction run yet, so ${answer.no_extraction.length > 1 ? 'they were' : 'it was'} left out of the extracted data.`);
  const seconds = answer.performance?.seconds;
  return (
    <div className="answer-meta">
      <span>{answer.display_name}</span>
      <span>{SOURCE_LABEL[answer.source] || 'OCR'}</span>
      <span>{answer.depth === 'thorough' ? 'Thorough' : 'Focused'}</span>
      <span>{answer.documents_cited?.length || 0} of {answer.documents_selected} documents cited</span>
      {seconds ? <span>{seconds}s</span> : null}
      <button type="button" className="link-btn" onClick={() => setOpen(o => !o)}>{open ? 'Hide details' : 'How this was found'}</button>
      {notes.map(n => <p key={n} className="answer-warn"><Icon name="info" size={13} /> {n}</p>)}
      {open && (
        <div className="answer-details">
          {answer.standalone_question && <p><b>Searched for:</b> {answer.standalone_question}</p>}
          {answer.keywords?.length > 0 && <p><b>Also searched:</b> {answer.keywords.join(', ')}</p>}
          <p><b>Searched</b> {Number(answer.passages_searched || 0).toLocaleString()} passages in {answer.documents_selected} documents.
            {' '}{answer.documents_matched} had matching words; {answer.documents_read} {answer.depth === 'thorough' ? `were read in ${answer.batches || 1} batches` : 'gave the passages used'}.</p>
          {answer.extraction_runs && Object.keys(answer.extraction_runs).length > 0 && (
            <p><b>Extraction runs used:</b> latest run of each document ({[...new Set(Object.values(answer.extraction_runs).map(r => r.model_id))].join(', ')}).</p>
          )}
          {answer.usage?.input_tokens ? <p><b>Tokens:</b> {answer.usage.input_tokens.toLocaleString()} in, {answer.usage.output_tokens.toLocaleString()} out.</p> : null}
        </div>
      )}
    </div>
  );
}

function Turn({ turn, activeKey, onCite, onRetry }) {
  const { answer } = turn;
  return (
    <article className="turn">
      <div className="q-bubble">{turn.question}</div>
      <div className="a-block">
        <div className="a-avatar"><Icon name="sparkle" size={15} /></div>
        <div className="a-body">
          {turn.status === 'pending' && (
            <div className="thinking"><span className="spinner" /> {turn.stage || 'Working'}…</div>
          )}
          {turn.status === 'error' && (
            <div className="a-error">
              <p>{turn.error}</p>
              <button type="button" className="btn-quiet" onClick={() => onRetry(turn)}>Try again</button>
            </div>
          )}
          {turn.status === 'done' && answer?.kind === 'corpus' && (
            <>
              <AnswerText text={answer.text} sources={answer.sources.map(s => ({ ...s, key: `${turn.id}:${s.source_id}` }))}
                prefix={`${turn.id}:`} activeKey={activeKey} onCite={k => onCite(turn, k)} />
              <SourceStrip sources={answer.sources.map(s => ({ ...s, key: `${turn.id}:${s.source_id}` }))} activeKey={activeKey} onCite={k => onCite(turn, k)} />
              <AnswerMeta answer={answer} />
            </>
          )}
          {turn.status === 'done' && answer?.kind === 'per-document' && (
            <div className="per-doc">
              {answer.parts.map(p => {
                const srcs = p.sources.map(s => ({ ...s, key: `${turn.id}:${p.prefix}${s.source_id}` }));
                return (
                  <section key={p.prefix} className="per-doc-card">
                    <h4><Icon name="file" size={14} /> {shortName(p.filename)}</h4>
                    {p.error ? <p className="a-error">{p.error}</p> : (
                      <AnswerText text={p.text} prefix={`${turn.id}:${p.prefix}`} sources={srcs} activeKey={activeKey} onCite={k => onCite(turn, k)} />
                    )}
                  </section>
                );
              })}
              <div className="answer-meta"><span>{answer.display_name}</span><span>One summary per document</span></div>
            </div>
          )}
        </div>
      </div>
    </article>
  );
}

export default function Conversation({ turns, activeKey, onCite, onRetry, endRef }) {
  return (
    <div className="conversation">
      {turns.map(t => <Turn key={t.id} turn={t} activeKey={activeKey} onCite={onCite} onRetry={onRetry} />)}
      <div ref={endRef} />
    </div>
  );
}
