# Changelog

## 2.7.1

- **`numeric_planner`'s description no longer explains how to install Java.** An LLM reads the description with every request and cannot install anything. The server still finds a JDK by itself (17 or later; on macOS also Homebrew's keg-only `openjdk`), and the error `java_missing` still says what to install.
- **Pinned:** `mcp` and `pydantic`, beside the planners that already were.
- No change to what a planner returns.

## 2.7.0

**A planner no longer calls a solvable problem unsolvable.** Every run that ended without a plan came back as `"Problem is unsolvable"`. The default strategy of `classic_planner` can miss plans: on a Sokoban problem with a plan of 10 steps it ended without one, and the tool said that there is none.

- `"Problem is unsolvable"` is now said only when it is proven: Fast Downward reports a proof, which `astar_lmcut` and `lazy_greedy_ff` can give, or its translator finds the goal out of reach.
- Otherwise the note is `"No plan found. This search can miss plans, so the problem may still have one. ..."`. `numeric_planner` always answers so, because its engine reports every run without a plan as proven.
- Unchanged: `plan` is `[]` and `solve_time` is given in both cases; every solved answer and every error.
- The two planners' descriptions tell the two cases apart.
- **The planners are pinned** in `requirements.txt` (`unified-planning==1.3.0`, `up-fast-downward==1.0.0`, `fast-downward-translate==26.6.0`, `up-enhsp==0.1.1`, the versions a fresh install got before). They floated, so one commit of the plugin could mean two planners. An environment built earlier keeps its versions until it is rebuilt.

## 2.6.1

- By-reference mode only: the planners' descriptions no longer suggest passing the plan file to `get_state_transition`, only to `validate_plan`. In a pilot one LLM called the simulator on the file in 18 of 19 trials with a planner plan. No answer changes.

## 2.6.0

Results by reference, as a setting of the server. In a pilot an LLM lost 3 valid planner plans while copying them into its answer (two lines missing of 40; one line reversed in 357).

- **`PDDL_PLAN_BY_REFERENCE=1`** makes `classic_planner` and `numeric_planner` write the plan to a new file, one action per line, and return `{"plan_file": str, "plan_length": int, "solve_time": float}` without the plan text. `PDDL_PLAN_DIR` names the folder (default `~/plans`). The path can be passed as `plan` to `validate_plan` and `get_state_transition`.
- In this mode the two tools' descriptions state the by-reference answer, and `save_plan` is not offered, since it would repeat what the planner did.
- It is a setting of the whole server and not a parameter of a call, so that one run shows a caller one behaviour.
- Unchanged without the variable: every answer and every description.

## 2.5.0

Planner failures say why. Seen in a pilot of 432 trials: every failed `numeric_planner` call that was not a timeout (41 calls) was ENHSP running out of Java heap, and every failed `classic_planner` call that was not a timeout (9 calls) was Fast Downward rejecting a numeric domain. Both came back as `"Planner failed with status PlanGenerationResultStatus.INTERNAL_ERROR. log_tail: ..."` with a Java stack trace or a translator dump, so the caller could not tell a resource limit or a wrong choice of planner from a fault.

- **New `reason` field on every error of `classic_planner` and `numeric_planner`:** `"parse_error"`, `"bad_input"`, `"timeout"`, `"memory"`, `"unsupported"`, `"java_missing"` or `"internal_error"`.
- **Out of memory is recognised from the log.** A `java.lang.OutOfMemoryError` now returns `reason: "memory"` and the message `"Planner ran out of memory"`, the same message the `MEMOUT` status already gave.
- **An unsupported requirement is recognised from the log.** Fast Downward's "Error in requirements" now returns `reason: "unsupported"` and a one-line message that names the requirement, e.g. `"This planner does not support the domain's requirements: Invalid requirement. Got: :numeric-fluents"`.
- Unchanged: `error`, `status`, `solve_time` and `log` on these answers; the message of every other failure; every successful answer.

## 2.4.0

Sweep-5 tool-use error UX improvements. Motivated by ~17.6k silent failures observed when small models (Qwen3.5_0.8B, Qwen3.5_4B) called tools with missing or wrong-typed args and FastMCP's pydantic dump was unparseable; see the sweep-5 report in the experiments sibling repo for full numbers.

- **Structured arg-error payload.** A `_StructuredArgErrorFastMCP` subclass intercepts pydantic `ValidationError` and emits a fixed 7-key payload (`error/errcode/tool/missing/required/supplied/message`) as `isError=True` content, instead of FastMCP's opaque `"Error executing tool ..."` string. `errcode` is one of `missing_required_arg` or `arg_validation_failed`; the latter now names the offending argument from pydantic's `loc[0]`.
- **Planner-failure `message` carries a `log_tail` fragment.** The `_solve` INTERNAL_ERROR branch now appends a tail of the captured `log` to `message`, so the model can act on the failure mode without parsing the separate `log` field. The tail length is bounded by `min(400, PDDL_MAX_LOG_CHARS)` so the env-var lever (used by small-context callers) cannot be exceeded.
- **`_ensure_file` error wording is clearer** for inputs that are neither PDDL content nor a file path. Bare problem labels (e.g. `"BW-rand-3"`) now get an actionable message describing what valid input shapes look like.
- **`mcp` / `pydantic` are now version-pinned** in `requirements.txt` to `mcp>=1.27,<2.0` and `pydantic>=2.13,<3.0`. The wrapper above touches FastMCP's `_tool_manager` / `tool.fn_metadata.arg_model` (underscored / undocumented), so an MCP-SDK major bump could break it; the pin upper-bounds the upgrade boundary.

