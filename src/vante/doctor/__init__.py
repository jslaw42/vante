"""`vante doctor`: what can run here, and why not (design §5, ADR-0020, ADR-0021, ADR-0024).

`diagnose` checks the container runtime, whether the project can be mounted, the pinned
images, every egress profile, the stale leftovers of earlier runs, where each LLM provider's
key comes from (never the key), each adapter, and every specialist's capabilities under the
effective config (including which specialists are disabled and why). It never pulls an image
and never talks to a registry; under a proxy profile it sends nothing direct.
"""

from vante.doctor._checks import Check, Status
from vante.doctor._diagnosis import diagnose
from vante.doctor._llm import ignored_variables, probe_check, provider_check
from vante.doctor._report import Report
from vante.doctor._runtime import Runtime, check_runtime
from vante.doctor._surroundings import EffectiveConfig, Machine

__all__ = [
    "Check",
    "EffectiveConfig",
    "Machine",
    "Report",
    "Runtime",
    "Status",
    "check_runtime",
    "diagnose",
    "ignored_variables",
    "probe_check",
    "provider_check",
]
