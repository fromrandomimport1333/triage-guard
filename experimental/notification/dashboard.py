"""Mock emergency dashboard: MQTT (TLS) subscriber + small local web page.

- subscribes to triage/alerts/+ (QoS 1), checks each alert against the allowlist
- shows each event_id once (duplicates only bump a counter)
- verifies the vehicle's Ed25519 signature on every alert; unsigned / modified alerts are rejected
- acks every copy it receives on triage/acks/<vehicle_ref> (a lost ack is repaired by the next retry)
- only sees per-event pseudonyms (vehicle_ref), never the real vehicle id
- serves http://127.0.0.1:<port>/ with live updates (Server-Sent Events), /api/alerts as JSON

Local only: binds to 127.0.0.1. Nothing is hosted or published.

Run:  python3 dashboard.py [--http-port 8090] [--mqtt-port 8884]
"""
from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import signal
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from alert import ACK_TOPIC, utc_now_iso, validate_alert
from config import TLSFiles, dashboard_port, mqtt_host, mqtt_port, state_dir
from signing import Verifier
from timing import TimingLog

log = logging.getLogger("triage.dashboard")


def _nodelay(client, userdata, sock) -> None:
    """Disable Nagle on the MQTT socket: alerts and acks are tiny and latency matters."""
    import socket as _s
    try:
        raw = getattr(sock, "fileno", None) and _s.socket(fileno=sock.fileno())
        if raw:
            raw.setsockopt(_s.IPPROTO_TCP, _s.TCP_NODELAY, 1)
            raw.detach()
    except OSError:
        pass


class AlertBook:
    """In-memory list of alerts, one row per event_id. Thread-safe."""

    def __init__(self):
        self._rows: dict[str, dict] = {}
        self._order: list[str] = []
        self._cond = threading.Condition()
        self.version = 0
        self.rejected = 0

    def add(self, payload: dict, topic: str = "") -> tuple[bool, dict]:
        """Return (is_new, row). A repeated event_id is not shown twice."""
        with self._cond:
            eid = payload["event_id"]
            row = self._rows.get(eid)
            if row is None:
                row = {"event_id": eid, "alert": payload, "topic": topic,
                       "received_utc": utc_now_iso(), "copies": 1, "acks_sent": 0}
                self._rows[eid] = row
                self._order.append(eid)
                new = True
            else:
                row["copies"] += 1
                new = False
            self.version += 1
            self._cond.notify_all()
            return new, dict(row)

    def mark_ack_sent(self, event_id: str) -> None:
        with self._cond:
            if event_id in self._rows:
                self._rows[event_id]["acks_sent"] += 1
                self._rows[event_id]["last_ack_utc"] = utc_now_iso()
                self.version += 1
                self._cond.notify_all()

    def rows(self) -> list[dict]:
        with self._cond:
            return [dict(self._rows[e]) for e in self._order]

    def wait_change(self, seen_version: int, timeout: float) -> int:
        with self._cond:
            if self.version == seen_version:
                self._cond.wait(timeout)
            return self.version


