import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import './App.css';
import { api, waitFor } from './api';
import Icon, { IconButton } from './components/Icon';
import Composer from './components/Composer';
import Conversation from './components/Conversation';
import DocumentPicker from './components/DocumentPicker';
import SourcePanel from './components/SourcePanel';
import { isEmbedded, useEmbeddedSession } from './lib/embed';
import { normaliseAnswer, shortName, timeAgo, turnsFromHistory } from './lib/answers';

const DEFAULT_TAGS = ['Historical Document', 'Policy Document', 'Archival Record'];
const SETTINGS_KEY = 'jrf-task-llm.settings';
const SELECTION_KEY = 'jrf-task-llm.selection';
const EXAMPLES = [
  'What do these documents say about famine relief, and how did it change over the years?',
  'Compare the irrigation works reported in each document, with the figures from the tables.',
  'Which officers and institutions are named in connection with forests?',
  'List every railway or road project mentioned, with the year and district.',
];

function load(key, fallback) {
  try { return { ...fallback, ...JSON.parse(localStorage.getItem(key) || '{}') }; } catch { return fallback; }
}
let turnSeq = 0;

export default function App() {
  const session = useEmbeddedSession();
  const [documents, setDocuments] = useState([]);
  const [docsLoading, setDocsLoading] = useState(true);
  const [docsError, setDocsError] = useState('');
  const [tags, setTags] = useState(DEFAULT_TAGS);
  const [models, setModels] = useState([]);
  const [selected, setSelected] = useState(() => {
    try { return JSON.parse(localStorage.getItem(SELECTION_KEY) || '[]'); } catch { return []; }
  });
  const [settings, setSettings] = useState(() => load(SETTINGS_KEY, { source: 'ocr', depth: 'focused', modelId: 'amazon.nova-pro-v1:0' }));
  const [chats, setChats] = useState([]);
  const [chatSearch, setChatSearch] = useState('');
  const [chatId, setChatId] = useState('');
  const [turns, setTurns] = useState([]);
  const [busy, setBusy] = useState(false);
  const [picker, setPicker] = useState(false);
  const [status, setStatus] = useState({});
  const [extraction, setExtraction] = useState({});
  const [viewer, setViewer] = useState(null); // { turnId, key }
  const [viewerWide, setViewerWide] = useState(false);
  const [sidebar, setSidebar] = useState(() => window.innerWidth > 900);
  const endRef = useRef(null);

  // ── data ───────────────────────────────────────────────────────────────────
  const loadDocuments = useCallback(() => {
    setDocsLoading(true);
    api.documents()
      .then(list => {
        const done = list.filter(d => !d.status || d.status === 'completed');
        setDocuments(done);
        const ids = new Set(done.map(d => d.document_id));
        setSelected(prev => prev.filter(id => ids.has(id)));
        setDocsError('');
      })
      .catch(e => setDocsError(e.message))
      .finally(() => setDocsLoading(false));
  }, []);
  const loadChats = useCallback(() => { api.chats().then(setChats).catch(() => {}); }, []);

  useEffect(() => {
    loadDocuments();
    loadChats();
    api.models().then(list => {
      setModels(list);
      setSettings(s => (list.some(m => m.model_id === s.modelId) ? s : { ...s, modelId: list[0]?.model_id || s.modelId }));
    }).catch(() => {});
    api.documentTags().then(t => { if (Array.isArray(t) && t.length) setTags(t); });
  }, [loadDocuments, loadChats, session?.username]);

  useEffect(() => { localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); }, [settings]);
  useEffect(() => { localStorage.setItem(SELECTION_KEY, JSON.stringify(selected)); }, [selected]);
  useEffect(() => { endRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' }); }, [turns.length, turns[turns.length - 1]?.status]);

  // Readiness badges in the picker, fetched in slices so a big library stays quick.
  const refreshStatus = useCallback(async ids => {
    for (let i = 0; i < ids.length; i += 50) {
      const slice = ids.slice(i, i + 50);
      try {
        const res = await api.indexStatus(slice, true);
        setStatus(prev => ({ ...prev, ...res.documents }));
        if (res.extraction) setExtraction(prev => ({ ...prev, ...res.extraction }));
      } catch { /* badges are optional */ }
    }
  }, []);
  useEffect(() => { if (picker && documents.length) refreshStatus(documents.map(d => d.document_id)); }, [picker, documents, refreshStatus]);

  const docById = useMemo(() => Object.fromEntries(documents.map(d => [d.document_id, d])), [documents]);
  const selectedLabel = useMemo(() => {
    if (!selected.length) return '';
    if (selected.length === 1) return shortName(docById[selected[0]]?.doc_name || docById[selected[0]]?.filename || '1 document');
    if (selected.length === documents.length) return `All ${selected.length} documents`;
    return `${selected.length} documents`;
  }, [selected, docById, documents.length]);

  // ── asking ─────────────────────────────────────────────────────────────────
  const updateTurn = (id, patch) => setTurns(prev => prev.map(t => (t.id === id ? { ...t, ...patch } : t)));

  async function prepare(turnId, ids) {
    updateTurn(turnId, { stage: 'Checking which documents are ready for search' });
    const res = await api.indexStatus(ids);
    setStatus(prev => ({ ...prev, ...res.documents }));
    const todo = ids.filter(id => !(res.documents[id]?.indexed && res.documents[id]?.current));
    if (!todo.length) return;
    updateTurn(turnId, { stage: `Preparing ${todo.length} document${todo.length > 1 ? 's' : ''} for search (first time only)` });
    const job = await api.startIndex(todo);
    const done = await waitFor(() => api.indexJob(job.job_id), {
      intervalMs: 3000,
      onTick: j => updateTurn(turnId, { stage: `Preparing documents for search: ${j.done_count || 0} of ${j.total || todo.length}` }),
    });
    const ok = new Set((done.indexed_documents || []).map(d => d.document_id));
    setStatus(prev => ({ ...prev, ...Object.fromEntries([...ok].map(id => [id, { indexed: true, current: true }])) }));
  }

  async function run(turn) {
    const { id, question, mode, pageRange, ids, opts } = turn;
    setBusy(true);
    try {
      if (mode === 'corpus' ? opts.source !== 'extracted' : true) await prepare(id, ids);
      updateTurn(id, { stage: 'Starting' });
      const payload = mode === 'corpus'
        ? { mode, question, document_ids: ids, model_ids: [opts.modelId], source: opts.source, depth: opts.depth,
            document_names: Object.fromEntries(ids.map(d => [d, docById[d]?.doc_name || docById[d]?.filename || d])) }
        : { mode, question, document_ids: ids, model_ids: [opts.modelId], page_range: pageRange };
      if (chatId) payload.chat_id = chatId;
      const started = await api.ask(payload);
      if (started.chat_id && !chatId) setChatId(started.chat_id);
      const job = await waitFor(() => api.chatJob(started.job_id), {
        intervalMs: 2000,
        onTick: j => j.stage && updateTurn(id, { stage: j.stage }),
      });
      const result = job.result || {};
      if (result.chat_id) setChatId(result.chat_id);
      const answer = normaliseAnswer((result.answers || [])[0], result.mode || mode);
      if (!answer || answer.error && !answer.parts?.some(p => !p.error)) throw new Error(answer?.error || 'No answer came back.');
      updateTurn(id, { status: 'done', answer });
      const firstCited = answer.kind === 'corpus' ? answer.sources.find(s => s.cited) : null;
      if (firstCited && window.innerWidth > 1100) setViewer({ turnId: id, key: `${id}:${firstCited.source_id}` });
      loadChats();
    } catch (err) {
      updateTurn(id, { status: 'error', error: err.message || 'Something went wrong.' });
    } finally {
      setBusy(false);
    }
  }

  function submit(question, mode = 'corpus', pageRange) {
    const turn = {
      id: `t${++turnSeq}`, question, mode, pageRange, status: 'pending', stage: 'Starting',
      ids: [...selected], opts: { ...settings },
    };
    setTurns(prev => [...prev, turn]);
    run(turn);
  }
  const summarise = (mode, pageRange) => {
    const label = { summarize_doc: 'Summarise each document', summarize_chapter: 'Summarise each document chapter by chapter', summarize_page: `Summarise pages ${pageRange}` }[mode];
    submit(label, mode, pageRange);
  };
  const retry = turn => {
    updateTurn(turn.id, { status: 'pending', stage: 'Starting', error: '' });
    run({ ...turn, ids: turn.ids || [...selected], opts: turn.opts || { ...settings } });
  };

  function newChat() {
    setChatId('');
    setTurns([]);
    setViewer(null);
  }
  async function openChat(id) {
    setChatId(id);
    setViewer(null);
    setTurns([{ id: 'loading', question: 'Loading conversation…', status: 'pending', stage: 'Loading' }]);
    try {
      const data = await api.chat(id);
      setTurns(turnsFromHistory(data).map(t => ({ ...t, id: `t${++turnSeq}` })));
      const ids = (data.chat?.document_ids || []).filter(d => docById[d]);
      if (ids.length) setSelected(ids);
    } catch (e) {
      setTurns([{ id: 'err', question: 'Conversation', status: 'error', error: e.message }]);
    }
    if (window.innerWidth < 900) setSidebar(false);
  }

  // ── viewer ─────────────────────────────────────────────────────────────────
  const viewerSources = useMemo(() => {
    if (!viewer) return [];
    const turn = turns.find(t => t.id === viewer.turnId);
    const a = turn?.answer;
    if (!a) return [];
    if (a.kind === 'corpus') return a.sources.map(s => ({ ...s, key: `${turn.id}:${s.source_id}` }));
    return a.parts.flatMap(p => p.sources.map(s => ({ ...s, key: `${turn.id}:${p.prefix}${s.source_id}` })));
  }, [viewer, turns]);

  const visibleChats = chats.filter(c => !chatSearch || String(c.title || '').toLowerCase().includes(chatSearch.toLowerCase()));

  return (
    <div className={`app${sidebar ? '' : ' sidebar-closed'}${viewer ? ' has-viewer' : ''}${viewerWide ? ' viewer-wide' : ''}`}>
      {sidebar && <div className="sidebar-scrim" onClick={() => setSidebar(false)} />}
      {sidebar && (
        <nav className="sidebar" aria-label="Conversations">
          <div className="sidebar-top">
            <div className="brand">
              <span className="brand-mark">R</span>
              <span className="brand-text"><strong>Research Assistant</strong><small>Ask the archive</small></span>
            </div>
            <IconButton icon="sidebar" label="Hide sidebar" onClick={() => setSidebar(false)} />
          </div>
          <button type="button" className="new-btn" onClick={newChat}>
            <span className="new-btn-icon"><Icon name="plus" size={14} /></span> New conversation
          </button>
          <label className="search-field sidebar-search">
            <Icon name="search" size={14} />
            <input value={chatSearch} onChange={e => setChatSearch(e.target.value)} placeholder="Search conversations" />
          </label>
          <div className="chat-nav">
            <div className="nav-head">Recent</div>
            {!visibleChats.length && <div className="sidebar-empty">No conversations yet.</div>}
            {visibleChats.map(c => (
              <button key={c.chat_id} type="button" className={`chat-link${c.chat_id === chatId ? ' is-active' : ''}`} onClick={() => openChat(c.chat_id)}>
                <span className="chat-link-title">{c.title || 'Untitled'}</span>
                <span className="chat-link-meta">
                  {c.mode === 'corpus' ? `${(c.document_ids || []).length} docs` : 'Per document'} · {timeAgo(c.updated_at)}
                </span>
              </button>
            ))}
          </div>
          {session?.username && (
            <div className="sidebar-foot">
              <span className="avatar">{session.username.slice(0, 1).toUpperCase()}</span>
              <div><strong>{session.username}</strong><small>Signed in through ArchiveLens</small></div>
            </div>
          )}
        </nav>
      )}

      <main className="main">
        <header className="topbar">
          {!sidebar && <IconButton icon="sidebar" label="Show sidebar" onClick={() => setSidebar(true)} />}
          <div className="crumbs">
            <strong>{turns[0]?.question && turns[0].id !== 'loading' ? turns[0].question : 'New conversation'}</strong>
          </div>
          <div className="topbar-right">
            <button type="button" className="btn-quiet" onClick={() => setPicker(true)}>
              <Icon name="docs" size={14} /> {selected.length ? `${selected.length} selected` : 'Choose documents'}
            </button>
            {!isEmbedded && <a className="btn-quiet" href={import.meta.env.VITE_NLP_PIPELINE_URL || 'https://breathe-task1.skillrouteai.com'} target="_top">ArchiveLens</a>}
          </div>
        </header>

        <div className="workspace">
          <div className="chat-col">
            {turns.length === 0 ? (
              <div className="hero">
                <span className="hero-mark"><Icon name="sparkle" size={22} /></span>
                <h1>Ask across your archive</h1>
                <p>One answer from many documents at once, with every claim linked to the page, paragraph or table it came from.</p>
                {docsError && <p className="a-error">Could not load documents: {docsError}</p>}
                <div className="hero-scope">
                  {selected.length
                    ? <>Asking across <b>{selectedLabel}</b>. <button type="button" className="link-btn" onClick={() => setPicker(true)}>Change</button></>
                    : documents.length
                      ? <><button type="button" className="btn-primary" onClick={() => setPicker(true)}><Icon name="docs" size={14} /> Choose documents</button>
                        <button type="button" className="btn-quiet" onClick={() => setSelected(documents.slice(0, 200).map(d => d.document_id))}>Use all {Math.min(200, documents.length)}</button></>
                      : docsLoading ? <span className="muted"><span className="spinner" /> Loading documents…</span>
                        : <span className="muted">No digitised documents yet. Upload them in ArchiveLens first.</span>}
                </div>
                {selected.length > 0 && (
                  <div className="examples">
                    {EXAMPLES.map(q => <button key={q} type="button" className="example" onClick={() => submit(q)} disabled={busy}>{q}</button>)}
                  </div>
                )}
              </div>
            ) : (
              <Conversation
                turns={turns}
                activeKey={viewer?.key}
                onCite={(turn, key) => setViewer({ turnId: turn.id, key })}
                onRetry={retry}
                endRef={endRef}
              />
            )}
            <Composer
              busy={busy}
              onAsk={q => submit(q)}
              onSummarise={summarise}
              settings={settings}
              onSettings={setSettings}
              models={models.length ? models : [{ model_id: settings.modelId, display_name: 'Nova Pro' }]}
              selectedCount={selected.length}
              selectedLabel={selectedLabel}
              onPickDocuments={() => setPicker(true)}
              compact={turns.length === 0}
            />
          </div>

          {viewer && viewerSources.length > 0 && (
            <SourcePanel
              sources={viewerSources}
              activeKey={viewer.key}
              onSelect={key => setViewer(v => ({ ...v, key }))}
              onClose={() => setViewer(null)}
              expanded={viewerWide}
              onToggleExpand={() => setViewerWide(w => !w)}
            />
          )}
        </div>
      </main>

      {picker && (
        <DocumentPicker
          documents={documents}
          tags={tags}
          selected={selected}
          onChange={setSelected}
          onClose={() => setPicker(false)}
          status={status}
          extraction={extraction}
          loading={docsLoading}
        />
      )}
    </div>
  );
}
