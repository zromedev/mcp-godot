"""MCP server for Godot Engine — exposes GDScript & project tools via stdio."""

from __future__ import annotations

import json
import os
import subprocess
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


# ---------------------------------------------------------------------------
# Tool: run_scene
# ---------------------------------------------------------------------------


@mcp.tool()
def run_scene(project_dir: str = "", scene: str = "", args: str = "") -> str:
    """Launch a Godot .tscn scene via the command line.

    Args:
        project_dir: Absolute path to the Godot project root (must contain project.godot).
                     Falls back to GODOT_PROJECT_PATH env var if empty.
        scene: Relative path to the .tscn file (e.g. "scenes/main.tscn").
        args: Optional extra CLI arguments passed to Godot (e.g. "--verbose --debug").

    Returns:
        The combined stdout+stderr output of the Godot process, or an error message.
    """
    root = _validate_project_dir(project_dir)
    scene_path = _safe_resolve(root, scene)
    if not scene_path.suffix == ".tscn":
        return f"Error: {scene} is not a .tscn file."
    if not scene_path.is_file():
        return f"Error: scene file not found at {scene_path}"

    try:
        godot = _find_godot()
    except FileNotFoundError as exc:
        return str(exc)

    cmd = [godot, "--path", str(root), str(scene_path)]
    if args:
        cmd.extend(args.split())

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(root),
        )
        output = (result.stdout + "\n" + result.stderr).strip()
        if result.returncode != 0:
            return f"Godot exited with code {result.returncode}:\n{output}"
        return output or "Scene launched successfully (no output)."
    except subprocess.TimeoutExpired:
        return "Godot process timed out after 120 s."
    except Exception as exc:
        return f"Error running scene: {exc}"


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
