"""MCP server for Godot Engine — exposes GDScript & project tools via stdio."""

from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
import tempfile
import configparser
from pathlib import Path

import httpx
from mcp.server.fastmcp import FastMCP

mcp = FastMCP(
    "Godot MCP",
    instructions=(
        "Tools for interacting with Godot Engine projects: "
        "run scenes, explore project structure, read/write GDScript, "
        "and fetch class documentation."
    ),
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

GODOT_CLASSDB_URL = (
    "https://raw.githubusercontent.com/godotengine/godot-docs/master/classes/class_{name}.rst"
)

# Well-known Godot executable names / common paths
_GODOT_CANDIDATES = [
    "godot",
    "godot4",
    "godot4.exe",
    "/usr/bin/godot",
    "/usr/local/bin/godot",
    "/snap/bin/godot",
    "C:/Program Files/Godot/Godot.exe",
    "C:/Program Files (x86)/Godot/Godot.exe",
]


def _find_godot() -> str:
    """Return the path to the Godot executable, or raise."""
    # 1) explicit env var (GODOT_BIN preferred, GODOT_PATH as fallback)
    env = os.environ.get("GODOT_BIN") or os.environ.get("GODOT_PATH")
    if env and Path(env).exists():
        return env
    # 2) shutil.which
    import shutil

    for name in ("godot", "godot4", "godot4.exe"):
        found = shutil.which(name)
        if found:
            return found
    # 3) known paths
    for p in _GODOT_CANDIDATES:
        if Path(p).exists():
            return p
    raise FileNotFoundError(
        "Godot executable not found. Set the GODOT_BIN environment variable "
        "or make sure `godot` is on your PATH."
    )


def _validate_project_dir(project_dir: str) -> Path:
    """Return a resolved Path and ensure it contains a project.godot file.

    If *project_dir* is empty, falls back to the GODOT_PROJECT_PATH env var.
    """
    if not project_dir:
        project_dir = os.environ.get("GODOT_PROJECT_PATH", "")
    if not project_dir:
        raise ValueError(
            "No project directory provided and GODOT_PROJECT_PATH is not set."
        )
    p = Path(project_dir).resolve()
    if not (p / "project.godot").is_file():
        raise ValueError(
            f"No project.godot found in {p}. "
            "Please provide the root directory of a Godot project."
        )
    return p


def _safe_resolve(base: Path, relative: str) -> Path:
    """Resolve *relative* under *base*, preventing directory traversal."""
    target = (base / relative).resolve()
    if not str(target).startswith(str(base)):
        raise ValueError(f"Path traversal detected: {relative}")
    return target


def _apply_edit(source: str, old_text: str, new_text: str) -> str:
    """Apply a search/replace edit on *source*.

    If *old_text* is empty, *new_text* is appended at the end.
    Raises ValueError when *old_text* is non-empty but not found.
    """
    if not old_text:
        # Append mode
        if source and not source.endswith("\n"):
            source += "\n"
        return source + new_text

    occurrences = source.count(old_text)
    if occurrences == 0:
        raise ValueError(
            "old_text not found in file. Make sure the text matches "
            "exactly (including indentation and whitespace)."
        )
    if occurrences > 1:
        raise ValueError(
            f"old_text matches {occurrences} times — provide more context "
            "to make it unique."
        )
    return source.replace(old_text, new_text, 1)


def _check_gdscript_syntax(godot: str, project_dir: Path, file_path: str) -> dict:
    """Validate a .gd file with Godot's --check-only flag.

    Returns {"valid": bool, "errors": list[dict], "stderr": str}.
    """
    cmd = [godot, "--headless", "--check-only", "--path", str(project_dir), file_path]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=15,
            cwd=str(project_dir),
        )
        stderr = proc.stderr.strip()
        errors = _parse_gdscript_errors(stderr) if stderr else []
        # Godot exits 0 on success; some builds exit 0 even with errors,
        # so also check stderr for error patterns.
        valid = proc.returncode == 0 and not errors
        return {"valid": valid, "errors": errors, "stderr": stderr}

    except FileNotFoundError:
        # --check-only not supported by this Godot build — fall back
        pass
    except subprocess.TimeoutExpired:
        return {
            "valid": False,
            "errors": [{"type": "ERROR", "message": "Syntax check timed out"}],
            "stderr": "Timed out after 15s",
        }

    # Fallback: validate by creating a temporary scene that loads the script
    return _check_gdscript_via_scene(godot, project_dir, file_path)


def _check_gdscript_via_scene(godot: str, project_dir: Path, file_path: str) -> dict:
    """Fallback syntax check: load the script via a temporary scene."""
    abs_script = (project_dir / file_path).resolve()
    # Build a minimal .tscn that references the script
    tscn_content = (
        '[gd_scene load_steps=2 format=3]\n'
        f'[ext_resource type="Script" path="res://{file_path}" id="1"]\n'
        '[node name="SyntaxCheck" type="Node"]\n'
        'script = ExtResource("1")\n'
    )
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".tscn", dir=str(project_dir), delete=False
    ) as tmp:
        tmp.write(tscn_content)
        tmp_path = tmp.name

    try:
        # Make path relative to project for res://
        rel_tmp = Path(tmp_path).relative_to(project_dir)
        cmd = [godot, "--headless", "--path", str(project_dir), f"res://{rel_tmp}"]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=15,
            cwd=str(project_dir),
        )
        stderr = proc.stderr.strip()
        errors = _parse_gdscript_errors(stderr) if stderr else []
        valid = proc.returncode == 0 and not errors
        return {"valid": valid, "errors": errors, "stderr": stderr}
    except subprocess.TimeoutExpired:
        return {
            "valid": False,
            "errors": [{"type": "ERROR", "message": "Syntax check timed out"}],
            "stderr": "Timed out after 15s",
        }
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _compute_diff(original: str, modified: str, file_label: str) -> str:
    """Return a unified diff between two strings."""
    return "".join(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            modified.splitlines(keepends=True),
            fromfile=f"a/{file_label}",
            tofile=f"b/{file_label}",
            lineterm="",
        )
    )


