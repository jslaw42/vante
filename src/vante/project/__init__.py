"""A project on disk: config, store, checkpoints, lock, artifacts and investigations (design §3).

```
<project>/
  vante.toml
  vante.db
  checkpoints.db
  .vante.lock
  artifacts/
  investigations/<name>/
    vante.toml
    reports/
    notes/
```

This package owns that layout and the exclusive lock that serializes writing commands. The store
owns what is inside `vante.db` and `artifacts/`, `vante.agents` owns `checkpoints.db`, and
`vante.config` owns reading the `vante.toml` files.
"""

from vante.project._creation import (
    NewInvestigation,
    check_project_target,
    init_project,
    new_investigation,
)
from vante.project._layout import (
    CHECKPOINTS_NAME,
    CONFIG_NAME,
    INVESTIGATIONS_DIR,
    LOCK_NAME,
    ProjectError,
    choose_investigation,
    find_project,
    investigation_containing,
)
from vante.project._locking import ProjectLock, ProjectLockedError, project_lock
from vante.project._seeds import add_seeds, parse_seed

__all__ = [
    "CHECKPOINTS_NAME",
    "CONFIG_NAME",
    "INVESTIGATIONS_DIR",
    "LOCK_NAME",
    "NewInvestigation",
    "ProjectError",
    "ProjectLock",
    "ProjectLockedError",
    "add_seeds",
    "check_project_target",
    "choose_investigation",
    "find_project",
    "init_project",
    "investigation_containing",
    "new_investigation",
    "parse_seed",
    "project_lock",
]
