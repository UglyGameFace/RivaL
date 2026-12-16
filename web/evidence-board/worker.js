/**
 * RivaL Evidence Board — RETIRED version.
 *
 * Same worker as the pre-retirement board (`rival-evidence-board`,
 * classic Service Worker, `addEventListener('fetch', ...)`), reduced to
 * a single retired notice on every route. Retired 2026-12-15 by owner
 * order. The evidence records are preserved (D1 `rival-evidence-store`
 * and KV "RivaL Evidence Board Receipts" are untouched by this source);
 * the live surface is the Trading Desk at desk.the420lobby.com.
 * The deploy contract in tools/deploy_evidence_worker.cjs was amended
 * in the same change to accept this retired source; the worker's
 * existing bindings are preserved by the deploy tooling's planUpload
 * carry-forward and are simply unused by this source.
 */
'use strict';

const HTML = "<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
  + "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
  + "<title>RivaL Evidence Board — Retired</title>"
  + "<style>body{margin:0;background:#060908;color:#eaf3ee;font:16px/1.55 system-ui,-apple-system,'Segoe UI',sans-serif}"
  + "main{max-width:640px;margin:0 auto;padding:64px 20px}"
  + "h1{font-size:26px;margin:0 0 16px}p{color:#cfe0d6}a{color:#a6ff4d}</style></head>"
  + "<body><main>"
  + "<h1>RivaL Evidence Board — Retired</h1>"
  + "<p>This board was retired on December 15, 2026, by order of its owner.</p>"
  + "<p>Its records are preserved. Nothing here was deleted.</p>"
  + "<p>The live surface is now the Trading Desk: "
  + "<a href=\"https://desk.the420lobby.com/\">desk.the420lobby.com</a>.</p>"
  + "</main></body></html>";

addEventListener('fetch', (event) => {
  const req = event.request;
  event.respondWith(new Response(req.method === 'HEAD' ? null : HTML, {
    headers: {
      'content-type': 'text/html;charset=utf-8',
      'cache-control': 'no-store, max-age=0',
      'x-content-type-options': 'nosniff',
      'referrer-policy': 'strict-origin-when-cross-origin',
      'content-security-policy': "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"
    }
  }));
});
