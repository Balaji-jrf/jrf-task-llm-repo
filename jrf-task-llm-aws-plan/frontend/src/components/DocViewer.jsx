import React, { useEffect, useRef, useState } from 'react';
import { Document, Page, pdfjs } from 'react-pdf';
import workerSrc from 'pdfjs-dist/build/pdf.worker.min.mjs?url';
import Icon, { IconButton } from './Icon';
import { fileUrl } from '../api';

pdfjs.GlobalWorkerOptions.workerSrc = workerSrc;

// Fetch only the byte ranges of the page on screen (S3 CORS exposes the range headers).
const PDF_OPTIONS = Object.freeze({ disableAutoFetch: true, disableStream: true, rangeChunkSize: 256 * 1024 });
const ZOOMS = [0.5, 0.67, 0.8, 1, 1.25, 1.5, 1.75, 2, 2.5, 3];

/**
 * One page of a source document with the cited regions boxed.
 * `highlights` are normalised boxes [x0, y0, x1, y1] (0..1 of the page).
 */
export default function DocViewer({ documentId, filename, page, onPageChange, highlights = [], focusKey }) {
  const [file, setFile] = useState({ url: '', loading: true, error: '' });
  const [numPages, setNumPages] = useState(0);
  const [pdfFailed, setPdfFailed] = useState(false);
  const [zoom, setZoom] = useState(1);
  const [fit, setFit] = useState(true);
  const [width, setWidth] = useState(520);
  const [pageInput, setPageInput] = useState(String(page));
  const scrollRef = useRef(null);
  const frameRef = useRef(null);
  const isImage = /\.(png|jpe?g|gif|webp)$/i.test(file.filename || filename || '');

  useEffect(() => {
    let live = true;
    setFile({ url: '', loading: true, error: '' });
    setNumPages(0);
    setPdfFailed(false);
    fileUrl(documentId)
      .then(d => live && setFile({ url: d.url, filename: d.filename, loading: false, error: '' }))
      .catch(e => live && setFile({ url: '', loading: false, error: e.message }));
    return () => { live = false; };
  }, [documentId]);

  useEffect(() => { setPageInput(String(page)); }, [page]);

  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return undefined;
    const ro = new ResizeObserver(([entry]) => setWidth(Math.max(240, entry.contentRect.width - 32)));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // Bring the first box into view whenever the citation changes.
  useEffect(() => {
    const t = setTimeout(() => {
      const box = frameRef.current?.querySelector('.hl-box');
      if (box && scrollRef.current) {
        const top = box.offsetTop - scrollRef.current.clientHeight * 0.3;
        scrollRef.current.scrollTo({ top: Math.max(0, top), behavior: 'smooth' });
      }
    }, 350);
    return () => clearTimeout(t);
  }, [focusKey, page, zoom, fit]);

  const go = n => {
    const next = Math.min(Math.max(1, n), numPages || n);
    if (next !== page) onPageChange?.(next);
  };
  const zoomBy = dir => {
    setFit(false);
    setZoom(z => ZOOMS[Math.min(ZOOMS.length - 1, Math.max(0, ZOOMS.findIndex(s => s >= z - 0.001) + dir))]);
  };
  const pageWidth = fit ? width : Math.round(width * zoom);

  const boxes = (
    <div className="hl-layer" aria-hidden="true">
      {highlights.map((h, i) => {
        const [x0, y0, x1, y1] = h.bbox;
        return (
          <div
            key={i}
            className={`hl-box kind-${h.kind || 'text'}${h.approximate ? ' is-approx' : ''}`}
            style={{ left: `${x0 * 100}%`, top: `${y0 * 100}%`, width: `${(x1 - x0) * 100}%`, height: `${(y1 - y0) * 100}%` }}
          >
            {i === 0 && <span className="hl-tag">{h.table ? `Table ${h.table}` : h.kind === 'table' ? 'Table' : 'Cited'}</span>}
          </div>
        );
      })}
    </div>
  );

  return (
    <div className="viewer" tabIndex={0} onKeyDown={e => {
      if (e.target.tagName === 'INPUT') return;
      if (e.key === 'ArrowRight') go(page + 1);
      if (e.key === 'ArrowLeft') go(page - 1);
    }}>
      <div className="viewer-toolbar">
        <IconButton icon="chevLeft" label="Previous page" onClick={() => go(page - 1)} disabled={page <= 1} />
        <form className="page-form" onSubmit={e => { e.preventDefault(); const n = parseInt(pageInput, 10); if (n) go(n); }}>
          <input aria-label="Page" value={pageInput} onChange={e => setPageInput(e.target.value.replace(/\D/g, ''))}
            onBlur={() => setPageInput(String(page))} />
          <span>/ {numPages || '–'}</span>
        </form>
        <IconButton icon="chevRight" label="Next page" onClick={() => go(page + 1)} disabled={!!numPages && page >= numPages} />
        <span className="spacer" />
        <IconButton icon="zoomOut" label="Zoom out" onClick={() => zoomBy(-1)} />
        <button type="button" className="zoom-readout" onClick={() => setFit(true)} title="Fit to width">
          {fit ? 'Fit' : `${Math.round(zoom * 100)}%`}
        </button>
        <IconButton icon="zoomIn" label="Zoom in" onClick={() => zoomBy(1)} />
        {file.url && (
          <a className="icon-btn" href={`${file.url}#page=${page}`} target="_blank" rel="noreferrer" title="Open the original" aria-label="Open the original">
            <Icon name="external" />
          </a>
        )}
      </div>

      <div className="viewer-scroll" ref={scrollRef}>
        {file.loading && <div className="viewer-msg"><span className="spinner" /> Opening document…</div>}
        {file.error && <div className="viewer-msg is-error">{file.error}</div>}

        {file.url && isImage && (
          <div className="page-frame" ref={frameRef} style={{ width: pageWidth }}>
            <img src={file.url} alt={`${filename} page ${page}`} style={{ width: '100%', display: 'block' }} />
            {boxes}
          </div>
        )}

        {file.url && !isImage && pdfFailed && (
          <>
            <div className="viewer-note"><Icon name="info" size={14} /> Boxes need this site to be allowed to read the file (S3 CORS). Showing the plain page instead.</div>
            <iframe className="native-pdf" title={`${filename} page ${page}`} src={`${file.url}#page=${page}&zoom=page-width`} key={page} />
          </>
        )}

        {file.url && !isImage && !pdfFailed && (
          <Document
            key={file.url}
            file={file.url}
            options={PDF_OPTIONS}
            onLoadSuccess={pdf => setNumPages(pdf.numPages)}
            onLoadError={() => setPdfFailed(true)}
            loading={<div className="viewer-msg"><span className="spinner" /> Loading PDF…</div>}
            error={null}
          >
            <div className="page-frame" ref={frameRef} style={{ width: pageWidth }}>
              <Page
                pageNumber={Math.min(page, numPages || page)}
                width={pageWidth}
                renderAnnotationLayer={false}
                renderTextLayer={false}
                loading={<div className="page-skeleton" style={{ width: pageWidth, height: pageWidth * 1.35 }} />}
              />
              {boxes}
            </div>
          </Document>
        )}
      </div>
    </div>
  );
}
