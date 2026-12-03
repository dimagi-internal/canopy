"""The spec's ``capture.geolocation`` as Playwright context kwargs.

A field app (a form player that stamps the visit's GPS at submit) asks the browser
for ``navigator.geolocation``. A Playwright context grants no permissions by
default, so the request is denied and the app films its "no location" state. A
spec that sets ``capture.geolocation`` gets a fixed location and the
``geolocation`` permission on every context that drives its scenes — the recorded
one, the pre-warm one and recipe preflight — so none of them diverges.

One function, shared by all three, so the contexts cannot drift apart.
"""

from __future__ import annotations

import sys
from typing import Any


def geolocation_context_kwargs(capture: Any) -> dict:
    """``{"geolocation": {...}, "permissions": ["geolocation"]}`` for a spec whose
    ``capture.geolocation`` is set, else ``{}``.

    ``capture`` is the spec's ``capture:`` block as a dict (raw spec), a
    ``CaptureSettings`` model (parsed spec) or None. Values are validated by the
    spec model (latitude -90..90, longitude -180..180, accuracy > 0, default 20);
    a malformed value exits rather than recording without a location.
    """
    if capture is None:
        return {}
    if hasattr(capture, "model_dump"):
        capture = capture.model_dump()
    if not isinstance(capture, dict):
        sys.exit(f"ERROR: capture must be a mapping (got {type(capture).__name__})")
    raw = capture.get("geolocation")
    if raw is None:
        return {}
    from pydantic import ValidationError

    from scripts.narrative.models import Geolocation

    try:
        geo = raw if isinstance(raw, Geolocation) else Geolocation.model_validate(raw)
    except ValidationError as exc:
        sys.exit(
            "ERROR: capture.geolocation must be {latitude: -90..90, longitude: -180..180, "
            f"accuracy: > 0 (metres, default 20)}}: {exc}"
        )
    return {
        "geolocation": {
            "latitude": geo.latitude,
            "longitude": geo.longitude,
            "accuracy": geo.accuracy,
        },
        "permissions": ["geolocation"],
    }
