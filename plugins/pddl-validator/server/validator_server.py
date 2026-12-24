"""
pddl_server.py — MCP server for PDDL validation via pyvalidator.

Uses pyval.PDDLValidator for syntax checking, plan validation, and state simulation.
Accepts inline PDDL content strings (starting with '(') or file paths.
"""

from contextlib import contextmanager
from typing import Annotated, Union
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, TextContent
from pydantic import Field, ValidationError
import ast
import json
import os
import re
import shutil
import uuid

from pyval import PDDLValidator


# NOTE: this class is duplicated verbatim in pddl-solver and pddl-parser. The
# marketplace plugin-isolation rule (.claude/rules/marketplace.md) forbids
# cross-plugin imports; each plugin must be installable standalone. Don't try
# to "DRY" this into a shared module — it would break isolation. Fix it in
# all three places when changing the payload contract.
class _StructuredArgErrorFastMCP(FastMCP):
    """FastMCP subclass that converts pydantic arg-validation errors into a
    one-line structured payload so small models can parse and recover.

    FastMCP wraps every tool exception in ToolError("Error executing tool ...");
    when the inner cause is a pydantic ValidationError we emit a fixed 7-key
    payload (error/errcode/tool/missing/required/supplied/message) as
    isError=True content. Non-ValidationError ToolErrors are re-raised so the
    existing lowlevel error path is unchanged."""

    async def call_tool(self, name, arguments, *args, **kwargs):
        try:
            return await super().call_tool(name, arguments, *args, **kwargs)
        except ToolError as e:
            cause = getattr(e, "__cause__", None)
            if not isinstance(cause, ValidationError):
                raise
            tool = self._tool_manager.get_tool(name)
            if tool is None:
                raise
            required = [
                (fi.alias or fname)
                for fname, fi in tool.fn_metadata.arg_model.model_fields.items()
                if fi.is_required()
            ]
            supplied = list((arguments or {}).keys())
            errs = cause.errors()
            missing = [
                str(err["loc"][0])
                for err in errs
                if err.get("type") == "missing" and err.get("loc")
            ]
            if missing:
                errcode = "missing_required_arg"
                message = (
                    f"{name}: missing required argument {missing[0]!r}. "
                    f"Required args: {', '.join(required)}."
                )
            else:
                errcode = "arg_validation_failed"
                first = errs[0] if errs else {"msg": "invalid", "loc": ("?",)}
                bad_loc = first.get("loc") or ("?",)
                bad_arg = str(bad_loc[0])
                message = f"{name}: argument {bad_arg!r}: {first.get('msg', 'invalid')}."
            payload = {
                "error": True,
                "errcode": errcode,
                "tool": name,
                "missing": missing,
                "required": required,
                "supplied": supplied,
                "message": message,
            }
            return CallToolResult(
                isError=True,
                content=[TextContent(type="text", text=json.dumps(payload))],
            )


mcp = _StructuredArgErrorFastMCP("pddl-validator")

# ---------------------------------------------------------------------------
# Configuration (overridable via environment variables)
# ---------------------------------------------------------------------------
TEMP_DIR = os.environ.get("PDDL_TEMP_DIR", "/tmp/pddl")

os.makedirs(TEMP_DIR, exist_ok=True)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@contextmanager
def _request_dir():
    """Create a temp directory for one tool invocation, cleaned up on exit."""
    d = os.path.join(TEMP_DIR, uuid.uuid4().hex[:8])
    os.makedirs(d, exist_ok=True)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _ensure_file(content_or_path: str, name: str, req_dir: str) -> str:
    """Write PDDL content to a temp file, or return the existing file path."""
    stripped = content_or_path.strip()

    # Inline PDDL content — write to temp file (may start with ; comments)
    if stripped.startswith("(") or stripped.startswith(";") or "(define " in stripped:
        path = os.path.join(req_dir, name)
        with open(path, "w") as f:
            f.write(content_or_path)
        return path

    # File path — resolve
    if os.path.isfile(stripped):
        return stripped

    # Try expanding ~ and relative paths
    expanded = os.path.expanduser(stripped)
    if os.path.isfile(expanded):
        return expanded

    raise FileNotFoundError(
        f"PDDL argument {stripped!r} does not look like PDDL content or a file path. "
        f"PDDL content must start with '(' (e.g. '(define (domain ...) ...)') or be "
        f"a valid file path. A bare problem name or label is not a usable input."
    )


