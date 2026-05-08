"""Integration tests for the Godot MCP server.

Spins up the server as a subprocess, connects via the MCP Python client
(the same protocol OpenCode uses), and exercises every tool end-to-end.

Usage:
    .venv/bin/python test_mcp_godot.py
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import sys
import tempfile
import textwrap
from pathlib import Path

import mcp.types as types
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SERVER_SCRIPT = Path(__file__).with_name("godot_mcp_server.py")
PASS = "\033[92m✓\033[0m"
FAIL = "\033[91m✗\033[0m"
SKIP = "\033[93m○\033[0m"

# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------


def _make_mock_godot(root: Path) -> Path:
    """Create a tiny shell script that pretends to be Godot.

    - ``--check-only``  → always exit 0 (valid syntax)
    - ``--headless``    → exit 0, emit a banner to stderr
    - anything else     → exit 0
    """
    mock = root / "mock_godot"
    mock.write_text(
        textwrap.dedent("""\
        #!/bin/sh
        # Simulate Godot CLI
        case "$*" in
          *--check-only*)
            # syntax check — always pass
            exit 0
            ;;
          *--headless*)
            # scene run — emit engine banner + exit 0
            echo "Godot Engine v4.3.stable (mock)" >&2
            exit 0
            ;;
          *)
            exit 0
            ;;
        esac
        """)
    )
    mock.chmod(stat.S_IRWXU)
    return mock


def _make_test_project(root: Path) -> None:
    """Scaffold a minimal Godot project for testing."""
    # project.godot
    (root / "project.godot").write_text(
        textwrap.dedent("""\
        [application]
        config/name="MCP Test Project"
        run/main_scene="res://scenes/main.tscn"

        [autoload]
        GameManager="*res://autoload/game.gd"
        """)
    )

    # Scene
    scenes = root / "scenes"
    scenes.mkdir()
    (scenes / "main.tscn").write_text(
        textwrap.dedent("""\
        [gd_scene load_steps=2 format=3]

        [ext_resource type="Script" path="res://scenes/main.gd" id="1"]

        [node name="Main" type="Node2D"]
        script = ExtResource("1")

        [node name="Player" type="CharacterBody2D" parent="." groups=["player","actors"]]

        [node name="Enemy" type="CharacterBody2D" parent="." groups=["enemies","actors"]]
        """)
    )

    # Scripts
    (scenes / "main.gd").write_text(
        textwrap.dedent("""\
        extends Node2D

        signal level_ready(level_num: int)

        func _ready():
            print("Main scene ready")
            level_ready.emit(1)
        """)
    )

    player = root / "player"
    player.mkdir()
    (player / "player.gd").write_text(
        textwrap.dedent("""\
        class_name Player
        extends CharacterBody2D

        signal health_changed(new_hp: int)
        signal died()

        @export var speed: float = 200.0
        var health: int = 100

        func _physics_process(_delta):
            var dir = Input.get_axis("left", "right")
            velocity.x = dir * speed
            move_and_slide()

        func take_damage(amount: int):
            health -= amount
            health_changed.emit(health)
            if health <= 0:
                died.emit()
        """)
    )

    autoload = root / "autoload"
    autoload.mkdir()
    (autoload / "game.gd").write_text(
        textwrap.dedent("""\
        extends Node

        var score: int = 0

        func add_score(points: int):
            score += points
        """)
    )


# ---------------------------------------------------------------------------
# Test runner
# ---------------------------------------------------------------------------

_results: list[tuple[str, bool, str]] = []


def _report(name: str, passed: bool, detail: str = "") -> None:
    _results.append((name, passed, detail))
    icon = PASS if passed else FAIL
    suffix = f" — {detail}" if detail else ""
    print(f"  {icon} {name}{suffix}")


async def _run_tests() -> None:
    """Connect to the server and run every test."""

    # ------------------------------------------------------------------
    # Setup: temp project + mock godot
    # ------------------------------------------------------------------
    tmp = Path(tempfile.mkdtemp(prefix="mcp_godot_test_"))
    _make_test_project(tmp)
    mock_godot = _make_mock_godot(tmp)

    env = {
        "GODOT_BIN": str(mock_godot),
        "GODOT_PROJECT_PATH": str(tmp),
    }

    server_params = StdioServerParameters(
        command=sys.executable,
        args=[str(SERVER_SCRIPT)],
        env={**os.environ, **env},
    )

    print(f"\n{'='*60}")
    print(f" Godot MCP Server — Integration Tests")
    print(f" Project : {tmp}")
    print(f" Server  : {SERVER_SCRIPT.name}")
    print(f"{'='*60}\n")

    try:
        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()

                # ----------------------------------------------------------
                # 1. Ping — list tools
                # ----------------------------------------------------------
                print("[1] Server ping / list tools")
                tools_resp = await session.list_tools()
                tool_names = sorted(t.name for t in tools_resp.tools)
                expected = sorted([
                    "run_scene", "get_project_structure", "read_gdscript",
                    "write_gdscript", "edit_gdscript", "inspect_project",
                    "debug_scene", "get_godot_docs",
                ])
                _report(
                    "All 8 tools registered",
                    tool_names == expected,
                    f"got {len(tool_names)} tools",
                )

                # ----------------------------------------------------------
                # 2. Read a .gd file
                # ----------------------------------------------------------
                print("\n[2] Read GDScript file")
                read_result = await session.call_tool(
                    "read_gdscript",
                    arguments={"file_path": "player/player.gd"},
                )
                read_text = _text(read_result)
                _report(
                    "read_gdscript returns content",
                    "class_name Player" in read_text and "func take_damage" in read_text,
                    f"{len(read_text)} chars",
                )

                # read non-existent file
                bad_read = await session.call_tool(
                    "read_gdscript",
                    arguments={"file_path": "does/not/exist.gd"},
                )
                _report(
                    "read_gdscript errors on missing file",
                    "not found" in _text(bad_read).lower() or "error" in _text(bad_read).lower(),
                )

                # ----------------------------------------------------------
                # 3. Write a temporary .gd file
                # ----------------------------------------------------------
                print("\n[3] Write temporary GDScript")
                new_code = textwrap.dedent("""\
                extends Node

                func hello():
                    print("Hello from test!")
                """)
                write_result = await session.call_tool(
                    "write_gdscript",
                    arguments={
                        "file_path": "tests/_temp_script.gd",
                        "content": new_code,
                    },
                )
                write_text = _text(write_result)
                temp_file = tmp / "tests" / "_temp_script.gd"
                _report(
                    "write_gdscript creates file",
                    temp_file.exists() and "Written" in write_text,
                    write_text.strip()[:60],
                )
                _report(
                    "Written content matches",
                    temp_file.read_text() == new_code,
                )

                # ----------------------------------------------------------
                # 4. Run scene and check return
                # ----------------------------------------------------------
                print("\n[4] Run scene (headless)")
                run_result = await session.call_tool(
                    "run_scene",
                    arguments={"scene": "scenes/main.tscn"},
                )
                run_data = _json(run_result)
                _report(
                    "run_scene returns success",
                    run_data.get("success") is True,
                    f"exit_code={run_data.get('exit_code')}",
                )
                _report(
                    "run_scene contains scene path",
                    run_data.get("scene") == "res://scenes/main.tscn",
                )

                # ----------------------------------------------------------
                # 5. Inspect project
                # ----------------------------------------------------------
                print("\n[5] Inspect project structure")
                insp_result = await session.call_tool(
                    "inspect_project",
                    arguments={},
                )
                insp = _json(insp_result)
                _report(
                    "inspect_project success",
                    insp.get("success") is True,
                )
                _report(
                    "Found project name",
                    insp.get("project_name") == "MCP Test Project",
                )
                _report(
                    "Detected autoloads",
                    len(insp.get("autoloads", [])) >= 1,
                    f"{len(insp.get('autoloads', []))} autoload(s)",
                )
                _report(
                    "Detected scenes",
                    insp.get("summary", {}).get("scene_count", 0) >= 1,
                )
                _report(
                    "Detected scripts",
                    insp.get("summary", {}).get("script_count", 0) >= 3,
                    f"{insp.get('summary', {}).get('script_count', 0)} scripts",
                )
                _report(
                    "Detected groups",
                    len(insp.get("summary", {}).get("all_groups", [])) >= 2,
                    insp.get("summary", {}).get("all_groups", []),
                )

                # Verify signal parsing
                player_scripts = [
                    s for s in insp.get("scripts", [])
                    if s.get("class_name") == "Player"
                ]
                if player_scripts:
                    sigs = [s["name"] for s in player_scripts[0].get("signals", [])]
                    _report(
                        "Parsed Player signals",
                        "health_changed" in sigs and "died" in sigs,
                        sigs,
                    )
                else:
                    _report("Parsed Player signals", False, "Player script not found")

                # ----------------------------------------------------------
                # 6. Edit_gdscript (dry_run)
                # ----------------------------------------------------------
                print("\n[6] Edit GDScript (dry_run)")
                edit_result = await session.call_tool(
                    "edit_gdscript",
                    arguments={
                        "file_path": "player/player.gd",
                        "old_text": "var health: int = 100",
                        "new_text": "var health: int = 200",
                        "instruction": "double starting health",
                        "dry_run": True,
                    },
                )
                edit_data = _json(edit_result)
                _report(
                    "edit_gdscript dry_run succeeds",
                    edit_data.get("success") is True,
                )
                _report(
                    "edit_gdscript dry_run does not save",
                    edit_data.get("saved") is False,
                )
                _report(
                    "edit_gdscript produces diff",
                    "200" in edit_data.get("diff", ""),
                )
                # Verify file untouched
                original = (tmp / "player" / "player.gd").read_text()
                _report(
                    "Original file unchanged after dry_run",
                    "var health: int = 100" in original and "var health: int = 200" not in original,
                )

                # ----------------------------------------------------------
                # 7. Get Godot docs (online — skip if no network)
                # ----------------------------------------------------------
                print("\n[7] Get Godot docs (online)")
                try:
                    docs_result = await session.call_tool(
                        "get_godot_docs",
                        arguments={"class_name": "Node", "section": "Description"},
                    )
                    docs_text = _text(docs_result)
                    has_content = len(docs_text) > 50 and "error" not in docs_text.lower()[:30]
                    _report(
                        "get_godot_docs returns content",
                        has_content,
                        f"{len(docs_text)} chars",
                    )
                except Exception as exc:
                    _report("get_godot_docs returns content", False, str(exc)[:60])

                # ----------------------------------------------------------
                # 8. Edge cases
                # ----------------------------------------------------------
                print("\n[8] Edge cases")

                # path traversal
                trav = await session.call_tool(
                    "read_gdscript",
                    arguments={"file_path": "../../../etc/passwd"},
                )
                _report(
                    "Blocks path traversal",
                    "traversal" in _text(trav).lower() or "error" in _text(trav).lower(),
                )

                # wrong extension
                ext = await session.call_tool(
                    "write_gdscript",
                    arguments={"file_path": "bad.txt", "content": "x"},
                )
                _report(
                    "Rejects non-.gd extension",
                    ".gd" in _text(ext).lower() or "error" in _text(ext).lower(),
                )

                # get_project_structure
                tree = await session.call_tool(
                    "get_project_structure",
                    arguments={},
                )
                tree_data = _json(tree) if _text(tree).startswith("{") else None
                if tree_data and "name" in tree_data:
                    _report(
                        "get_project_structure returns tree",
                        tree_data.get("type") == "dir",
                    )
                else:
                    _report(
                        "get_project_structure returns tree",
                        "name" in _text(tree),
                    )

    finally:
        # ------------------------------------------------------------------
        # Cleanup
        # ------------------------------------------------------------------
        print(f"\n{'='*60}")
        print(" Cleanup")
        print(f"{'='*60}")
        shutil.rmtree(tmp, ignore_errors=True)
        _report("Temp project removed", not tmp.exists(), str(tmp))

    # ----------------------------------------------------------------------
    # Summary
    # ----------------------------------------------------------------------
    passed = sum(1 for _, ok, _ in _results if ok)
    failed = sum(1 for _, ok, _ in _results if not ok)
    total = len(_results)

    print(f"\n{'='*60}")
    print(f" Results: {passed}/{total} passed", end="")
    if failed:
        print(f", {FAIL} {failed} failed")
    else:
        print()
    print(f"{'='*60}\n")

    if failed:
        print("Failed tests:")
        for name, ok, detail in _results:
            if not ok:
                print(f"  {FAIL} {name} — {detail}")
        print()

    sys.exit(0 if not failed else 1)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _text(result) -> str:
    """Extract text from an MCP CallToolResult."""
    if result.content and isinstance(result.content[0], types.TextContent):
        return result.content[0].text
    return str(result)


def _json(result) -> dict:
    """Extract and parse JSON from an MCP CallToolResult."""
    txt = _text(result)
    try:
        return json.loads(txt)
    except json.JSONDecodeError:
        return {"_raw": txt}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    asyncio.run(_run_tests())
