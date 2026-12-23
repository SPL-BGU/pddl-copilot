#!/usr/bin/env python3
"""Smoke-test the pddl-solver plugin (Tier 1, no Docker)."""
from __future__ import annotations

import io
import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
VENV_DIR = PLUGIN_ROOT / ".venv"
SERVER_DIR = PLUGIN_ROOT / "server"

GREEN = "\033[0;32m"
RED = "\033[0;31m"
NC = "\033[0m"

DOMAIN = """(define (domain bw)
  (:predicates (on ?x ?y) (ontable ?x) (clear ?x) (handempty) (holding ?x))
  (:action pick-up :parameters (?x)
    :precondition (and (clear ?x) (ontable ?x) (handempty))
    :effect (and (holding ?x) (not (ontable ?x)) (not (clear ?x)) (not (handempty))))
  (:action stack :parameters (?x ?y)
    :precondition (and (holding ?x) (clear ?y))
    :effect (and (on ?x ?y) (clear ?x) (handempty) (not (holding ?x)) (not (clear ?y))))
  (:action unstack :parameters (?x ?y)
    :precondition (and (on ?x ?y) (clear ?x) (handempty))
    :effect (and (holding ?x) (clear ?y) (not (on ?x ?y)) (not (clear ?x)) (not (handempty))))
  (:action put-down :parameters (?x)
    :precondition (holding ?x)
    :effect (and (ontable ?x) (clear ?x) (handempty) (not (holding ?x)))))"""

PROBLEM = """(define (problem bw1) (:domain bw)
  (:objects a b)
  (:init (ontable a) (ontable b) (clear a) (clear b) (handempty))
  (:goal (on a b)))"""

NUMERIC_DOMAIN = """(define (domain counter)
  (:requirements :numeric-fluents)
  (:functions (count))
  (:action increment
    :parameters ()
    :precondition ()
    :effect (increase (count) 1)))"""

NUMERIC_PROBLEM = """(define (problem count-to-3) (:domain counter)
  (:init (= (count) 0))
  (:goal (>= (count) 3)))"""


def ensure_venv() -> Path:
    if not VENV_DIR.is_dir():
        print("Setting up venv...")
        if shutil.which("uv"):
            subprocess.check_call(["uv", "venv", str(VENV_DIR)])
            subprocess.check_call([
                "uv", "pip", "install",
                "--python", str(VENV_DIR / "bin" / "python3"),
                "-r", str(PLUGIN_ROOT / "requirements.txt"),
            ])
        else:
            subprocess.check_call([sys.executable, "-m", "venv", str(VENV_DIR)])
            subprocess.check_call([
                str(VENV_DIR / "bin" / "pip"), "install",
                "--quiet", "-r", str(PLUGIN_ROOT / "requirements.txt"),
            ])
    return VENV_DIR / "bin" / "python3"