class Dashboard:
    def __init__(self, tls: TLSFiles, host: str, port: int, book: AlertBook | None = None,
                 log_path: str | None = None, dashboard_id: str = "mock-dashboard",
                 verifier: Verifier | None = None, require_signature: bool = True):
        self.tls, self.host, self.port = tls, host, port
        if verifier is None and require_signature:
            try:  # the vehicle's public signing key sits next to the CA certificate
                verifier = Verifier.from_dir(os.path.dirname(tls.ca) or ".")
            except (FileNotFoundError, ImportError) as exc:
                log.warning("no alert verification key (%s): every alert will be rejected", exc)
        self.verifier = verifier
        self.require_signature = require_signature
        self.book = book or AlertBook()
        self.timing = TimingLog(log_path)
        self.dashboard_id = dashboard_id
        self.connected = False
        self.last_error: str | None = None
        self._client = None

    def start(self) -> "Dashboard":
        import paho.mqtt.client as mqtt
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"{self.dashboard_id}-{os.getpid()}",
                        protocol=mqtt.MQTTv311, clean_session=True)
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=self.tls.ca)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        if self.tls.cert:
            ctx.load_cert_chain(self.tls.cert, self.tls.key)
        c.tls_set_context(ctx)
        c.reconnect_delay_set(0.5, 5)
        c.on_socket_open = _nodelay
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        c.on_connect_fail = lambda *a: self._fail("connect failed (broker down or TLS refused)")
        self._client = c
        c.connect_async(self.host, self.port, keepalive=10)
        c.loop_start()
        return self

    def stop(self) -> None:
        if self._client:
            self._client.disconnect()
            self._client.loop_stop()

    def _fail(self, msg: str) -> None:
        self.last_error = msg
        log.warning(msg)

    def _on_connect(self, client, userdata, flags, rc, props):
        if rc.is_failure:
            self._fail(f"connack refused: {rc}")
            return
        self.connected, self.last_error = True, None
        client.subscribe("triage/alerts/+", qos=1)
        log.info("dashboard connected to %s:%s", self.host, self.port)

    def _on_disconnect(self, client, userdata, flags, rc, props):
        self.connected = False

    def _on_message(self, client, userdata, msg):
        t = time.monotonic_ns()
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
            validate_alert(payload, require_sig=self.require_signature)
            vehicle = msg.topic.split("/", 2)[2]
            if payload["vehicle_ref"] != vehicle:
                raise ValueError("vehicle_ref does not match topic")
            if self.require_signature:
                if self.verifier is None:
                    raise ValueError("no vehicle public key loaded: cannot verify")
                payload = dict(payload, sig=dict(payload["sig"], verified=self.verifier.verify(payload)))
        except Exception as exc:
            self.book.rejected += 1
            log.warning("rejected alert on %s: %s", msg.topic, exc)
            return
        new, _ = self.book.add(payload, msg.topic)
        self.timing.write("dashboard_received", payload["event_id"], t, new=new)
        ack = {"event_id": payload["event_id"], "vehicle_ref": vehicle, "by": self.dashboard_id,
               "acked_utc": utc_now_iso()}
        client.publish(ACK_TOPIC.format(vehicle_ref=vehicle), json.dumps(ack), qos=1)
        self.book.mark_ack_sent(payload["event_id"])
        self.timing.write("dashboard_ack_sent", payload["event_id"])
        log.info("%s alert %s -> ack sent", "new" if new else "duplicate", payload["event_id"])


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>TRIAGE-GUARD · Emergency arrivals</title>
<style>
@font-face{font-family:"Barlow Condensed TG";font-weight:400;font-style:normal;font-display:block;
  src:url(data:font/woff2;base64,__FONT400__) format("woff2")}
@font-face{font-family:"Barlow Condensed TG";font-weight:700;font-style:normal;font-display:block;
  src:url(data:font/woff2;base64,__FONT700__) format("woff2")}
:root{
  --board:#16181a; --row:#1c1f22; --rule:#2c3035; --ink:#f2efe6; --dim:#a8a59c; --faint:#8c897f;
  --amber:#f5b800; --amber-ink:#16181a; --red:#e8634c; --green:#5fb27f;
  --cond:"Barlow Condensed TG","Roboto Condensed","Arial Narrow","Liberation Sans Narrow","DejaVu Sans Condensed",sans-serif;
  --mono:"DejaVu Sans Mono","Liberation Mono",ui-monospace,monospace;
  --row-size:21px;
}
*{box-sizing:border-box}
html{background:var(--board);color:var(--ink);font-family:var(--cond);font-variant-numeric:tabular-nums lining-nums;
  -webkit-font-smoothing:antialiased;scrollbar-color:var(--rule) var(--board)}
body{margin:0;min-height:100vh;display:flex;flex-direction:column}
::selection{background:var(--amber);color:var(--amber-ink)}
:focus-visible{outline:2px solid var(--amber);outline-offset:2px}

/* top strip: wordmark | title | health */
.strip{display:grid;grid-template-columns:auto 1fr auto;align-items:stretch;
  padding:0 32px;border-bottom:2px solid var(--ink);min-height:104px}
.wordmark{display:flex;align-items:center;padding-right:24px;margin-right:24px;border-right:1px solid var(--rule);
  font-size:30px;font-weight:700;letter-spacing:.04em;white-space:nowrap}