def _ensure_plan_file(plan_input, name: str, req_dir: str) -> str:
    """Materialize a plan into a file, accepting list[str], str content, or path.
    A list is written verbatim (empty list → empty file, valid when init already
    satisfies the goal).

    Robust to common LLM serialization shapes also handled here:
    - Python-list-literal string ("['(pick-up a)', '(stack a b)']") → parsed and
      written as a list.
    - Multi-line action text (with or without surrounding parens, e.g. lines like
      "(pick-up a)" or "pick-up a") → written verbatim; pyvalidator parses it.

    Single-token bare labels (e.g. "BW-rand-3") still fall through to the
    file-path resolver and ultimately to `_ensure_file`'s FileNotFoundError,
    which now suggests valid input shapes.
    """
    if isinstance(plan_input, list):
        path = os.path.join(req_dir, name)
        with open(path, "w") as f:
            f.write("\n".join(str(a) for a in plan_input))
        return path

    if not isinstance(plan_input, str):
        raise FileNotFoundError(
            f"plan must be a list of action strings, a content string, or a file path; "
            f"got {type(plan_input).__name__}."
        )

    stripped = plan_input.strip()

    # Python-list-literal string: "['(pick-up a)', '(stack a b)']"
    if stripped.startswith("[") and stripped.endswith("]"):
        try:
            parsed = ast.literal_eval(stripped)
        except (SyntaxError, ValueError):
            parsed = None
        if isinstance(parsed, list) and all(isinstance(a, str) for a in parsed):
            path = os.path.join(req_dir, name)
            with open(path, "w") as f:
                f.write("\n".join(parsed))
            return path

    # Multi-line plan text — write as content so pyvalidator can attempt parse.
    # This catches both "(pick-up a)\n(stack a b)" and "pick-up a\nstack a b".
    if "\n" in plan_input:
        path = os.path.join(req_dir, name)
        with open(path, "w") as f:
            f.write(plan_input)
        return path

    return _ensure_file(plan_input, name, req_dir)


# ---------------------------------------------------------------------------
# MCP Tools
# ---------------------------------------------------------------------------

def _syntax_result_to_dict(result, verbose: bool) -> dict:
    out = {
        "valid": result.is_valid,
        "status": result.status,
        "report": result.report(),
    }
    if verbose:
        out["details"] = result.to_json()
    return out


def _without_passed_steps(report: str) -> str:
    """A plan's report without the steps that hold and without the list of final
    numeric values: what is left is the verdict, the step that fails and why, or
    the goals that are not met. On a long plan the rest is over 99% of the text,
    and an LLM has to read it again with every later request."""
    kept = [line for line in report.split("\n")
            if not re.match(r"Step \d+: .*\u2713$|  Changed: |Final state numeric values: ", line)]
    text = "\n".join(kept)
    return text.replace("=== Plan Execution ===\n\n", "")   # its steps all held


def _precondition_error_or_none(e: Exception, verbose: bool) -> dict | None:
    """Detect pyvalidator's unknown-fluent precondition-lookup exception and
    re-shape it as a structured INVALID verdict.

    pyvalidator raises (instead of returning a structured INVALID) when a plan
    references a numeric fluent the problem didn't initialize — common on
    farmland and zenotravel-numeric broken-plan fixtures. Substring match against
    pyvalidator's English message is intentionally narrow; if the upstream
    message changes (see pddl-pyvalidator), this returns None and the caller
    falls back to its generic error envelope.

    Returns the structured dict on a match, or None to let the caller decide.
    The verbose=True shape adds a `details` key so the call-site preserves its
    documented `{valid, status, report, details}` contract.
    """
    msg = str(e)
    if "does not have a value" not in msg:
        return None
    out = {
        "valid": False,
        "status": "PRECONDITION_ERROR",
        "report": msg,
    }
    if verbose:
        out["details"] = {"unknown_fluent": True, "message": msg}
    return out