## 2.3.1

- **Bug fix:** `numeric_planner` now works on hosts with a JDK installed but not on PATH. ENHSP shells out to bare `java`; on macOS `/usr/bin/java` is a stub that errors unless a JDK is registered under `/Library/Java/JavaVirtualMachines/`, and Homebrew's `openjdk` formula is keg-only (never registered there). Linux had analogous gaps when JDK lives under `/usr/lib/jvm` with no `update-alternatives` link. The server now probes for a working JDK at module load and exports `JAVA_HOME` / prepends to `PATH` so ENHSP subprocesses inherit a usable environment.
- Resolution order: if `java` on PATH already works at >=17, no env mutation (ENHSP resolves it on its own). Otherwise: respect existing working `$JAVA_HOME` → `/usr/libexec/java_home -v 17+` (macOS, which covers `/Library/Java/JavaVirtualMachines/*`) → Homebrew keg-only globs `/opt/homebrew/opt/openjdk*` and `/usr/local/opt/openjdk*` (macOS) → `/usr/lib/jvm/*` (Linux). Falls through to the existing friendly "Java runtime not found" error when no JDK is installed.
- Per-probe `java -version` timeout is 2s (down from 5s); a healthy JDK responds in <100ms, so 2s is plenty of slack and bounds the worst-case startup latency on hosts with multiple JDKs in `/usr/lib/jvm`.
- Error message at the Java-stub branch refined to suggest the install command and note that the plugin auto-discovers on restart (no manual `JAVA_HOME` setup required).
- `numeric_planner` docstring updated to document the auto-discovery behavior.

## 2.3.0

- Description-only upgrade for `classic_planner` and `numeric_planner` MCP tool docstrings. Motivated by LLM tool-selection failures observed in downstream consumers — the prior descriptions were terse on when-to-use, runtime requirements (Java for ENHSP only), and named failure modes.
- `classic_planner`: documents the `:functions` pivot vs `numeric_planner` accurately (durative actions unsupported by *either* planner; only the `:functions` axis selects between them); explicit "no Java required"; expanded strategy reference; named error modes including PDDL parse error.
- `numeric_planner`: documents what happens when Java is absent on macOS (clean error message) vs Linux/Windows (status-X failure with log); named error modes including PDDL parse error.
- `save_plan` left unchanged.
- No behavior changes — descriptions only.

**Sources informing the description rewrite:**
- Anthropic, "Define tools" (3–4 sentence rule, parameter/return-shape format): https://platform.claude.com/docs/en/docs/agents-and-tools/tool-use/define-tools
- Anthropic engineering, "Writing tools for agents" (when-to-use framing, named failure modes): https://www.anthropic.com/engineering/writing-tools-for-agents
- Berkeley Function-Calling Leaderboard methodology (BFCL): https://gorilla.cs.berkeley.edu/blogs/8_berkeley_function_calling_leaderboard.html

## 2.2.0

- **Bug fix (behavior change):** `classic_planner` / `numeric_planner` now correctly surface environment / planner-engine failures as `{"error": True, "message": ...}`. Previously, `PlanGenerationResultStatus.INTERNAL_ERROR`, `UNSUPPORTED_PROBLEM`, and `INTERMEDIATE` were lumped into a "no plan found" response with the misleading note `"Planner ran but did not find a plan."` — callers checking `if not result["plan"]` mis-diagnosed Java-missing/missing-engine errors as unsolvable problems. ENHSP without Java now returns a clear `"Java runtime not found"` message. Statuses still routed as no-plan-found: only `UNSOLVABLE_PROVEN` / `UNSOLVABLE_INCOMPLETELY` (which legitimately mean "planner concluded no plan exists").
- `save_plan.plan` is now typed `list[str]` (was bare `list` with untyped items). Schema-level only — no runtime change.
- `save_plan` docstring corrected to match actual filename behavior: `name` becomes the `<tag>` inside the `plan_<tag>.solution` pattern (not a true override); collisions are suffixed with `_N`. Defaults to `~/plans/`, auto-created. See `docs/breaking-changes.md` for the audit context that motivated this clarification.

## 2.1.0

- Pin the solver's CWD to its per-request temp dir during planner invocation. Fast Downward and ENHSP write intermediate files (`output.sas`, etc.) to CWD; previously this crashed in sandboxed environments with a read-only CWD (e.g., Antigravity) and silently polluted CWD elsewhere.
- New env var `PDDL_MAX_LOG_CHARS` (default 3000) — cap on planner stderr/stdout retained in the `log` field of failure responses. Motivated by small-context callers (e.g., Ollama) that cannot absorb multi-KB error logs.
- Non-integer values for `PDDL_TIMEOUT` or `PDDL_MAX_LOG_CHARS` now raise `ValueError` naming the offending variable at server startup, instead of an opaque parse error.
