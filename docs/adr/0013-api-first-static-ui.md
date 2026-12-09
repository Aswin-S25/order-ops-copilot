# ADR-0013: API-first with a static HTML demo page

- **Status:** Accepted, 2026-11-21

## Context
Pause and resume, SSE progress and approvals are hard to demonstrate with curl alone, but a frontend build system would distract from the backend goals.

## Decision
The API is the product. A single static `app/static/index.html` (vanilla JS, no build step), served by FastAPI, demonstrates: login, run creation, the live SSE timeline (tool calls and results), approval requests, the approve and reject inbox, pause and resume, and final results. SSE is read with `fetch()` and a stream reader so the Bearer token goes in a header, never in a URL (OD-4).

## Consequences
- The demo stays small and reviewable.
- The UI contains no business logic, and all rules stay on the server.

## Implemented (2026-12-08, Step 4.8)
- Three files, not one: `app/static/index.html`, `app.js` and `app.css`, each served by its own public route (`app/web.py`). An inline script would need `'unsafe-inline'` (or hashes kept in step with the file) in the Content-Security-Policy; with the script in its own file the policy is `script-src 'self'`, so an injected script cannot run. Still vanilla JavaScript with no build step.
- The token is kept in memory only (never `localStorage`), sent in the `Authorization` header, never in a URL; the event stream is read with `fetch()` (OD-4). Text from the server is always set with `textContent`, never as HTML.
- Login, chat and the live event timeline with the time to first event. Approvals, the inbox and pause/resume come with Phase 7.

