---
version: 1
slug: "experimental-notification-dashboard-py"
primary_target: "experimental/notification/dashboard.py"
related_targets: []
---

# Surface: mock emergency dashboard

Scope: the receiving console for TRIAGE-GUARD emergency alerts (`experimental/notification/dashboard.py`, PAGE). Mode: Operate.
Audience: emergency operator at a desk monitor; TSYP14 jury during a 2-min demo (projector or laptop, undecided).
Task: see within 3 s that a new emergency arrived, what and where, that it is trustworthy (signature verified, pseudonymous, acknowledged), and that the link is healthy.
Constraints: single inline HTML string, no external assets or fonts, SSE `/events` + `/api/alerts` + `/healthz`; all current fields kept.
Unresolved: no human acknowledge action yet (dashboard auto-acks).

## Direction contract
THESIS: Incidents arrive like trains on a station departure board: one row per incident, fixed columns readable across a hall. Refuses the default ops-SaaS table with coloured pills and the dark neon "command centre".
OWN-WORLD: Matte charcoal board (#16181a) with off-white condensed caps (#f2efe6, Barlow Condensed, OFL, inlined) and tabular numerals; signal amber (#f5b800) marks the one live incident; red (#d8402a) only for rejected/failed, green (#3f8f5c) only for verified/acked, always with a word or hatch. Flat fields, no gradients, no glow, no shadows, square corners, thin rule lines between rows.
STORY: The operator sees the board is live, sees the newest incident on top as the reversed amber plate, reads event, state and position along the row, confirms SIGNED and ACK, and reads older rows greyed below. Rejected forgeries are counted in the header, never on the board.
FIRST VIEWPORT: Top strip: TRIAGE-GUARD wordmark left, board title "EMERGENCY ARRIVALS", right side link status (word + dot), alerts count, rejected count (hatched red cell when >0), local clock. Below, the board header row of column labels, then incident rows at large size (about 22-28px caps), newest first; the newest incident is a reversed amber plate while it is fresh (90 s). Empty state: one board row "NO INCIDENTS - BOARD LIVE" with the link status.
FORM: Departure Board, #3 on my ordered list; seed:72a7b8f6b0ed5fea. Signature move: a new incident flips into the first row character-cell by character-cell in stepped frames (no easing), then the plate holds amber for a 90 s fresh window. Elapsed time stands in for an operator acknowledgement, because the dashboard auto-acks to the car within milliseconds; after the window the row returns to full ink and the board is calm.
FINISH: unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict, DESIGN.md, and every shipping raster carrying its provenance
