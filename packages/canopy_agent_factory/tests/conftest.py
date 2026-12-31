"""No test here sends anything: canopy's own trial mode, loaded by path because this package
does not depend on canopy. `offline` holds reads too, and what the tests start inherits it."""
import importlib.util
import os
from pathlib import Path

os.environ["CANOPY_TRIAL"] = "offline"
_spec = importlib.util.spec_from_file_location(
    "canopy_trial", Path(__file__).resolve().parents[3] / "src" / "orchestrator" / "trial.py")
_trial = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_trial)
_trial.install()
