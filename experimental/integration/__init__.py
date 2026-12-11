"""TRIAGE-GUARD integration: one gate loop over the voice HMI, vision, CAN, vehicle and notification."""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# voice_hmi and notification use flat imports (``import alert``, ``import voice_hmi``).
for _p in (ROOT, os.path.join(ROOT, "experimental", "voice_hmi"),
           os.path.join(ROOT, "experimental", "notification"),
           os.path.join(ROOT, "carla_can")):          # The vehicle module's scripts import each other flat
    if _p not in sys.path:
        sys.path.append(_p)