@mcp.tool(annotations={"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False})
def validate_domain(
    domain: Annotated[str, Field(description="PDDL content string (e.g., '(define (domain ...) ...)') or absolute file path to a .pddl file.")],
    verbose: Annotated[bool, Field(description="When True (default), returns the full pyvalidator 'details' dict alongside the summary. Set False to drop 'details' for size-sensitive callers.")] = True,
) -> dict:
    """Validates a PDDL domain's syntax, types, and structural consistency via pyvalidator.
    This is NOT a lexical-only check — it covers type-hierarchy soundness, predicate arity,
    and section nesting in addition to surface syntax. To check that a problem agrees with
    its domain, use validate_problem. To grade a plan, use validate_plan.

    Returns:
        verbose=True:  {"valid": bool, "status": str, "report": str, "details": dict}
        verbose=False: {"valid": bool, "status": str, "report": str}
                       (drops "details" only — "report" is retained)
        Error:         {"error": True, "message": str}

        status is one of: "VALID", "INVALID", "SYNTAX_ERROR", "STRUCTURE_ERROR"."""
    with _request_dir() as rd:
        try:
            dp = _ensure_file(domain, "domain.pddl", rd)
        except FileNotFoundError as e:
            return {"error": True, "message": str(e)}

        try:
            result = PDDLValidator().validate_syntax(dp, None)
        except Exception as e:
            return {"error": True, "message": f"Validation error: {e}"}

        return _syntax_result_to_dict(result, verbose)


@mcp.tool(annotations={"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False})
def validate_problem(
    domain: Annotated[str, Field(description="PDDL content string (e.g., '(define (domain ...) ...)') or absolute file path to a .pddl file.")],
    problem: Annotated[str, Field(description="PDDL content string or absolute file path to a .pddl file for the problem.")],
    verbose: Annotated[bool, Field(description="When True (default), returns the full pyvalidator 'details' dict alongside the summary. Set False to drop 'details' for size-sensitive callers.")] = True,
) -> dict:
    """Validates that a PDDL problem is consistent with its domain via pyvalidator.
    Checks domain syntax, problem syntax, and that the problem's objects, predicates,
    and types resolve against the domain. Does NOT validate a plan — to grade a plan,
    use validate_plan.

    Returns:
        verbose=True:  {"valid": bool, "status": str, "report": str, "details": dict}
        verbose=False: {"valid": bool, "status": str, "report": str}
                       (drops "details" only — "report" is retained)
        Error:         {"error": True, "message": str}

        status is one of: "VALID", "INVALID", "SYNTAX_ERROR", "STRUCTURE_ERROR"."""
    with _request_dir() as rd:
        try:
            dp = _ensure_file(domain, "domain.pddl", rd)
            pp = _ensure_file(problem, "problem.pddl", rd)
        except FileNotFoundError as e:
            return {"error": True, "message": str(e)}

        try:
            result = PDDLValidator().validate_syntax(dp, pp)
        except Exception as e:
            return {"error": True, "message": f"Validation error: {e}"}

        return _syntax_result_to_dict(result, verbose)


@mcp.tool(annotations={"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False})
def validate_plan(
    domain: Annotated[str, Field(description="PDDL content string (e.g., '(define (domain ...) ...)') or absolute file path to a .pddl file.")],
    problem: Annotated[str, Field(description="PDDL content string or absolute file path to a .pddl file for the problem definition.")],
    plan: Annotated[Union[str, list[str]], Field(description="Plan as list of action strings, content string, or absolute file path. An empty list is valid — it represents the empty plan, correct when the initial state already satisfies the goal.")],
    verbose: Annotated[bool, Field(description="When True (default), returns the full pyvalidator 'details' dict alongside the summary. Set False to drop 'details' for size-sensitive callers.")] = True,
) -> dict:
    """Executes a plan against a PDDL (domain, problem) and reports whether it reaches the
    goal via pyvalidator. The "valid" field reflects PLAN CORRECTNESS — preconditions held
    at each step and the goal is satisfied after the final action — not just syntax.
    "report" gives the verdict and, for an invalid plan, the first step that fails and
    why, or the goals that are not met. It does not list the steps that hold.

    An empty plan (`[]`) is valid input; it represents the empty plan, which is correct
    when the initial state already satisfies the goal.

    Returns:
        verbose=True:  {"valid": bool, "status": str, "report": str, "details": dict}
        verbose=False: {"valid": bool, "status": str, "report": str}
                       (drops "details" only — "report" is retained. This is asymmetric
                        with get_state_transition, which drops BOTH at verbose=False.)
        Error:         {"error": True, "message": str}

        status is one of: "VALID", "INVALID", "SYNTAX_ERROR", "STRUCTURE_ERROR",
        or "PRECONDITION_ERROR" (numeric plan referenced an uninitialized fluent —
        precondition is unsatisfied; valid is False)."""
    with _request_dir() as rd:
        try:
            dp = _ensure_file(domain, "domain.pddl", rd)
            pp = _ensure_file(problem, "problem.pddl", rd)
            plp = _ensure_plan_file(plan, "plan.solution", rd)
        except FileNotFoundError as e:
            return {"error": True, "message": str(e)}

        try:
            result = PDDLValidator().validate(dp, pp, plp)
        except Exception as e:
            precondition_result = _precondition_error_or_none(e, verbose)
            if precondition_result is not None:
                return precondition_result
            return {"error": True, "message": f"Validation error: {e}"}

        out = _syntax_result_to_dict(result, verbose)
        out["report"] = _without_passed_steps(out["report"])
        return out


def _pddl_form(name: str) -> str:
    """A fluent as pyvalidator names it, `on(a, b)` or `handempty`, in PDDL
    notation: `(on a b)`, `(handempty)`."""
    head, sep, rest = name.partition("(")
    if not sep:
        return f"({name.strip()})"
    args = [a.strip() for a in rest.rstrip().removesuffix(")").split(",") if a.strip()]
    return "(" + " ".join([head.strip(), *args]) + ")"


def _number(value: float) -> str:
    """5.0 as `5`, 2.5 as `2.5`."""
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def _numeric_form(name: str, value: float) -> str:
    """A numeric fluent and its value in PDDL notation: `(= (fuel t1) 5)`."""
    return f"(= {_pddl_form(name)} {_number(value)})"


def _full_state(snap) -> dict:
    """One whole state in the notation of a PDDL answer: only what is true."""
    return {
        "true_predicates": sorted(
            _pddl_form(name) for name, on in snap.boolean_fluents.items() if on),
        "numeric_values": sorted(
            _numeric_form(name, value) for name, value in snap.numeric_fluents.items()),
    }


@mcp.tool(annotations={"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False})
def get_state_transition(
    domain: Annotated[str, Field(description="PDDL content string (e.g., '(define (domain ...) ...)') or absolute file path to a .pddl file.")],
    problem: Annotated[str, Field(description="PDDL content string or absolute file path to a .pddl file for the problem definition.")],
    plan: Annotated[Union[str, list[str]], Field(description="Plan as list of action strings, content string, or absolute file path. An empty list simulates the empty plan (initial state = final state).")],
    verbose: Annotated[bool, Field(description="When True (default), returns the verbose pyvalidator 'report' and 'details' fields alongside the structured steps and states. Set False to drop both for size-sensitive callers.")] = True,
) -> dict:
    """Simulates plan execution step-by-step. Returns the full initial state, what each
    action changes, and the full final state, with rich precondition-failure diagnostics
    on bad steps (current values, deficits).
    Use this to debug WHY a plan fails or inspect intermediate states. For a PASS/FAIL
    verdict only, use validate_plan (cheaper, flat shape). For a clean state-action-state
    sequence on a known-valid plan (training data, visualization, backend-agnostic
    extraction), use the parser's `get_trajectory` — leaner output, no diagnostics.

    An empty plan (`[]`) simulates the empty plan (initial state = final state).

    Returns:
        verbose=True:  {"valid": bool, "status": str, "report": str, "initial_state": dict, "steps": list, "final_state": dict, "details": dict}
        verbose=False: {"valid": bool, "status": str, "initial_state": dict, "steps": list, "final_state": dict}
                       (drops BOTH "report" and "details". This is asymmetric with
                        validate_plan, where verbose=False keeps "report".)
        Precondition:  {"valid": False, "status": "PRECONDITION_ERROR", "report": str, ...}
                       (numeric plan referenced an uninitialized fluent — verbose=True
                        adds a "details" key; steps and the two states are not produced)
        Error:         {"error": True, "message": str}

        "initial_state" and "final_state" are whole states in PDDL notation:
        {"true_predicates": ["(on a b)", ...], "numeric_values": ["(= (fuel t1) 5)", ...]}.
        A predicate that is not listed is false. When a step fails, "final_state" is the
        state in which that step was tried.

        Each entry of "steps" is {"index", "action", "status", "changes"}, where "changes"
        holds only what the action changed:
        {"now_true": ["(holding a)"], "now_false": ["(clear a)"],
         "numeric_values": ["(= (fuel t1) 4)"]}   (the new values).
        The state after step k is "initial_state" with the changes of steps 1..k applied.
        A failed step has "unsatisfied_preconditions" in place of "changes".

        status is one of: "VALID", "INVALID", "SYNTAX_ERROR", "STRUCTURE_ERROR",
        "PRECONDITION_ERROR". On a SYNTAX_ERROR (bad domain/problem), STRUCTURE_ERROR
        (undefined action, wrong arity) or PRECONDITION_ERROR (uninitialized numeric
        fluent) the plan never simulates, so "steps" is empty and the two states are null — read
        "status" to tell that apart from a plan that executed and failed."""
    with _request_dir() as rd:
        try:
            dp = _ensure_file(domain, "domain.pddl", rd)
            pp = _ensure_file(problem, "problem.pddl", rd)
            plp = _ensure_plan_file(plan, "plan.solution", rd)
        except FileNotFoundError as e:
            return {"error": True, "message": str(e)}

        try:
            validator = PDDLValidator()
            result = validator.validate(dp, pp, plp)
        except Exception as e:
            precondition_result = _precondition_error_or_none(e, verbose)
            if precondition_result is not None:
                return precondition_result
            return {"error": True, "message": f"Validation error: {e}"}

        # Build step-by-step output
        steps = []
        for step in result.steps:
            step_data = {
                "index": step.index,
                "action": step.action,
                "status": step.status,
            }
            if step.status == "OK":
                step_data["changes"] = {
                    "now_true": sorted(
                        _pddl_form(k) for k, on in step.boolean_changes.items() if on),
                    "now_false": sorted(
                        _pddl_form(k) for k, on in step.boolean_changes.items() if not on),
                    "numeric_values": sorted(
                        _numeric_form(k, v.after) for k, v in step.numeric_changes.items()),
                }
            else:
                step_data["unsatisfied_preconditions"] = [
                    {
                        "expression": f.expression,
                        "type": f.type,
                        "current_values": f.current_values,
                        "explanation": f.explanation,
                        **({"deficit": f.deficit} if f.deficit is not None else {}),
                    }
                    for f in step.unsatisfied
                ]
            steps.append(step_data)

        # Whole states only at the two ends: a whole state per step repeats every fact that
        # never changes, and made one answer 27 million characters long.
        snaps = result.trajectory
        out = {
            "valid": result.is_valid,
            "status": result.status,
            "initial_state": _full_state(snaps[0]) if snaps else None,
            "steps": steps,
            "final_state": _full_state(snaps[-1]) if snaps else None,
        }
        if verbose:
            out["report"] = result.report(verbose=True)
            out["details"] = result.to_json()
        return out


if __name__ == "__main__":
    mcp.run(transport="stdio")