.title{display:flex;flex-direction:column;justify-content:center;gap:6px;padding:18px 0}
h1{margin:0;font-size:46px;line-height:.95;font-weight:700;letter-spacing:.02em;text-transform:uppercase}
.title p{margin:0;color:var(--dim);font-size:18px;letter-spacing:.06em;text-transform:uppercase}
.health{display:flex;align-items:stretch;border-left:1px solid var(--rule)}
.cell{position:relative;display:flex;flex-direction:column;justify-content:center;gap:4px;padding:0 18px;
  border-right:1px solid var(--rule);min-width:92px}
.cell b{font-size:13px;letter-spacing:.14em;color:var(--dim);font-weight:400;text-transform:uppercase}
.cell span{font-size:26px;font-weight:700;letter-spacing:.03em;text-transform:uppercase;white-space:nowrap}
.dot{display:inline-block;width:12px;height:12px;margin-right:8px;vertical-align:3px;background:var(--faint)}
.ok .dot{background:var(--green)} .bad .dot{background:var(--red)} .bad em{color:var(--red)}
.rej.hot::before{content:"";position:absolute;left:0;right:0;top:0;height:10px;
  background:repeating-linear-gradient(135deg,var(--red) 0 5px,transparent 5px 10px)}
.rej.hot span{color:var(--red)}
em{font-style:normal}

