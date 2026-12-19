import React, { useEffect, useMemo, useState } from 'react';
import Icon, { IconButton } from './Icon';
import DocViewer from './DocViewer';
import { KIND_LABEL, shortName } from '../lib/answers';

/**
 * Right-hand panel: the cited page with its boxes, the cited text, and every
 * source of the answer grouped by document so the reader can step through them.
 */
export default function SourcePanel({ sources, activeKey, onSelect, onClose, expanded, onToggleExpand }) {
  const cited = useMemo(() => sources.filter(s => s.cited !== false), [sources]);
  const list = cited.length ? cited : sources;
  const active = sources.find(s => s.key === activeKey) || list[0];
  const [page, setPage] = useState(active?.page || 1);
  const [showList, setShowList] = useState(false);

  useEffect(() => { if (active) setPage(active.page); }, [active?.key]); // eslint-disable-line react-hooks/exhaustive-deps

  const groups = useMemo(() => {
    const byDoc = new Map();
    list.forEach(s => {
      if (!byDoc.has(s.document_id)) byDoc.set(s.document_id, { filename: s.filename, items: [] });
      byDoc.get(s.document_id).items.push(s);
    });
    return [...byDoc.values()];
  }, [list]);

  if (!active) return null;
  const index = list.findIndex(s => s.key === active.key);
  const step = dir => onSelect(list[(index + dir + list.length) % list.length].key);
  const onCitedPage = page === active.page;

  return (
    <aside className={`source-panel${expanded ? ' is-expanded' : ''}`} aria-label="Source viewer">
      <header className="sp-head">
        <div className="sp-title">
          <small>Source {index + 1} of {list.length}</small>
          <strong title={active.filename}>{shortName(active.filename)}</strong>
        </div>
        <IconButton icon="chevLeft" label="Previous source" onClick={() => step(-1)} disabled={list.length < 2} />
        <IconButton icon="chevRight" label="Next source" onClick={() => step(1)} disabled={list.length < 2} />
        <IconButton icon="list" label="All sources" active={showList} onClick={() => setShowList(v => !v)} />
        <IconButton icon={expanded ? 'minimize' : 'maximize'} label={expanded ? 'Smaller' : 'Larger'} onClick={onToggleExpand} />
        <IconButton icon="close" label="Close" onClick={onClose} />
      </header>

      {showList && (
        <div className="sp-list">
          {groups.map(g => (
            <div key={g.filename} className="sp-group">
              <div className="sp-group-name"><Icon name="file" size={13} /> {shortName(g.filename)}</div>
              <div className="sp-chips">
                {g.items.map(s => (
                  <button key={s.key} type="button" className={`src-chip${s.key === active.key ? ' is-active' : ''}`}
                    onClick={() => { onSelect(s.key); setShowList(false); }}>
                    <b>{s.source_id.replace(/^(S|SRC)/, '')}</b> p. {s.page}
                    <span>{KIND_LABEL[s.kind] || s.kind}</span>
                  </button>
                ))}
              </div>
            </div>
          ))}
        </div>
      )}

      <div className="sp-cite">
        <div className="sp-meta">
          <span className={`pill origin-${active.origin}`}>{active.origin === 'extracted' ? 'Extracted data' : 'OCR'}</span>
          <span className="pill">{KIND_LABEL[active.kind] || active.kind}</span>
          <span className="pill">Page {active.page}</span>
          {active.section && <span className="pill subtle" title={active.section}>{active.section}</span>}
          {!onCitedPage && (
            <button type="button" className="link-btn" onClick={() => setPage(active.page)}>Back to cited page</button>
          )}
        </div>
        {active.excerpt && <blockquote className="sp-excerpt">{active.excerpt}</blockquote>}
        {!active.highlights?.length && (
          <p className="sp-hint"><Icon name="info" size={13} /> No position was recorded for this item, so the whole page is shown.</p>
        )}
      </div>

      <DocViewer
        documentId={active.document_id}
        filename={active.filename}
        page={page}
        onPageChange={setPage}
        highlights={onCitedPage ? active.highlights || [] : []}
        focusKey={active.key}
      />
    </aside>
  );
}
