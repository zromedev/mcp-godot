# 🎮 MCP Godot — AI-Powered Godot Engine Tools

An [MCP (Model Context Protocol)](https://modelcontextprotocol.io/) server that gives AI coding assistants deep access to **Godot Engine** projects. Read, write, edit, run, debug GDScript, and fetch official documentation — all from your AI-powered editor.

## ✨ Features

| Tool | Description |
|---|---|
| `run_scene` | Launch a `.tscn` scene in headless mode and get structured JSON output |
| `get_project_structure` | Get the full file tree of a Godot project as JSON |
| `read_gdscript` | Read the contents of any `.gd` file |
| `write_gdscript` | Write or overwrite a `.gd` file (creates directories as needed) |
| `edit_gdscript` | Search/replace editing with **automatic syntax validation** via `godot --check-only` |
| `inspect_project` | Deep architecture analysis — scenes, scripts, signals, autoloads, groups |
| `debug_scene` | Run a scene and get **enriched error diagnostics** with source context & fix suggestions |
| `get_godot_docs` | Fetch official Godot class documentation (e.g. `Node`, `CharacterBody2D`) |

## 🚀 Quick Start

### Prerequisites

- **Python** ≥ 3.10
- **Godot Engine** 4.x installed and available in your PATH (or set `GODOT_BIN`)
- An MCP-compatible client (e.g. [OpenCode](https://opencode.ai), Claude Desktop, etc.)

### Installation

```bash
# Clone the repository
git clone https://github.com/zromedev/mcp-godot.git
cd mcp-godot

# Create a virtual environment and install dependencies
python -m venv .venv
source .venv/bin/activate  # Linux/macOS
# .venv\Scripts\activate   # Windows

pip install -e .
```

### Configuration

Add the server to your MCP client configuration. For example, in OpenCode (`opencode.json`):

```json
{
  "mcpServers": {
    "godot": {
      "command": "python",
      "args": ["/path/to/mcp-godot/godot_mcp_server.py"],
      "env": {
        "GODOT_BIN": "/usr/bin/godot",
        "GODOT_PROJECT_PATH": "/path/to/your/godot-project"
      }
    }
  }
}
```

Or with `uvx` (no clone required):

```json
{
  "mcpServers": {
    "godot": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/zromedev/mcp-godot", "mcp-godot"],
      "env": {
        "GODOT_BIN": "/usr/bin/godot",
        "GODOT_PROJECT_PATH": "/path/to/your/godot-project"
      }
    }
  }
}
```

### Environment Variables

| Variable | Description | Required |
|---|---|---|
| `GODOT_BIN` | Path to the Godot executable | No (auto-detected) |
| `GODOT_PROJECT_PATH` | Default project path when not specified in tool calls | No |

## 🛠️ Tools in Detail

### `run_scene`
Launches a Godot scene in headless mode and returns structured JSON with exit code, stdout, stderr, and parsed errors.

```
run_scene(scene="scenes/main.tscn")
```

### `edit_gdscript`
Performs a search/replace edit on a GDScript file, validates syntax with Godot before saving, and returns a unified diff. Supports `dry_run` mode for previewing changes.

```
edit_gdscript(
    file_path="player/player.gd",
    old_text="var health: int = 100",
    new_text="var health: int = 200",
    instruction="Double starting health",
    dry_run=True
)
```

### `inspect_project`
Scans the entire project and returns a comprehensive JSON report including:
- Project name & main scene
- All autoloads (singletons)
- Scene hierarchy with node types and groups
- Script metadata (class names, base classes, signals)

### `debug_scene`
Enhanced scene runner that classifies errors into categories (`undeclared_variable`, `syntax_error`, `type_mismatch`, etc.) and provides:
- Source code context around each error
- Category-specific fix suggestions
- Engine logs for deeper diagnostics

## 🧪 Running Tests

The project includes integration tests that use a mock Godot executable:

```bash
source .venv/bin/activate
python test_mcp_godot.py
```

## 📁 Project Structure

```
mcp-godot/
├── godot_mcp_server.py   # Main MCP server (full-featured, 8 tools)
├── server.py             # Minimal MCP server (4 tools, lightweight)
├── test_mcp_godot.py     # Integration test suite
├── pyproject.toml        # Python project metadata
├── requirements.txt      # pip dependencies
├── LICENSE               # MIT License
└── README.md             # This file
```

## 🤝 Contributing

Contributions are welcome! Feel free to open issues or submit pull requests.

## 📄 License

This project is licensed under the [MIT License](LICENSE).
