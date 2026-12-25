"""`vante setup`: a fresh machine to ready in one step, and safe to run again (design §2).

`run_setup` checks the container runtime with `vante doctor`'s checks, shows how much the
pinned images that aren't pulled yet download and pulls them through `vante tools pull`'s
code, and gets the LLM ready (ADR-0028). Without a lead model it asks for one provider (an
alias, the API base URL, whether it needs a key, the key) and the model ID, and writes the
provider and ``[models] lead`` to the global config. For each provider in use that needs a
key and has none, it asks for the key and stores it in the OS keychain, bound to the
endpoint. Each step shows what is done already and asks only about the rest.

The key goes only into the OS keychain: never into the global config, a log or the output.
Without a usable keychain, setup explains how to set the ``VANTE_*`` variable instead and
writes the key nowhere. Nothing reaches a provider unless the analyst opts into the
connection check (``--test-llm``, or a yes to the question): one
`vante.llm_transport.probe_provider` GET of the models list, over the LLM's route, never an
inference request. Setup saves the settings whatever the check finds, so a provider can be set
up before its server is running; a key the endpoint refuses is stored only if the analyst keeps
it anyway.
"""

from vante.setup._global_config import GlobalConfig, SetupError
from vante.setup._prompter import Prompter
from vante.setup._run import SetupOptions, run_setup

__all__ = ["GlobalConfig", "Prompter", "SetupError", "SetupOptions", "run_setup"]