# ---------------------------------------------------------------------------
# Tool: run_scene
# ---------------------------------------------------------------------------

_RUN_SCENE_TIMEOUT = 30

# Patterns used to extract structured GDScript / engine errors from stderr
_ERROR_PATTERNS = (
    "SCRIPT ERROR",
    "Parse Error",
    "Runtime error",
    "Cannot open file",
    "No loader found for resource",
    "Cannot load resource",
    "Invalid call",
    "Invalid operands",
    "Condition \"",
)


def _parse_gdscript_errors(stderr: str) -> list[dict[str, str]]:
    """Extract GDScript / engine error blocks from Godot stderr output.

    Each error is returned as a dict with optional keys:
      - type    : e.g. "SCRIPT ERROR", "Parse Error"
      - message : human-readable description
      - file    : source .gd path (if found)
      - line    : line number (if found)
    """
    errors: list[dict[str, str]] = []
    lines = stderr.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        # Detect the start of an error block
        is_error = any(pat in line for pat in _ERROR_PATTERNS)
        if is_error:
            block: list[str] = [line]
            # Collect continuation lines (indented or empty) until next
            # non-indented, non-empty line that doesn't look like a trace
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                if nxt == "" or nxt.startswith(" ") or nxt.startswith("\t") or "at:" in nxt.lower():
                    block.append(nxt)
                    j += 1
                else:
                    break
            errors.append(_parse_single_error(block))
            i = j
        else:
            i += 1
    return errors


def _parse_single_error(block: list[str]) -> dict[str, str]:
    """Turn one raw error block into a structured dict."""
    text = "\n".join(block)
    entry: dict[str, str] = {"raw": text.strip()}

    # Type
    for pat in _ERROR_PATTERNS:
        if pat in block[0]:
            entry["type"] = pat
            break
    else:
        entry["type"] = "ERROR"

    # Message — first line after the type marker
    msg = block[0]
    for marker in ("SCRIPT ERROR:", "Parse Error:", "Runtime error:"):
        if marker in msg:
            msg = msg.split(marker, 1)[1].strip()
            break
    entry["message"] = msg

    # File + line from "at: path(line)" or "res://path:line"
    for bline in block:
        # Godot 4 style: res://script.gd:42
        import re
        m = re.search(r"(res://[\w/.\-]+\.gd):(\d+)", bline)
        if m:
            entry["file"] = m.group(1)
            entry["line"] = m.group(2)
            break
        # Godot 3 style: at: res://script.gd:42
        m = re.search(r"at:\s*(res://[\w/.\-]+\.gd):(\d+)", bline)
        if m:
            entry["file"] = m.group(1)
            entry["line"] = m.group(2)
            break

    return entry


