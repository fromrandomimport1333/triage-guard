"""Emergency notification for the gate loop: wraps ``experimental/notification`` ``Notifier``.

``notify(decision, position, at_ms, event_key=<episode id>)`` is called ONCE per episode (the
Notifier is idempotent per key anyway). Delivery is followed from ``Notifier.status()`` and
mirrored to telemetry: alert/sent (published or acked), alert/ack (with latency from the notify
call), alert/failed (each distinct transport error, and once if no ack within ``ack_deadline_s``).
"""
from __future__ import annotations

import os
import time
from typing import Callable, Optional

from experimental.integration import ROOT  # noqa: F401  (sets sys.path)


class NotificationLink:
    def __init__(self, notifier, emit: Callable[..., None], ack_deadline_s: float = 10.0):
        self.notifier, self.ack_deadline_s = notifier, ack_deadline_s
        self.simulated = bool(getattr(notifier, "simulated", False))
        self.emit = (lambda kind, **d: emit(kind, simulated=True, **d)) if self.simulated else emit
        self.sent: dict[str, dict] = {}      # episode -> tracking
        self.calls = 0

    @classmethod
    def from_env(cls, emit, state_dir: Optional[str] = None, **kw) -> "NotificationLink":
        from notifier import Notifier  # experimental/notification
        sd = os.path.expanduser(state_dir or os.environ.get("TRIAGE_STATE_DIR", "~/.triage-guard/state"))
        os.makedirs(sd, exist_ok=True)
        n = Notifier.from_env(store_path=os.path.join(sd, "integration-alerts.sqlite"),
                              log_path=os.path.join(sd, "integration-timing.jsonl")).start()
        return cls(n, emit, **kw)

    def notify_once(self, episode: str, decision, position: dict) -> Optional[str]:
        if episode in self.sent:
            return self.sent[episode]["event_id"]
        self.calls += 1
        t0 = time.monotonic()
        try:
            event_id = self.notifier.notify(decision, position=position,
                                            at_ms=int(time.time() * 1000), event_key=episode)
        except Exception as e:  # noqa: BLE001 - the loop must survive the notifier
            self.sent[episode] = {"event_id": None, "t0": t0, "done": True}
            self.emit("failed", error=f"notify_raised:{type(e).__name__}:{e}", episode=episode)
            return None
        if event_id is None:
            self.sent[episode] = {"event_id": None, "t0": t0, "done": True}
            self.emit("failed", error=f"not_queued:{getattr(self.notifier, 'last_reason', '')}",
                      episode=episode)
            return None
        self.sent[episode] = {"event_id": event_id, "t0": t0, "sent": False, "acked": False,
                              "errors": set(), "deadline_reported": False, "done": False}
        return event_id

    def _payload(self, event_id: str) -> dict:
        try:
            ev = self.notifier.store.get(event_id)
            return ev.payload if ev else {}
        except Exception:  # noqa: BLE001
            return {}

    def poll(self) -> None:
        """Called every loop tick: turn Notifier status changes into telemetry."""
        for episode, s in self.sent.items():
            if s.get("done"):
                continue
            eid = s["event_id"]
            try:
                st = self.notifier.status(eid)
            except Exception as e:  # noqa: BLE001
                st = {"state": "unknown", "last_error": f"status_raised:{type(e).__name__}"}
            state, err = st.get("state"), st.get("last_error")
            if not s["sent"] and state in ("published", "acked"):
                p = self._payload(eid)
                s["sent"] = True
                sig = p.get("sig") or {}
                extra = {"sig_alg": sig["alg"], "kid": sig.get("kid", "")} if sig.get("alg") else {"signed": False}
                self.emit("sent", event_id=eid, vehicle_ref=p.get("vehicle_ref", ""),
                          label=p.get("event_label", "unknown"), recipients=p.get("recipients", []),
                          episode=episode, position=p.get("position"), **extra)
            if state == "acked":
                s["acked"] = s["done"] = True
                self.emit("ack", event_id=eid, latency_ms=round((time.monotonic() - s["t0"]) * 1000, 2),
                          attempts=st.get("attempts"), episode=episode)
                continue
            if err and err not in s["errors"]:
                s["errors"].add(err)
                self.emit("failed", event_id=eid, error=str(err), state=state, episode=episode)
            if not s["deadline_reported"] and time.monotonic() - s["t0"] >= self.ack_deadline_s:
                s["deadline_reported"] = True
                self.emit("failed", event_id=eid, error=f"no_ack_within_{self.ack_deadline_s:g}s_still_queued",
                          state=state, episode=episode)

    def close(self) -> None:
        try:
            self.notifier.stop()
        except Exception:  # noqa: BLE001
            pass


class RecordingNotifier:
    """In-process stand-in with the Notifier API (tests, runs without ``--notify``). Sends nothing."""

    simulated = True

    def __init__(self, ack: bool = True):
        self.ack = ack
        self.calls: list[dict] = []
        self.last_reason = None

    def notify(self, decision, position=None, at_ms=None, event_key=None):
        from alert import recipients, should_notify  # experimental/notification: the real eligibility rule
        ok, self.last_reason = should_notify(decision)
        if not ok:
            return None
        for i, c in enumerate(self.calls):            # idempotent per event_key, like Notifier
            if c["event_key"] == event_key:
                return f"local-{i + 1}"
        self.calls.append({"decision": decision, "position": position, "at_ms": at_ms, "event_key": event_key,
                           "payload": {"vehicle_ref": "local-sim", "event_label": decision.medical,
                                       "recipients": recipients(decision), "position": position}})
        return f"local-{len(self.calls)}"

    def status(self, event_id):
        return {"event_id": event_id, "state": "acked" if self.ack else "queued",
                "delivered": self.ack, "attempts": 0, "last_error": None if self.ack else "no_transport"}

    @property
    def store(self):
        return self

    def get(self, event_id):
        from types import SimpleNamespace
        i = int(event_id.split("-")[1]) - 1
        return SimpleNamespace(payload=self.calls[i]["payload"])

    def stop(self):
        pass