def run_test_body() -> int:
    sys.path.insert(0, str(SERVER_DIR))
    from solver_server import classic_planner, numeric_planner, save_plan  # noqa: F401

    print(f"Testing pddl-solver plugin")
    print(f"Server: {SERVER_DIR / 'solver_server.py'}")
    print()

    passed = 0
    failed = 0

    def test(name, fn):
        nonlocal passed, failed
        try:
            fn()
            print(f"  OK  {name}")
            passed += 1
        except Exception as e:
            print(f"  FAIL {name}: {e}")
            failed += 1

    def test_imports():
        from solver_server import classic_planner, numeric_planner, save_plan  # noqa: F401
    test("Server imports", test_imports)

    def test_classic():
        result = classic_planner(DOMAIN, PROBLEM)
        assert "error" not in result, f"Error: {result.get('message', result)}"
        assert len(result["plan"]) > 0, "Expected non-empty plan"
        assert result["solve_time"] >= 0
        for a in result["plan"]:
            assert a.startswith("("), f"Action not in PDDL format: {a}"
    test("classic_planner (blocksworld)", test_classic)

    def test_classic_strategies():
        for strategy in ["lazy_greedy_cea", "astar_lmcut", "lazy_greedy_ff"]:
            result = classic_planner(DOMAIN, PROBLEM, strategy=strategy)
            assert "error" not in result, f"Strategy {strategy} error: {result.get('message', result)}"
            assert len(result["plan"]) > 0, f"Strategy {strategy}: empty plan"
    test("classic_planner (all strategies)", test_classic_strategies)

    # macOS ships a stub `java` binary that prints "Unable to locate a Java
    # Runtime" — so `shutil.which("java")` is unreliable. Actually invoke it.
    def _java_actually_works() -> bool:
        java_bin = shutil.which("java")
        if not java_bin:
            return False
        try:
            rc = subprocess.run(
                [java_bin, "-version"], capture_output=True, timeout=5,
            )
            return rc.returncode == 0
        except (subprocess.TimeoutExpired, OSError):
            return False

    java_available = _java_actually_works()
    if java_available:
        def test_numeric():
            result = numeric_planner(NUMERIC_DOMAIN, NUMERIC_PROBLEM)
            assert "error" not in result, f"Error: {result.get('message', result)}"
            assert len(result["plan"]) > 0, "Expected non-empty plan"
            assert result["solve_time"] >= 0
        test("numeric_planner (counter)", test_numeric)
    else:
        # Audit-fix regression: Java-missing must surface as a real error
        # ({error: True, message: ...}), not as an empty plan with a
        # misleading "Planner ran but did not find a plan." note.
        def test_numeric_planner_java_missing_is_error():
            result = numeric_planner(NUMERIC_DOMAIN, NUMERIC_PROBLEM)
            assert result.get("error") is True, \
                f"Java-missing must surface as error, not empty plan: {result}"
            assert "Java" in result.get("message", ""), \
                f"error message should mention Java: {result.get('message')!r}"
        test("numeric_planner (Java missing → error, not no-plan)",
             test_numeric_planner_java_missing_is_error)

    def test_save():
        tmp = tempfile.mkdtemp()
        try:
            result = save_plan(
                ["(pick-up a)", "(stack a b)"],
                name="test", output_dir=tmp, solve_time=0.5,
            )
            assert os.path.isfile(result["file_path"]), f"File not found: {result['file_path']}"
            assert result["plan_length"] == 2
            with open(result["file_path"]) as f:
                content = f.read()
            assert "; Plan generated at" in content
            assert "; Solve time: 0.5s" in content
            assert "; Plan length: 2 actions" in content
            assert "(pick-up a)" in content
        finally:
            shutil.rmtree(tmp)
    test("save_plan (metadata)", test_save)

    def test_save_anti_overwrite():
        tmp = tempfile.mkdtemp()
        try:
            r1 = save_plan(["(pick-up a)"], name="dup", output_dir=tmp)
            r2 = save_plan(["(stack a b)"], name="dup", output_dir=tmp)
            assert r1["file_path"] != r2["file_path"], "Should not overwrite"
            assert "_1.solution" in r2["file_path"], f"Expected counter: {r2['file_path']}"
        finally:
            shutil.rmtree(tmp)
    test("save_plan (anti-overwrite)", test_save_anti_overwrite)

    def test_invalid_strategy():
        result = classic_planner(DOMAIN, PROBLEM, strategy="nonexistent")
        assert result.get("error") is True
    test("classic_planner (invalid strategy)", test_invalid_strategy)

    def test_bad_pddl():
        result = classic_planner("(define (domain broken))", PROBLEM)
        assert result.get("error") is True
    test("classic_planner (malformed PDDL)", test_bad_pddl)

    def test_unsolvable_only_when_proven():
        from solver_server import NOTE_NO_PLAN_FOUND, NOTE_UNSOLVABLE
        # Two boxes; the default strategy ends without a plan, a plan of 10 steps exists.
        solvable = (Path(__file__).parent / "sokoban_missed_by_cea.pddl").read_text()
        domain = (Path(__file__).parent / "sokoban_domain.pddl").read_text()
        missed = classic_planner(domain, solvable)
        assert missed.get("plan") == [] and missed["note"] == NOTE_NO_PLAN_FOUND["fast-downward"], missed
        assert len(classic_planner(domain, solvable, strategy="lazy_greedy_ff")["plan"]) == 10
        # x and y each use up (a): never both (b) and (e). Needs a search to see.
        conflict = ("(define (domain u) (:requirements :strips) (:predicates (a) (b) (e)) "
                    "(:action x :parameters () :precondition (a) :effect (and (b) (not (a)))) "
                    "(:action y :parameters () :precondition (a) :effect (and (e) (not (a)))))",
                    "(define (problem q) (:domain u) (:init (a)) (:goal (and (b) (e))))")
        for strategy in ("astar_lmcut", "lazy_greedy_ff"):
            assert classic_planner(*conflict, strategy=strategy)["note"] == NOTE_UNSOLVABLE
        assert classic_planner(*conflict)["note"] == NOTE_NO_PLAN_FOUND["fast-downward"]
        # (c) is in no effect: the translator proves it for every strategy.
        never = (conflict[0].replace("(e))", "(e) (c))", 1), conflict[1].replace("(e)", "(c)"))
        assert classic_planner(*never)["note"] == NOTE_UNSOLVABLE
    test("no plan: 'unsolvable' is said only when proven", test_unsolvable_only_when_proven)

    def test_failure_reasons():
        from solver_server import _classify_failure
        result = classic_planner("(define (domain broken))", PROBLEM)
        assert result.get("reason") == "parse_error", result
        result = classic_planner(NUMERIC_DOMAIN, NUMERIC_PROBLEM)
        assert result.get("error") is True, result
        assert result.get("reason") == "unsupported", result
        assert "log_tail" not in result["message"], result
        oom = ("[LogMessage(level=<LogLevel.ERROR: 4>, message='Exception in thread "
               '"main" java.lang.OutOfMemoryError: Java heap space\\n\\tat x.H1(H1.java:279)\')]')
        assert _classify_failure(oom) == ("memory", "Planner ran out of memory")
        assert _classify_failure("some other planner crash") is None
    test("planner failures carry a reason (parse_error, unsupported, memory)",
         test_failure_reasons)

    def test_env_var_overrides():
        code = (
            "import sys\n"
            f"sys.path.insert(0, {str(SERVER_DIR)!r})\n"
            "import solver_server\n"
            "assert solver_server.DEFAULT_TIMEOUT == 999, solver_server.DEFAULT_TIMEOUT\n"
            "assert solver_server.MAX_FAILURE_LOG_CHARS == 500, solver_server.MAX_FAILURE_LOG_CHARS\n"
        )
        env = dict(os.environ, PDDL_TIMEOUT="999", PDDL_MAX_LOG_CHARS="500")
        rc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
        assert rc.returncode == 0, f"env-override subprocess failed: {rc.stderr.strip()}"
    test("env-var overrides (PDDL_TIMEOUT, PDDL_MAX_LOG_CHARS)", test_env_var_overrides)

    def test_by_reference_mode():
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            code = (
                "import sys, asyncio, os\n"
                f"sys.path.insert(0, {str(SERVER_DIR)!r})\n"
                "import solver_server as S\n"
                f"r = S.classic_planner({DOMAIN!r}, {PROBLEM!r})\n"
                "assert set(r) == {'plan_file', 'plan_length', 'solve_time'}, r\n"
                "lines = open(r['plan_file']).read().splitlines()\n"
                "assert len(lines) == r['plan_length'] > 0 and all(l.startswith('(') for l in lines), lines\n"
                f"assert os.path.dirname(r['plan_file']) == os.path.realpath({d!r}) or os.path.dirname(r['plan_file']) == {d!r}, r\n"
                "tools = asyncio.run(S.mcp.list_tools())\n"
                "assert [t.name for t in tools] == ['classic_planner', 'numeric_planner'], tools\n"
                "assert all('plan_file' in t.description for t in tools)\n"
                f"e = S.classic_planner('(define (domain broken))', {PROBLEM!r})\n"
                "assert e.get('error') is True and 'plan_file' not in e, e\n"
            )
            env = dict(os.environ, PDDL_PLAN_BY_REFERENCE="1", PDDL_PLAN_DIR=d)
            rc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
            assert rc.returncode == 0, f"by-reference subprocess failed: {rc.stderr.strip()[-600:]}"
    test("by-reference mode (PDDL_PLAN_BY_REFERENCE): plan file, no plan text, no save_plan",
         test_by_reference_mode)

    def test_normal_mode_keeps_plan_text():
        result = classic_planner(DOMAIN, PROBLEM)
        assert "plan" in result and "plan_file" not in result, result
    test("default mode still returns the plan text", test_normal_mode_keeps_plan_text)

    def test_env_var_invalid_raises():
        code = (
            "import sys\n"
            f"sys.path.insert(0, {str(SERVER_DIR)!r})\n"
            "import solver_server\n"
        )
        env = dict(os.environ, PDDL_TIMEOUT="abc")
        rc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
        assert rc.returncode != 0, "Import should fail on non-integer PDDL_TIMEOUT"
        assert "PDDL_TIMEOUT" in rc.stderr, f"ValueError should name PDDL_TIMEOUT: {rc.stderr.strip()}"
        assert "ValueError" in rc.stderr, f"Expected ValueError, got: {rc.stderr.strip()}"
    test("env-var invalid int raises ValueError naming the var", test_env_var_invalid_raises)

    def test_no_stdout_pollution():
        # Regression: unified_planning.engines.factory writes a credits banner to
        # sys.stdout by default, which corrupts the MCP stdio JSONRPC channel.
        # The server suppresses this via get_environment().credits_stream = None.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = classic_planner(DOMAIN, PROBLEM)
            _ = numeric_planner(NUMERIC_DOMAIN, NUMERIC_PROBLEM)
        assert "error" not in result, result
        captured = buf.getvalue()
        assert captured == "", \
            f"Planner call wrote to stdout (would corrupt MCP JSONRPC): {captured!r}"
    test("planners leave stdout clean (no MCP pollution)", test_no_stdout_pollution)

    def test_java_version_parser():
        from solver_server import _parse_java_version_output as p
        # Java 9+: leading major matches the language version.
        assert p('openjdk version "17.0.2" 2022-01-18') == 17
        assert p('openjdk version "21" 2023-09-19') == 21
        assert p('openjdk version "11.0.16" 2022-07-19') == 11
        # Pre-Java-9: "1.8.0_xyz" → caller sees 8, not 1.
        assert p('java version "1.8.0_321"') == 8
        assert p('') is None
        assert p('something irrelevant') is None
    test("Java version parser handles 8/11/17/21 stderr formats",
         test_java_version_parser)

    def test_discover_java_home_contract():
        # Contract: _discover_java_home returns either None (PATH java already
        # works at >=17, OR nothing usable found) or a path whose bin/java is
        # a working JDK >= MIN_JAVA_MAJOR. Verifies the returned path's
        # eligibility end-to-end without depending on filesystem-shape
        # assumptions about where JDKs live.
        from solver_server import (
            _discover_java_home, _parse_java_version_output, MIN_JAVA_MAJOR,
        )
        result = _discover_java_home()
        if result is None:
            return  # no mutation needed / nothing found — both valid
        java_bin = os.path.join(result, "bin", "java")
        assert os.path.isfile(java_bin), \
            f"_discover_java_home returned path missing bin/java: {java_bin}"
        rc = subprocess.run(
            [java_bin, "-version"], capture_output=True, text=True, timeout=2,
        )
        assert rc.returncode == 0, \
            f"java -version failed for discovered JAVA_HOME: {rc.stderr!r}"
        major = _parse_java_version_output((rc.stderr or "") + (rc.stdout or ""))
        assert major is not None and major >= MIN_JAVA_MAJOR, \
            f"Discovered Java is {major}, must be >= {MIN_JAVA_MAJOR}"
    test("_discover_java_home only returns paths to working JDKs >= 17",
         test_discover_java_home_contract)

    def test_classic_planner_no_cwd_pollution():
        # Regression: Fast Downward writes `output.sas` to CWD. The server must pin
        # CWD to its request-scoped temp dir so solves work in read-only envs
        # (e.g., Antigravity container) and do not leave cruft in the caller's CWD.
        stale = os.path.join(os.getcwd(), "output.sas")
        if os.path.exists(stale):
            os.remove(stale)
        result = classic_planner(DOMAIN, PROBLEM)
        assert "error" not in result, result
        assert not os.path.exists(stale), \
            "classic_planner left output.sas in CWD — solver not chdir'ing into its request dir"
    test("classic_planner leaves CWD clean", test_classic_planner_no_cwd_pollution)

    # -----------------------------------------------------------------------
    # FastMCP wrapper tests — exercise mcp.call_tool so pydantic ValidationError
    # flows through Tool.run -> ToolError and our subclass converts it to a
    # structured payload. Bare-function tests above bypass FastMCP.
    # -----------------------------------------------------------------------
    import asyncio
    import json as _json
    from solver_server import mcp
    from mcp.types import CallToolResult

    def _call(tool_name, arguments):
        return asyncio.run(mcp.call_tool(tool_name, arguments))

    def _assert_structured_arg_error(result, *, tool, expected_missing, expected_supplied):
        assert isinstance(result, CallToolResult), f"expected CallToolResult, got {type(result).__name__}"
        assert result.isError is True, f"expected isError=True, got {result.isError}"
        text = result.content[0].text
        payload = _json.loads(text)
        assert payload.get("error") is True, payload
        assert payload.get("errcode") == "missing_required_arg", payload
        assert payload.get("tool") == tool, payload
        for m in expected_missing:
            assert m in payload["missing"], f"{m!r} not in missing: {payload['missing']}"
            assert m in payload["required"], f"{m!r} not in required: {payload['required']}"
        for s in expected_supplied:
            assert s in payload["supplied"], f"{s!r} not in supplied: {payload['supplied']}"
        assert isinstance(payload.get("message"), str) and payload["message"], payload

    def test_wrapper_classic_planner_missing_problem():
        result = _call("classic_planner", {"domain": DOMAIN})
        _assert_structured_arg_error(
            result,
            tool="classic_planner",
            expected_missing=["problem"],
            expected_supplied=["domain"],
        )
    test("wrapper: classic_planner missing problem → structured payload", test_wrapper_classic_planner_missing_problem)

    def test_wrapper_numeric_planner_missing_problem():
        result = _call("numeric_planner", {"domain": NUMERIC_DOMAIN})
        _assert_structured_arg_error(
            result,
            tool="numeric_planner",
            expected_missing=["problem"],
            expected_supplied=["domain"],
        )
    test("wrapper: numeric_planner missing problem → structured payload", test_wrapper_numeric_planner_missing_problem)

    def test_wrapper_save_plan_missing_plan():
        result = _call("save_plan", {"name": "test"})
        _assert_structured_arg_error(
            result,
            tool="save_plan",
            expected_missing=["plan"],
            expected_supplied=["name"],
        )
    test("wrapper: save_plan missing plan → structured payload", test_wrapper_save_plan_missing_plan)

    print(f"\n{passed + failed} tests: {passed} passed, {failed} failed")
    if failed:
        print(f"\n{RED}Tests failed.{NC}")
        return 1
    print(f"\n{GREEN}All tests passed.{NC}")
    return 0


def main() -> int:
    if "--in-venv" in sys.argv:
        return run_test_body()
    # Always re-exec into the venv python. Comparing sys.executable to
    # venv_python is unreliable: uv-created venvs symlink to the host python,
    # so the paths look equal under .resolve() even though sys.path / the
    # active site-packages are not the venv's.
    venv_python = ensure_venv()
    os.execv(str(venv_python), [str(venv_python), __file__, "--in-venv"])


if __name__ == "__main__":
    sys.exit(main())
