"""The north-star eval: the north-star scenario against the test persona (docs/m5.md, Eval).

`python -m evals.north_star --ground-truth <path> --project <dir>` drives the session engine
with the real models in the global config, the `passive` auto-approve policy and a
blackboard depth cap of 3. An oracle analyst decides every claim and proposed lead from the
ground truth, and the result is scored against it and written into the project directory.
"""
