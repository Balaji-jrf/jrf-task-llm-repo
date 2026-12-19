import { useEffect, useState } from 'react';
import { setEmbeddedToken } from '../api';

// Origins allowed to embed this app and hand it the signed-in session.
const DEFAULT_PARENT_ORIGINS = [
  'https://breathe-task1.skillrouteai.com',
  'https://jrf-nlp-pipeline.skillrouteai.com',
  'http://localhost:3000',
];
const CONFIGURED = (import.meta.env.VITE_PARENT_ORIGINS || '').split(',').map(s => s.trim()).filter(Boolean);
const ALLOWED = CONFIGURED.length ? CONFIGURED : DEFAULT_PARENT_ORIGINS;

export const isEmbedded = (() => {
  try { return window.self !== window.top; } catch { return true; }
})();

/** Inside the main app: announce readiness and accept the session (never via the URL). */
export function useEmbeddedSession() {
  const [session, setSession] = useState(null);
  useEffect(() => {
    if (!isEmbedded) return undefined;
    function onMessage(event) {
      if (!ALLOWED.includes(event.origin) || event.source !== window.parent) return;
      if (event.data?.type !== 'BREATHE_LLM_AUTH') return;
      setEmbeddedToken(event.data.token);
      setSession({ username: event.data.username || '' });
    }
    window.addEventListener('message', onMessage);
    ALLOWED.forEach(origin => {
      try { window.parent.postMessage({ type: 'BREATHE_LLM_READY' }, origin); } catch { /* other origin */ }
    });
    return () => window.removeEventListener('message', onMessage);
  }, []);
  return session;
}
