"""AllocBench harness: metered LLM gateway, env API, ledger, orchestration.

Keep this package import-light: harness.client is shipped into loop sandboxes.
"""
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