/* board */
main{flex:1;padding:0 32px}
table{width:100%;border-collapse:collapse;table-layout:fixed}
th{font-size:13px;font-weight:400;letter-spacing:.14em;color:var(--dim);text-align:left;text-transform:uppercase;
  padding:14px 12px 10px;border-bottom:1px solid var(--rule);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
td{padding:14px 12px;border-bottom:1px solid var(--rule);vertical-align:top;font-size:var(--row-size);font-weight:700;
  letter-spacing:.03em;text-transform:uppercase;line-height:1.15;overflow-wrap:anywhere}
td small{display:block;margin-top:5px;font-size:14px;font-weight:400;letter-spacing:.08em;color:var(--dim)}
td.mono small{font-family:var(--mono);letter-spacing:0;font-size:13px}
.ref{font-family:var(--mono);font-size:15px;font-weight:700;text-transform:none;white-space:nowrap;letter-spacing:0}
td[data-k="Time"] span, td[data-k="Notify"] span, td[data-k="Signed"] small, td[data-k="Ack"] small{white-space:nowrap}
col.c-time{width:9%} col.c-ev{width:15%} col.c-st{width:15%} col.c-pos{width:15%}
col.c-to{width:13%} col.c-ref{width:15%} col.c-sig{width:11%} col.c-ack{width:7%}
tbody tr{background:var(--row)}
tbody tr.old td{color:var(--dim)} tbody tr.old td small{color:var(--faint)}
tbody tr.plate{background:var(--amber)} tbody tr.plate td,tbody tr.plate td small{color:var(--amber-ink)}
tbody tr.plate td{border-bottom-color:var(--amber)}
.yes{color:var(--green)} .no{color:var(--red)}
tr.plate .yes,tr.plate .no{color:var(--amber-ink)}
td.unver{background:repeating-linear-gradient(135deg,rgba(232,99,76,.22) 0 6px,transparent 6px 12px)}
.fc{display:inline-block;text-align:center;overflow:hidden;vertical-align:top}
.sch{display:none}
.empty td{font-size:26px;color:var(--dim);padding:28px 12px}
.empty td small{font-size:15px}

footer{display:flex;justify-content:space-between;gap:24px;padding:14px 32px;border-top:1px solid var(--rule);
  font-size:13px;letter-spacing:.1em;text-transform:uppercase;color:var(--faint)}

/* projector widths: same board, tighter */
@media (max-width:1366px){:root{--row-size:20px} td{padding:12px 9px} th{padding:12px 9px 9px} .ref{font-size:14px}}
@media (max-width:1100px){
  :root{--row-size:17px}
  .strip{grid-template-columns:auto 1fr;padding:0 18px}
  .health{grid-column:1/-1;border-left:0;border-top:1px solid var(--rule)}
  .cell{padding:10px 14px}
  .cell:first-child{padding-left:0}
  h1{font-size:36px} .wordmark{font-size:24px}
  main{padding:0 18px} footer{padding:12px 18px}
  td{padding:10px 7px} th{padding:10px 7px 8px;font-size:12px}
  td[data-k="Time"] small{display:none}
  td small{font-size:13px} .ref{font-size:12px}
  col.c-time{width:9%} col.c-ev{width:13%} col.c-st{width:15%} col.c-pos{width:18%}
  col.c-to{width:12%} col.c-ref{width:15%} col.c-sig{width:12%} col.c-ack{width:6%}
  td[data-k="Position"] span, td[data-k="Driver"] small{white-space:nowrap}
  td[data-k="Signed"] small{white-space:normal}
  td{overflow:hidden}
  .th-sch{display:none} .sch{display:inline}
}
/* phones and narrow windows: each incident becomes a stacked block */
@media (max-width:899px){
  :root{--row-size:20px}
  .strip{grid-template-columns:auto 1fr}
  .wordmark{margin-right:12px;padding-right:12px;font-size:15px}
  .title{padding:14px 0} h1{font-size:26px} .title p{font-size:13px}
  .health{flex-wrap:wrap} .cell{padding:8px 14px 8px 0;border-right:0;min-width:0}
  thead,colgroup{display:none}
  table,tbody,tr,td{display:block;width:100%}
  tbody tr{padding:12px 0;border-bottom:1px solid var(--rule)}
  tbody tr.plate{padding:12px}
  td{border:0;padding:4px 0}
  td[data-k="Time"] small{display:block}
  td[data-k="Position"] span, td[data-k="Driver"] small{white-space:normal}
  .th-sch{display:inline} .sch{display:none}
  td::before{content:attr(data-k);display:block;font-size:12px;font-weight:400;letter-spacing:.14em;color:var(--dim);margin-bottom:2px}
  tr.plate td::before{color:var(--amber-ink)}
  footer{flex-direction:column}
}
</style></head><body>
<header class="strip">
  <div class="wordmark">TRIAGE-GUARD</div>
  <div class="title"><h1>Emergency arrivals</h1><p>Driver incapacity alerts</p></div>
  <div class="health" aria-live="polite">
    <div class="cell" id="feed"><b>Feed</b><span><i class="dot"></i><em>Connecting</em></span></div>
    <div class="cell" id="broker"><b>Broker</b><span><i class="dot"></i><em>Checking</em></span></div>
    <div class="cell"><b>Incidents</b><span id="count">0</span></div>
    <div class="cell rej" id="rej" title="Unsigned, forged or modified alerts. Rejected, never shown."><b>Rejected</b><span id="rejn">0</span></div>
    <div class="cell"><b>Local time</b><span id="clock">--:--:--</span></div>
  </div>
</header>
<main>
<table aria-label="Incidents, newest first">
<colgroup><col class="c-time"><col class="c-ev"><col class="c-st"><col class="c-pos"><col class="c-to"><col class="c-ref"><col class="c-sig"><col class="c-ack"></colgroup>
<thead><tr><th>Time</th><th>Incident</th><th>Driver</th><th>Position</th><th>Notify</th><th>Vehicle ref</th><th>Signed<span class="th-sch"> · Ed25519</span></th><th>Ack</th></tr></thead>
<tbody id="rows"><tr class="empty"><td colspan="8">No incidents<small>Alerts appear here the moment a vehicle reports a driver who cannot respond.</small></td></tr></tbody>
</table>
</main>
<footer><span>Synthetic alerts only · local test console</span><span>Vehicle ids are per-incident pseudonyms · every alert is Ed25519-signed and checked on arrival</span></footer>
<script>
const $=id=>document.getElementById(id), rows=$('rows'), seen=new Map(), data=new Map();
const FRESH_MS=90000;   // a new incident holds the amber plate this long (stands in for an operator acknowledgement)
const LABEL={cardiac_rhythm:'Cardiac rhythm',seizure_like:'Seizure-like',unknown:'Unknown cause',normal:'Normal'};
const STATE={corroborated_unresponsive:['Unresponsive','confirmed by 2 sources'],uncertain:['Uncertain','not confirmed'],responsive:['Responsive','driver answered']};
const TO={ems:'EMS',trusted_contact:'Contact'};
const reduce=matchMedia('(prefers-reduced-motion: reduce)').matches;
let primed=false;

function hms(iso){const d=new Date(iso);return isNaN(d)?'--:--:--':d.toLocaleTimeString([], {hour12:false});}
function ymd(iso){const d=new Date(iso);return isNaN(d)?'':d.toLocaleDateString([], {day:'2-digit',month:'short'});}
function pos(p){
  if(!p) return ['Unknown',''];
  if(p.kind==='geo'){const ns=p.lat>=0?'N':'S', ew=p.lon>=0?'E':'W';
    return [Math.abs(p.lat).toFixed(4)+ns+' '+Math.abs(p.lon).toFixed(4)+ew, 'GPS'];}
  return ['X '+p.x+' Y '+p.y, (p.ref||'map').replace('_',' ')+', metres'];
}
function cells(r){
  const a=r.alert, st=STATE[a.capacity_state]||[a.capacity_state,''], p=pos(a.position), sig=a.sig&&a.sig.verified;
  return [
    ['Time', hms(r.received_utc), ymd(r.received_utc)],
    ['Incident', LABEL[a.event_label]||a.event_label, 'EVT '+r.event_id.slice(0,8), 'mono'],
    ['Driver', st[0], st[1]],
    ['Position', p[0], p[1]],
    ['Notify', a.recipients.map(x=>TO[x]||x).join(' + '), ''],
    ['Vehicle ref', a.vehicle_ref, '', 'ref'],
    ['Signed', sig?'Verified':'Not verified', sig?'Key '+sig:'rejected', sig?'yes':'no'],
    ['Ack', r.acks_sent?'Sent':'Pending', r.copies+(r.copies>1?' copies':' copy')+(r.acks_sent>1?' · '+r.acks_sent+' acks':''), r.acks_sent?'yes':''],
  ];
}
// Signature move: a new incident flips in cell by cell in stepped 40 ms frames (no easing).
// The cell's final box is measured first and locked, so the row flaps in place without changing height.
const FLAP='ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789';
// Each character gets its own cell, fixed at the advance of its final glyph, so letters change in place
// and the line wraps exactly where the final text will.
function flip(el,text,delay){
  el.textContent=text;
  if(reduce) return;
  const chars=[...text];
  el.textContent='';
  const cellsC=chars.map(c=>{const s=document.createElement('span'); s.className='fc';
    s.textContent=c===' '?'\u00a0':c; el.append(s); return s;});
  cellsC.forEach(s=>{s.style.width=s.getBoundingClientRect().width+'px';});
  cellsC.forEach((s,i)=>{if(chars[i]!==' ') s.textContent='-';});
  let frame=-Math.round(delay/40);
  const t=setInterval(()=>{frame++; if(frame<1)return;
    cellsC.forEach((s,i)=>{if(chars[i]===' ')return;
      s.textContent=i<frame-2?chars[i]:(i<frame?FLAP[(i*7+frame)%FLAP.length]:'-');});
    if(frame>chars.length+2){clearInterval(t);el.textContent=text;}},40);
}
function fill(tr,r,animate){
  const cs=cells(r);
  tr.replaceChildren(...cs.map(([k,main,small,cls])=>{
    const td=document.createElement('td'); td.dataset.k=k;
    const m=document.createElement('span');
    if(cls==='yes'||cls==='no') m.className=cls;
    if(cls==='ref') m.className='ref';
    if(cls==='mono') td.className='mono';
    m.textContent=String(main); td.append(m);
    if(small){const s=document.createElement('small'); s.textContent=small; td.append(s);}
    if(k==='Signed'&&cls==='no') td.classList.add('unver');
    if(k==='Signed'&&cls==='yes'){const sm=td.querySelector('small'); const x=document.createElement('span');
      x.className='sch'; x.textContent='Ed25519 · '; sm.prepend(x);}
    if(k==='Time') td.title='Received '+r.received_utc+' · created '+(r.alert.created_utc||'');
    if(k==='Incident') td.title='Event '+r.event_id;
    return td;}));
  if(animate) [...tr.querySelectorAll('td > span')].forEach((m,i)=>flip(m,m.textContent,i*90));
}
function restyle(){
  const trs=[...rows.querySelectorAll('tr[data-id]')], now=Date.now();
  trs.forEach((tr,i)=>{
    const r=data.get(tr.dataset.id), age=now-Date.parse(r?r.received_utc:0);
    const fresh=i===0&&age>=0&&age<FRESH_MS;
    tr.classList.toggle('plate',fresh); tr.classList.toggle('old',i>0);});
  $('count').textContent=trs.length;
}
function render(r){
  let tr=seen.get(r.event_id); const fresh=!tr; data.set(r.event_id,r);
  if(fresh){tr=document.createElement('tr'); tr.dataset.id=r.event_id; seen.set(r.event_id,tr);
    const e=rows.querySelector('.empty'); if(e) e.remove(); rows.prepend(tr);}
  fill(tr,r,fresh&&primed); restyle();
}
function setCell(id,ok,word){const c=$(id); c.classList.toggle('ok',ok===true); c.classList.toggle('bad',ok===false);
  c.querySelector('em').textContent=word;}
async function health(){
  try{const h=await (await fetch('/healthz',{cache:'no-store'})).json();
    setCell('broker',h.mqtt_connected,h.mqtt_connected?'Connected':'Down');
    $('broker').title=h.last_error||'';
    $('rejn').textContent=h.rejected; $('rej').classList.toggle('hot',h.rejected>0);
  }catch(e){setCell('broker',false,'Unreachable');}
}
function tick(){$('clock').textContent=new Date().toLocaleTimeString([], {hour12:false});}
async function start(){
  try{const list=await (await fetch('/api/alerts',{cache:'no-store'})).json();
    list.sort((a,b)=>a.received_utc<b.received_utc?-1:1).forEach(r=>render(r));}catch(e){}
  primed=true;
  const es=new EventSource('/events');
  es.addEventListener('alert',ev=>render(JSON.parse(ev.data)));
  es.onopen=()=>setCell('feed',true,'Live');
  es.onerror=()=>setCell('feed',false,'Reconnecting');
}
tick(); setInterval(tick,1000); health(); setInterval(health,2000); setInterval(restyle,5000); start();
</script></body></html>
"""


def _inline_fonts(page: str) -> str:
    """Inline the bundled Barlow Condensed (SIL OFL 1.1, fonts/OFL.txt) so the board renders the same on any
    machine with no external request. Missing files fall back to the system condensed stack."""
    d = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
    for w in ("400", "700"):
        try:
            with open(os.path.join(d, f"barlow-condensed-{w}.woff2"), "rb") as f:
                data = base64.b64encode(f.read()).decode("ascii")
        except OSError:
            data = ""
        page = page.replace(f"__FONT{w}__", data)
    return page


PAGE = _inline_fonts(PAGE)


def make_handler(book: AlertBook, dash: Dashboard | None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code, ctype, body: bytes):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/":
                self._send(200, "text/html; charset=utf-8", PAGE.encode())
            elif self.path == "/api/alerts":
                self._send(200, "application/json", json.dumps(book.rows()).encode())
            elif self.path == "/healthz":
                st = {"mqtt_connected": bool(dash and dash.connected),
                      "last_error": dash.last_error if dash else None,
                      "alerts": len(book.rows()), "rejected": book.rejected}
                self._send(200, "application/json", json.dumps(st).encode())
            elif self.path == "/events":
                self._sse()
            else:
                self._send(404, "text/plain", b"not found")

        def _sse(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            version = -1
            try:
                while True:
                    new_version = book.wait_change(version, 15)
                    if new_version == version:
                        self.wfile.write(b": keep-alive\n\n")
                    else:
                        version = new_version
                        for r in book.rows():
                            self.wfile.write(f"event: alert\ndata: {json.dumps(r)}\n\n".encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return

    return Handler


def serve(book: AlertBook, port: int, dash: Dashboard | None = None) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(book, dash))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, name="dashboard-http", daemon=True).start()
    return httpd


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--http-port", type=int, default=dashboard_port())
    ap.add_argument("--mqtt-host", default=mqtt_host())
    ap.add_argument("--mqtt-port", type=int, default=mqtt_port())
    ap.add_argument("--cert-dir", default=None, help="default: $TRIAGE_CERT_DIR or ~/.triage-guard/certs")
    ap.add_argument("--log", default=os.path.join(state_dir(), "dashboard_timing.jsonl"))
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s dashboard %(message)s")
    dash = Dashboard(TLSFiles.for_client("dashboard", args.cert_dir), args.mqtt_host, args.mqtt_port,
                     log_path=args.log).start()
    httpd = serve(dash.book, args.http_port, dash)
    print(f"dashboard: http://127.0.0.1:{args.http_port}/  (MQTT TLS {args.mqtt_host}:{args.mqtt_port})",
          flush=True)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *a: stop.set())
    signal.signal(signal.SIGINT, lambda *a: stop.set())
    stop.wait()
    dash.stop()
    httpd.shutdown()
    return 0


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    sys.exit(main())
