"""Self-improving MCP orchestration with autoresearch."""
from orchestrator import trial as _trial

_trial.start()  # CANOPY_TRIAL: before any module of the package can send anything