@mcp.tool()
def run_scene(scene: str, project_dir: str = "") -> str:
    """Launch a Godot scene in headless mode and return structured output.

    Runs:  godot --headless --path <project_dir> res://<scene>

    Args:
        scene: Relative path to the .tscn file inside the project
               (e.g. "scenes/main.tscn" or "res://scenes/main.tscn").
        project_dir: Absolute path to the Godot project root.
                     Falls back to GODOT_PROJECT_PATH env var if empty.

    Returns:
        A JSON string with the following structure:
        {
          "success": bool,
          "scene": "res://...",
          "exit_code": int,
          "stdout": "...",
          "stderr": "...",
          "errors": [ {"type": "...", "message": "...", "file": "...", "line": "..."} ],
          "timed_out": false
        }
    """
    # --- resolve project root ---
    try:
        root = _validate_project_dir(project_dir)
    except ValueError as exc:
        return json.dumps({"success": False, "error": str(exc)})

    # --- normalise scene path ---
    scene_clean = scene
    if scene_clean.startswith("res://"):
        scene_clean = scene_clean[len("res://"):]
    scene_clean = scene_clean.strip("/")

    if not scene_clean:
        return json.dumps({"success": False, "error": "No scene path provided."})
    if not scene_clean.endswith(".tscn"):
        return json.dumps({"success": False, "error": f"'{scene}' is not a .tscn file."})

    scene_path = _safe_resolve(root, scene_clean)
    if not scene_path.is_file():
        return json.dumps({
            "success": False,
            "error": f"Scene file not found: {scene_path}",
            "resolved_path": str(scene_path),
        })

    # --- find Godot executable ---
    try:
        godot = _find_godot()
    except FileNotFoundError as exc:
        return json.dumps({"success": False, "error": str(exc)})

    # --- build command ---
    res_scene = f"res://{scene_clean}"
    cmd = [godot, "--headless", "--path", str(root), res_scene]

    # --- execute ---
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=_RUN_SCENE_TIMEOUT,
            cwd=str(root),
        )
        stdout = proc.stdout.strip()
        stderr = proc.stderr.strip()
        errors = _parse_gdscript_errors(stderr) if stderr else []

        return json.dumps({
            "success": proc.returncode == 0 and not errors,
            "scene": res_scene,
            "exit_code": proc.returncode,
            "stdout": stdout,
            "stderr": stderr,
            "errors": errors,
            "timed_out": False,
        }, ensure_ascii=False, indent=2)

    except subprocess.TimeoutExpired:
        return json.dumps({
            "success": False,
            "scene": res_scene,
            "exit_code": -1,
            "stdout": "",
            "stderr": f"Process timed out after {_RUN_SCENE_TIMEOUT}s",
            "errors": [],
            "timed_out": True,
        }, ensure_ascii=False, indent=2)

    except Exception as exc:
        return json.dumps({
            "success": False,
            "scene": res_scene,
            "exit_code": -1,
            "stdout": "",
            "stderr": str(exc),
            "errors": [],
            "timed_out": False,
        }, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Tool: get_project_structure
# ---------------------------------------------------------------------------

_IGNORED_DIRS = {".godot", ".git", "__pycache__", ".import", ".mono"}
_EXTENSIONS = {
    ".gd", ".tscn", ".tres", ".cfg", ".gdshader", ".gdextension",
    ".json", ".toml", ".import", ".png", ".svg", ".wav", ".ogg", ".mp3",
}


@mcp.tool()
def get_project_structure(project_dir: str = "", max_depth: int = 6) -> str:
    """Return the file tree of a Godot project as a JSON structure.

    Args:
        project_dir: Absolute path to the Godot project root.
                     Falls back to GODOT_PROJECT_PATH env var if empty.
        max_depth: Maximum directory depth to traverse (default 6).

    Returns:
        A JSON string representing the project tree. Each node has
        "name", "type" ("file"|"dir"), and optionally "children".
    """
    root = _validate_project_dir(project_dir)

    def _walk(path: Path, depth: int) -> dict | None:
        if depth > max_depth:
            return None
        if path.name.startswith(".") and path.name in _IGNORED_DIRS:
            return None
        if path.is_dir():
            if path.name in _IGNORED_DIRS:
                return None
            children: list[dict] = []
            try:
                entries = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name))
            except PermissionError:
                return None
            for entry in entries:
                child = _walk(entry, depth + 1)
                if child is not None:
                    children.append(child)
            return {"name": path.name, "type": "dir", "children": children}
        else:
            if path.suffix and path.suffix not in _EXTENSIONS:
                return None
            return {"name": path.name, "type": "file"}

    tree = _walk(root, 0)
    return json.dumps(tree, indent=2, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Tool: read_gdscript
# ---------------------------------------------------------------------------


@mcp.tool()
def read_gdscript(project_dir: str = "", file_path: str = "") -> str:
    """Read the contents of a .gd (GDScript) file.

    Args:
        project_dir: Absolute path to the Godot project root.
                     Falls back to GODOT_PROJECT_PATH env var if empty.
        file_path: Relative path to the .gd file (e.g. "player/player.gd").

    Returns:
        The full text content of the file.
    """
    root = _validate_project_dir(project_dir)
    target = _safe_resolve(root, file_path)
    if not target.suffix == ".gd":
        return f"Error: {file_path} is not a .gd file."
    if not target.is_file():
        return f"Error: file not found at {target}"
    try:
        return target.read_text(encoding="utf-8")
    except Exception as exc:
        return f"Error reading file: {exc}"


# ---------------------------------------------------------------------------
# Tool: write_gdscript
# ---------------------------------------------------------------------------


@mcp.tool()
def write_gdscript(project_dir: str = "", file_path: str = "", content: str = "") -> str:
    """Write or overwrite a .gd (GDScript) file.

    Creates parent directories if they do not exist.

    Args:
        project_dir: Absolute path to the Godot project root.
                     Falls back to GODOT_PROJECT_PATH env var if empty.
        file_path: Relative path to the .gd file (e.g. "player/player.gd").
        content: The full GDScript source to write.

    Returns:
        A confirmation message with the absolute path written.
    """
    root = _validate_project_dir(project_dir)
    target = _safe_resolve(root, file_path)
    if not target.suffix == ".gd":
        return f"Error: {file_path} must have a .gd extension."
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"Written {len(content)} characters to {target}"
    except Exception as exc:
        return f"Error writing file: {exc}"


# ---------------------------------------------------------------------------
# Tool: edit_gdscript
# ---------------------------------------------------------------------------

_EDIT_TIMEOUT = 15


@mcp.tool()
def edit_gdscript(
    file_path: str,
    old_text: str,
    new_text: str,
    instruction: str = "",
    project_dir: str = "",
    dry_run: bool = False,
) -> str:
    """Edit a GDScript file using search/replace, validate syntax, then save.

    The edit is applied as a single string replacement: every occurrence of
    *old_text* is replaced by *new_text*.  If *old_text* is empty, *new_text*
    is appended at the end of the file (useful for adding new functions).

    After applying the edit the modified source is validated with
    ``godot --check-only``.  If the check fails the file is **not** saved
    and the syntax errors are returned instead.

    Args:
        file_path: Relative path to the .gd file (e.g. "player/player.gd").
        old_text: Exact text to search for in the current file content.
                  Must match uniquely.  Leave empty to append.
        new_text: Replacement text (or text to append when old_text is empty).
        instruction: Natural-language description of what this edit does
                     (kept for logging / context — does not affect the edit).
        project_dir: Absolute path to the Godot project root.
                     Falls back to GODOT_PROJECT_PATH env var if empty.
        dry_run: If true, preview the edit and validate syntax without
                 writing the file.  Returns the unified diff and check result.

    Returns:
        A JSON string:
        {
          "success": true,
          "file": "player/player.gd",
          "instruction": "add jump() method",
          "diff": "@@ ... @@",
          "syntax_valid": true,
          "syntax_errors": [],
          "saved": true          // false when dry_run or syntax failed
        }
    """
    # --- resolve project + file ---
    try:
        root = _validate_project_dir(project_dir)
    except ValueError as exc:
        return json.dumps({"success": False, "error": str(exc)})

    try:
        target = _safe_resolve(root, file_path)
    except ValueError as exc:
        return json.dumps({"success": False, "error": str(exc)})

    if not file_path.endswith(".gd"):
        return json.dumps({"success": False, "error": f"'{file_path}' is not a .gd file."})
    if not target.is_file():
        return json.dumps({"success": False, "error": f"File not found: {target}"})

    # --- read current content ---
    try:
        original = target.read_text(encoding="utf-8")
    except Exception as exc:
        return json.dumps({"success": False, "error": f"Read error: {exc}"})

    # --- apply edit ---
    try:
        modified = _apply_edit(original, old_text, new_text)
    except ValueError as exc:
        return json.dumps({"success": False, "error": str(exc)})

    diff = _compute_diff(original, modified, file_path)

    # --- syntax check ---
    try:
        godot = _find_godot()
    except FileNotFoundError as exc:
        return json.dumps({"success": False, "error": str(exc)})

    # Write to a temp file for validation so we don't touch the real one yet
    syntax = {"valid": True, "errors": [], "stderr": ""}
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".gd", dir=target.parent, delete=False
    ) as tmp:
        tmp.write(modified)
        tmp_path = tmp.name

    try:
        rel_tmp = Path(tmp_path).relative_to(root)
        syntax = _check_gdscript_syntax(godot, root, str(rel_tmp))
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    # --- dry_run stops here ---
    if dry_run:
        return json.dumps({
            "success": True,
            "file": file_path,
            "instruction": instruction,
            "diff": diff,
            "syntax_valid": syntax["valid"],
            "syntax_errors": syntax["errors"],
            "syntax_stderr": syntax["stderr"],
            "saved": False,
        }, ensure_ascii=False, indent=2)

    # --- save or reject ---
    if not syntax["valid"]:
        return json.dumps({
            "success": True,
            "file": file_path,
            "instruction": instruction,
            "diff": diff,
            "syntax_valid": False,
            "syntax_errors": syntax["errors"],
            "syntax_stderr": syntax["stderr"],
            "saved": False,
        }, ensure_ascii=False, indent=2)

    try:
        target.write_text(modified, encoding="utf-8")
    except Exception as exc:
        return json.dumps({"success": False, "error": f"Write error: {exc}"})

    return json.dumps({
        "success": True,
        "file": file_path,
        "instruction": instruction,
        "diff": diff,
        "syntax_valid": True,
        "syntax_errors": [],
        "syntax_stderr": "",
        "saved": True,
    }, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Tool: inspect_project  — helpers
# ---------------------------------------------------------------------------


def _parse_gdscript_meta(source: str) -> dict:
    """Extract class_name, extends, and signal declarations from a .gd file."""
    result: dict = {"class_name": None, "extends": None, "signals": []}

    for line in source.splitlines():
        stripped = line.strip()

        # class_name MyClass
        m = re.match(r"^class_name\s+(\w+)", stripped)
        if m:
            result["class_name"] = m.group(1)
            continue

        # extends BaseClass
        m = re.match(r"^extends\s+(\w+)", stripped)
        if m:
            result["extends"] = m.group(1)
            continue

        # signal my_signal
        # signal my_signal()
        # signal my_signal(param: int, flag: bool)
        m = re.match(r"^signal\s+(\w+)\s*(?:\(([^)]*)\))?", stripped)
        if m:
            sig: dict = {"name": m.group(1)}
            params_raw = m.group(2)
            if params_raw and params_raw.strip():
                params = []
                for p in params_raw.split(","):
                    p = p.strip()
                    if ":" in p:
                        pname, ptype = p.split(":", 1)
                        params.append({"name": pname.strip(), "type": ptype.strip()})
                    else:
                        params.append({"name": p})
                sig["params"] = params
            result["signals"].append(sig)

    return result


def _parse_tscn(path: Path, project_root: Path) -> dict:
    """Parse a .tscn file and return scene metadata.

    Godot text scene format (.tscn):
      [gd_scene ...]        — header
      [ext_resource ...]    — external resource references
      [sub_resource ...]    — inline sub-resources
      [node ...]            — node declarations
    """
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return {}

    rel = str(path.relative_to(project_root))
    scene: dict = {"path": f"res://{rel}", "root_node": None, "nodes": [], "groups": set()}

    # Map resource ids to paths for script resolution
    resources: dict[str, str] = {}

    current_section_type = None
    for line in text.splitlines():
        stripped = line.strip()

        # --- section header ---
        m = re.match(r"^\[(\w+)\s+(.*)\]$", stripped)
        if not m:
            continue
        section_type = m.group(1)
        section_body = m.group(2)
        current_section_type = section_type

        if section_type == "gd_scene":
            # Nothing more to extract from the header itself
            continue

        if section_type == "ext_resource":
            # [ext_resource type="Script" path="res://..." id="1"]
            rid = None
            rpath = None
            for kv in re.finditer(r'(\w+)="([^"]*)"', section_body):
                k, v = kv.group(1), kv.group(2)
                if k == "id":
                    rid = v
                elif k == "path":
                    rpath = v
            if rid and rpath:
                resources[rid] = rpath

        if section_type == "node":
            # [node name="Player" type="CharacterBody2D" parent="." groups=["enemies"]]
            node: dict = {}
            for kv in re.finditer(r'(\w+)="([^"]*)"', section_body):
                k, v = kv.group(1), kv.group(2)
                node[k] = v

            # groups are arrays: groups=["g1", "g2"]
            gm = re.search(r'groups=\[([^\]]*)\]', section_body)
            if gm:
                raw_groups = gm.group(1)
                grps = [g.strip().strip('"').strip("'") for g in raw_groups.split(",") if g.strip()]
                node["groups"] = grps
                scene["groups"].update(grps)

            # Resolve script reference
            script_ref = None
            if "script" in node:
                sid = node["script"]
                # node script is stored as ExtResource("id") or just the id
                rid_m = re.search(r'ExtResource\(\s*"([^"]+)"\s*\)', sid)
                if rid_m:
                    script_ref = resources.get(rid_m.group(1))
                elif sid in resources:
                    script_ref = resources.get(sid)
            if script_ref:
                node["script"] = script_ref

            # Root node detection
            if "parent" not in node:
                scene["root_node"] = {
                    "name": node.get("name", ""),
                    "type": node.get("type", "Node"),
                }

            scene["nodes"].append(node)

    scene["groups"] = sorted(scene["groups"])
    return scene


def _parse_project_godot(path: Path) -> dict:
    """Parse project.godot to extract autoloads and project settings."""
    result: dict = {"autoloads": [], "project_name": None, "main_scene": None}

    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return result

    section = None
    for line in text.splitlines():
        stripped = line.strip()

        # Section header
        sm = re.match(r"^\[(.+)\]$", stripped)
        if sm:
            section = sm.group(1).strip()
            continue

        # Key=Value
        if "=" not in stripped or not section:
            continue
        key, _, value = stripped.partition("=")
        key = key.strip()
        value = value.strip().strip('"')

        if section == "application" and key == "config/name":
            result["project_name"] = value

        if section == "application" and key == "run/main_scene":
            result["main_scene"] = value

        if section == "autoload":
            # Format: Name="*res://path/to/script.gd"
            # The leading * means it's a singleton
            singleton = value.startswith("*")
            script_path = value.lstrip("*")
            result["autoloads"].append({
                "name": key,
                "path": script_path,
                "singleton": singleton,
            })

    return result


# ---------------------------------------------------------------------------
# Tool: inspect_project
# ---------------------------------------------------------------------------


@mcp.tool()
def inspect_project(project_dir: str = "") -> str:
    """Analyse a Godot project and return its full architecture as JSON.

    Scans every .tscn scene, every .gd script, project.godot autoloads,
    and groups used across scenes.  The output is designed to be fed to an
    LLM so it can reason about the game structure without reading raw files.

    Args:
        project_dir: Absolute path to the Godot project root.
                     Falls back to GODOT_PROJECT_PATH env var if empty.

    Returns:
        {
          "project_name": "My Game",
          "main_scene": "res://scenes/main.tscn",
          "autoloads": [
            {"name": "GameManager", "path": "res://autoload/game.gd", "singleton": true}
          ],
          "scenes": [
            {
              "path": "res://scenes/main.tscn",
              "root_node": {"name": "Main", "type": "Node2D"},
              "node_count": 12,
              "nodes": [
                {"name": "Player", "type": "CharacterBody2D", "script": "res://player/player.gd", "groups": ["actors"]}
              ],
              "groups": ["actors", "enemies"]
            }
          ],
          "scripts": [
            {
              "path": "res://player/player.gd",
              "class_name": "Player",
              "extends": "CharacterBody2D",
              "signals": [
                {"name": "health_changed", "params": [{"name": "new_health", "type": "int"}]}
              ]
            }
          ],
          "summary": {
            "scene_count": 5,
            "script_count": 8,
            "autoload_count": 2,
            "all_groups": ["actors", "enemies", "ui"]
          }
        }
    """
    # --- resolve project ---
    try:
        root = _validate_project_dir(project_dir)
    except ValueError as exc:
        return json.dumps({"success": False, "error": str(exc)})

    IGNORED = {".godot", ".git", "__pycache__", ".import", ".mono", ".venv"}

    def _should_skip(p: Path) -> bool:
        return any(part in IGNORED for part in p.parts)

    # --- 1. Parse project.godot ---
    proj_godot = _parse_project_godot(root / "project.godot")

    # --- 2. Scan .tscn scenes ---
    scenes: list[dict] = []
    all_groups: set[str] = set()
    for tscn in sorted(root.rglob("*.tscn")):
        if _should_skip(tscn):
            continue
        scene = _parse_tscn(tscn, root)
        if scene:
            scenes.append(scene)
            all_groups.update(scene.get("groups", []))

    # --- 3. Scan .gd scripts ---
    scripts: list[dict] = []
    for gd in sorted(root.rglob("*.gd")):
        if _should_skip(gd):
            continue
        try:
            source = gd.read_text(encoding="utf-8")
        except Exception:
            continue
        meta = _parse_gdscript_meta(source)
        rel = str(gd.relative_to(root))
        scripts.append({
            "path": f"res://{rel}",
            "class_name": meta["class_name"],
            "extends": meta["extends"],
            "signals": meta["signals"],
        })

    # --- 4. Build summary ---
    summary = {
        "scene_count": len(scenes),
        "script_count": len(scripts),
        "autoload_count": len(proj_godot["autoloads"]),
        "all_groups": sorted(all_groups),
    }

    return json.dumps({
        "success": True,
        "project_name": proj_godot["project_name"],
        "main_scene": proj_godot["main_scene"],
        "autoloads": proj_godot["autoloads"],
        "scenes": scenes,
        "scripts": scripts,
        "summary": summary,
    }, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Tool: debug_scene  — helpers
# ---------------------------------------------------------------------------

_DEBUG_SCENE_TIMEOUT = 30

# Extended error patterns for debug mode (superset of _ERROR_PATTERNS)
_DEBUG_ERROR_PATTERNS = (
    "SCRIPT ERROR",
    "Parse Error",
    "Runtime error",
    "Cannot open file",
    "No loader found for resource",
    "Cannot load resource",
    "Invalid call",
    "Invalid operands",
    'Condition "',
    "is not declared in the current scope",
    "The identifier",
    "not found in parent",
    "Invalid get index",
    "Invalid set index",
    "Cannot assign",
    "Cannot connect",
    "does not exist",
    "Type mismatch",
    "Expected",
    "has no signal",
    "Nonexistent function",
    "Invalid operands",
)


def _classify_error(message: str, raw: str) -> str:
    """Return a human-readable error category from the error message."""
    lower = (message + " " + raw).lower()

    checks: list[tuple[str, str]] = [
        # Syntax / parse (check FIRST — most specific)
        ("parse error",                   "syntax_error"),
        ("unexpected token",              "syntax_error"),
        ("expected \":\"",                "syntax_error"),
        # Variable / identifier not declared
        ("not declared in the current scope", "undeclared_variable"),
        ("is not declared",               "undeclared_variable"),
        ("the identifier",                "undeclared_variable"),
        ("not found in parent",           "undeclared_variable"),
        ("nonexistent function",          "undeclared_function"),
        # Node path
        ("invalid get index",             "invalid_node_path"),
        ("invalid set index",             "invalid_node_path"),
        ("no node",                       "invalid_node_path"),
        ("not found",                     "invalid_node_path"),
        ("get index",                     "invalid_node_path"),
        ("set index",                     "invalid_node_path"),
        # Signal
        ("has no signal",                 "signal_error"),
        ("cannot connect",                "signal_error"),
        ("signal",                        "signal_error"),
        # Type
        ("type mismatch",                 "type_mismatch"),
        ("cannot assign",                 "type_mismatch"),
        ("invalid operands",              "type_mismatch"),
        # Generic
        ("expected",                      "type_mismatch"),
        ("invalid call",                  "invalid_call"),
        ("runtime error",                 "runtime_error"),
    ]
    for pattern, category in checks:
        if pattern in lower:
            return category

    return "unknown"


_FIX_SUGGESTIONS: dict[str, str] = {
    "undeclared_variable": (
        "The variable is used but never declared.  Possible fixes:\n"
        "  - Add 'var {var_name}' or 'const {var_name}' at class level.\n"
        "  - Check for typos in the variable name.\n"
        "  - If it comes from another node, use get_node() or @onready."
    ),
    "undeclared_function": (
        "The function does not exist on the target object.  Possible fixes:\n"
        "  - Check the spelling of the function name.\n"
        "  - Verify the target node/script exposes this method.\n"
        "  - If calling on a Variant, ensure the type is correct."
    ),
    "invalid_node_path": (
        "A node path could not be resolved.  Possible fixes:\n"
        "  - Verify the path exists in the scene tree (use @onready to check at _ready).\n"
        "  - Use absolute paths ($/root/...) or relative ($Child/SubChild).\n"
        "  - Make sure the node is not freed before access.\n"
        "  - Check for typos in the node name."
    ),
    "signal_error": (
        "A signal could not be found or connected.  Possible fixes:\n"
        "  - Verify the signal is declared with 'signal my_signal' in the emitting script.\n"
        "  - Check the signal name spelling (case-sensitive).\n"
        "  - Ensure the target node exists before connecting.\n"
        "  - Use connect(signal_name, callable) with the correct syntax."
    ),
    "type_mismatch": (
        "An operation received incompatible types.  Possible fixes:\n"
        "  - Add explicit type conversion: int(), str(), float(), bool().\n"
        "  - Check function signatures — argument types may not match.\n"
        "  - Use 'as' for safe casting: var x = value as int.\n"
        "  - Verify @export variable types match the inspector value."
    ),
    "syntax_error": (
        "The GDScript parser could not understand the code.  Possible fixes:\n"
        "  - Check for missing colons ':' after if/elif/else/func/while/for.\n"
        "  - Verify indentation (tabs vs spaces, consistent level).\n"
        "  - Look for unclosed brackets, parentheses, or quotes."
    ),
    "invalid_call": (
        "A method call is invalid for the target.  Possible fixes:\n"
        "  - The method may not exist on this type — check the class documentation.\n"
        "  - Wrong number of arguments passed.\n"
        "  - The object may be freed or null."
    ),
    "runtime_error": (
        "A runtime error occurred during execution.  Possible fixes:\n"
        "  - Add null checks before accessing objects.\n"
        "  - Use is_instance_valid(node) to verify nodes are still alive.\n"
        "  - Check array/dictionary bounds with .size() before indexing."
    ),
}


def _extract_var_name(message: str) -> str:
    """Try to extract the offending variable/function name from the error message."""
    # "The identifier 'xyz' is not declared in the current scope"
    m = re.search(r"'(\w+)'", message)
    if m:
        return m.group(1)
    # "Invalid get index 'xyz'"
    m = re.search(r"(?:index|function|signal)\s+'(\w+)'", message)
    if m:
        return m.group(1)
    return ""


def _build_suggestion(category: str, message: str) -> str:
    """Return a fix suggestion tailored to the error category and message."""
    template = _FIX_SUGGESTIONS.get(category, "No specific suggestion available.")
    var = _extract_var_name(message)
    if var:
        template = template.replace("{var_name}", var)
    return template


def _extract_context(file_path: Path, line_num: int, radius: int = 5) -> list[dict]:
    """Read *file_path* and return lines around *line_num*.

    Returns a list of {"line": int, "text": str, "highlight": bool}.
    Line numbers are 1-based.
    """
    try:
        lines = file_path.read_text(encoding="utf-8").splitlines()
    except Exception:
        return []

    if line_num < 1 or line_num > len(lines):
        return []

    start = max(0, line_num - 1 - radius)
    end = min(len(lines), line_num - 1 + radius + 1)
    context: list[dict] = []
    for i in range(start, end):
        context.append({
            "line": i + 1,
            "text": lines[i],
            "highlight": (i + 1 == line_num),
        })
    return context


def _collect_engine_logs(proc_stderr: str) -> list[str]:
    """Extract non-error engine lines from stderr (warnings, info)."""
    skip_prefixes = ("SCRIPT ERROR", "Parse Error", "Runtime error", "ERROR:")
    return [
        line.strip()
        for line in proc_stderr.splitlines()
        if line.strip()
        and not any(line.strip().startswith(p) for p in skip_prefixes)
        and not line.strip().startswith("   at:")
    ]


# ---------------------------------------------------------------------------
# Tool: debug_scene
# ---------------------------------------------------------------------------


@mcp.tool()
def debug_scene(scene: str, project_dir: str = "", verbose: bool = True) -> str:
    """Launch a Godot scene in headless mode, collect errors, and suggest fixes.

    Runs the scene with ``--headless --verbose`` so the engine emits maximum
    diagnostic output.  Every GDScript / engine error found in stderr is
    parsed, classified, and enriched with:

    - **file / line** — source location of the error
    - **context** — the 5 lines of source code around the error
    - **category** — one of: ``undeclared_variable``, ``undeclared_function``,
      ``invalid_node_path``, ``signal_error``, ``type_mismatch``,
      ``syntax_error``, ``invalid_call``, ``runtime_error``, ``unknown``
    - **suggestion** — human-readable fix advice tailored to the category

    Args:
        scene: Relative path to the .tscn file (e.g. "scenes/main.tscn").
        project_dir: Absolute path to the Godot project root.
                     Falls back to GODOT_PROJECT_PATH env var if empty.
        verbose: When true (default), also include non-error engine logs.

    Returns:
        {
          "success": true,
          "scene": "res://scenes/main.tscn",
          "exit_code": 0,
          "error_count": 2,
          "errors": [
            {
              "type": "SCRIPT ERROR",
              "category": "undeclared_variable",
              "message": "The identifier 'speed' is not declared ...",
              "file": "res://player/player.gd",
              "line": 42,
              "context": [
                {"line": 38, "text": "func _physics_process(delta):", "highlight": false},
                {"line": 42, "text": "    velocity.x = speed",       "highlight": true}
              ],
              "suggestion": "The variable is used but never declared ..."
            }
          ],
          "engine_logs": [...],
          "timed_out": false
        }
    """
    # --- resolve project ---
    try:
        root = _validate_project_dir(project_dir)
    except ValueError as exc:
        return json.dumps({"success": False, "error": str(exc)})

    # --- normalise scene path ---
    scene_clean = scene
    if scene_clean.startswith("res://"):
        scene_clean = scene_clean[len("res://"):]
    scene_clean = scene_clean.strip("/")
    if not scene_clean:
        return json.dumps({"success": False, "error": "No scene path provided."})
    if not scene_clean.endswith(".tscn"):
        return json.dumps({"success": False, "error": f"'{scene}' is not a .tscn file."})

    scene_path = _safe_resolve(root, scene_clean)
    if not scene_path.is_file():
        return json.dumps({"success": False, "error": f"Scene not found: {scene_path}"})

    # --- find Godot ---
    try:
        godot = _find_godot()
    except FileNotFoundError as exc:
        return json.dumps({"success": False, "error": str(exc)})

    # --- build command ---
    res_scene = f"res://{scene_clean}"
    cmd = [godot, "--headless"]
    if verbose:
        cmd.append("--verbose")
    cmd.extend(["--path", str(root), res_scene])

    # --- execute ---
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=_DEBUG_SCENE_TIMEOUT,
            cwd=str(root),
        )
        stderr = proc.stderr.strip()
        stdout = proc.stdout.strip()
    except subprocess.TimeoutExpired:
        return json.dumps({
            "success": False,
            "scene": res_scene,
            "exit_code": -1,
            "error_count": 0,
            "errors": [],
            "engine_logs": [],
            "timed_out": True,
        }, ensure_ascii=False, indent=2)
    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc)})

    # --- parse errors ---
    raw_errors = _parse_gdscript_errors(stderr) if stderr else []
    enriched: list[dict] = []

    for err in raw_errors:
        msg = err.get("message", "")
        raw = err.get("raw", "")
        category = _classify_error(msg, raw)

        context: list[dict] = []
        err_file = err.get("file", "")
        err_line_str = err.get("line", "")
        if err_file and err_line_str:
            # Resolve res:// → absolute path on disk
            rel = err_file
            if rel.startswith("res://"):
                rel = rel[len("res://"):]
            abs_file = root / rel
            try:
                err_line = int(err_line_str)
                context = _extract_context(abs_file, err_line, radius=5)
            except (ValueError, OSError):
                pass

        enriched.append({
            "type": err.get("type", "ERROR"),
            "category": category,
            "message": msg,
            "file": err_file,
            "line": int(err_line_str) if err_line_str.isdigit() else None,
            "context": context,
            "suggestion": _build_suggestion(category, msg),
        })

    # --- engine logs ---
    engine_logs = _collect_engine_logs(stderr) if verbose else []

    return json.dumps({
        "success": True,
        "scene": res_scene,
        "exit_code": proc.returncode,
        "error_count": len(enriched),
        "errors": enriched,
        "engine_logs": engine_logs[:80],
        "stdout": stdout[:2000] if stdout else "",
        "timed_out": False,
    }, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Tool: get_godot_docs
# ---------------------------------------------------------------------------

# Cache for fetched docs to avoid repeated HTTP calls
_docs_cache: dict[str, str] = {}


@mcp.tool()
def get_godot_docs(class_name: str, section: str = "") -> str:
    """Fetch the official documentation for a Godot Engine class.

    Downloads the .rst source from the godot-docs GitHub repository and
    returns it as plain text.  Optionally return only a specific section.

    Args:
        class_name: The Godot class name (e.g. "CharacterBody2D", "Node", "Vector2").
        section: Optional section filter — e.g. "Description", "Methods", "Properties",
                 "Signals", "Constants".  If empty, the full doc is returned.

    Returns:
        The documentation text, or an error/explanation message.
    """
    class_name = class_name.strip()
    if not class_name:
        return "Error: class_name cannot be empty."

    # Try cache first
    cache_key = class_name
    if cache_key not in _docs_cache:
        url = GODOT_CLASSDB_URL.format(name=class_name)
        try:
            resp = httpx.get(url, timeout=15, follow_redirects=True)
            if resp.status_code == 404:
                return (
                    f"Class '{class_name}' not found in godot-docs. "
                    "Check the spelling (case-sensitive)."
                )
            resp.raise_for_status()
            _docs_cache[cache_key] = resp.text
        except httpx.HTTPError as exc:
            return f"Error fetching docs for {class_name}: {exc}"

    raw = _docs_cache[cache_key]

    if not section:
        return _rst_to_plain(raw, class_name)

    # Extract requested section
    return _extract_section(raw, section, class_name)


def _rst_to_plain(rst: str, class_name: str) -> str:
    """Lightly convert RST to plain-ish text (strip markup directives)."""
    lines: list[str] = []
    for line in rst.splitlines():
        # Skip RST comments
        stripped = line.strip()
        if stripped.startswith(".. ") and not stripped.startswith(".. code"):
            continue
        # Remove inline markup
        line = line.replace("``", "`")
        lines.append(line)
    text = "\n".join(lines).strip()
    if len(text) > 12_000:
        text = text[:12_000] + "\n\n... [truncated — full docs at docs.godotengine.org]"
    return text


def _extract_section(rst: str, section: str, class_name: str) -> str:
    """Extract a named section from the RST source."""
    section = section.strip().lower()
    lines = rst.splitlines()
    result: list[str] = []
    capturing = False
    section_header = ""

    for line in lines:
        # RST section headers are underlined with = or -
        stripped = line.strip()
        if not capturing:
            if stripped.lower() == section.lower():
                # Peek next line for underline
                capturing = True
                section_header = stripped
                result.append(line)
                continue
        else:
            result.append(line)
            # A new section starts when we encounter a short underline after text
            if (
                len(result) > 2
                and stripped
                and all(c in "=-~^" for c in stripped)
                and len(stripped) >= 3
            ):
                # This is the underline of a new section header — stop
                # Remove the new section header we just added
                result.pop()  # underline
                result.pop()  # header text
                break

    if not result:
        available = _list_sections(rst)
        return (
            f"Section '{section}' not found in class '{class_name}'. "
            f"Available sections: {', '.join(available)}"
        )

    text = "\n".join(result).strip()
    if len(text) > 8_000:
        text = text[:8_000] + "\n\n... [truncated]"
    return text


def _list_sections(rst: str) -> list[str]:
    """Return the list of top-level RST section titles."""
    sections: list[str] = []
    lines = rst.splitlines()
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped and all(c in "=-~^" for c in stripped) and len(stripped) >= 3:
            if i > 0:
                header = lines[i - 1].strip()
                if header and not all(c in "=-~^" for c in header):
                    sections.append(header)
    return sections


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main():
    """Run the MCP server over stdio (default transport)."""
    mcp.run()


if __name__ == "__main__":
    main()
