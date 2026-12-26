# DIYLC Control

MCP server + agent skill for building and verifying [DIY Layout Creator](https://diy-fever.com/software/diylc/) (DIYLC) perfboard layouts without GUI clicking.

It edits `.diy` project XML deterministically, batch-places components and routes, checks netlist continuity/shorts, reports routing-style metrics, and renders PNG/PDF with DIYLC's own headless exporter.

## Features

- **Batch placement** — `diylc_add_components` places headers, passives, labels, and auto-labels header pins (`pin_names`) in one save.
- **Batch routing** — `diylc_add_routes` adds bottom copper traces (`role: signal|power`), straight top-side jumpers, and short bottom-side wire links in one save.
- **Netlist verification** — `diylc_validate` checks opens and shorts from a simple `{net: [[x,y], ...]}` netlist on the perfboard hole model.
- **Style checks** — reports bottom/top wire share, same-layer crossings, T-junctions, non-Manhattan routes, long jumpers/links, and via count, with warnings for common bad habits.
- **Deterministic render** — `diylc_export` calls DIYLC `--export` for PNG/PDF; `diylc_open` opens the project in the GUI.
- **Zero Python dependencies** — standard library only.

## Requirements

- Python 3.9+ (tested on 3.14).
- [DIY Layout Creator](https://github.com/bancika/diy-layout-creator/releases) 6.x installed (tested with 6.13 AppImage on Linux). Headless export uses DIYLC's `--export` CLI.
- An MCP client such as ZCode. The bundled skill (`skills/diylc-control/SKILL.md`) teaches the agent the routing workflow; other MCP clients can use the tools without it.

## Install

### ZCode

Plugin metadata is in `.zcode-plugin/plugin.json`. Clone this repo and add it through your ZCode local plugin marketplace, or configure the MCP server directly as shown below.

### Any MCP client

Clone the repo and point your MCP client at `servers/diylc_mcp.py` (stdio transport):

```json
{
  "mcpServers": {
    "diylc-control": {
      "command": "python3",
      "args": ["/absolute/path/to/diylc-control/servers/diylc_mcp.py"],
      "env": {
        "DIYLC_BIN": "/absolute/path/to/diy_layout_creator.appimage"
      }
    }
  }
}
```

### DIYLC executable path

The server finds DIYLC in this order:

1. `DIYLC_BIN` environment variable (recommended for any non-standard install).
2. Legacy `DIYLC_APPIMAGE` environment variable.
3. Executable on `PATH`: `diy_layout_creator`, `diy_layout_creator.AppImage`, `DIYLC`, `diylc` (plus Windows `.exe` names).
4. Common locations: `~/AppImages/diy_layout_creator.appimage`, `~/Applications/diy_layout_creator.appimage`, `~/.local/bin/diy_layout_creator`, `/usr/local/bin/diy_layout_creator`, `/usr/bin/diy_layout_creator`, and macOS `/Applications/DIY Layout Creator.app/...`.

On Windows or macOS, install DIYLC normally and set `DIYLC_BIN` to the actual executable or launcher path. Linux with the official AppImage is the tested path; other OSes work through the same CLI flags if DIYLC's `--export` is available.

Optional environment variables:

| Variable | Purpose |
| --- | --- |
| `DIYLC_BIN` | DIYLC executable/AppImage path |
| `DIYLC_APPIMAGE` | Legacy alias for `DIYLC_BIN` |
| `DIYLC_PROJECT` | Default `.diy` path when a tool call omits `path` |
| `ZCODE_PROJECT_DIR` | Directory used for the default `layout.diy` |

## Quick start

1. Plan the netlist and placement on hole coordinates (inches; 0.1 in pitch on standard perfboard).
2. Place parts:

```json
{"items": [
  {"type": "pin_header", "x": 0.5, "y": 0.5, "pins_x": 4, "pins_y": 1, "name": "J1",
   "pin_names": ["5V", "GND", "SIG", "SPARE"]},
  {"type": "resistor", "x": 1.0, "y": 1.1, "span": 0.4, "value": "10k", "name": "R1"}
]}
```

3. Route in one batch (`traces` are straight bottom copper, `jumpers` are top blue bridges, `links` are short green bottom wires):

```json
{
  "traces": [
    {"start": [0.5, 0.5], "end": [0.5, 0.8], "role": "power"},
    {"start": [0.5, 0.8], "end": [2.5, 0.8], "role": "power"},
    {"start": [0.7, 0.5], "end": [0.7, 0.6], "role": "signal"}
  ],
  "jumpers": [{"start": [0.7, 0.6], "end": [0.7, 1.1]}],
  "links": [{"start": [0.8, 0.5], "end": [0.8, 0.6]}]
}
```

4. Validate against the netlist:

```json
{"nets": {"5V": [[0.5, 0.5], [2.5, 1.2]], "GND": [[0.6, 0.5], [2.5, 1.3]]}}
```

`diylc_validate` returns `ok`, `errors`, `warnings`, `route` metrics, and `netlist` opens/shorts.

A complete working example is in [`examples/`](examples/): [`example.diy`](examples/example.diy), [`example-nets.json`](examples/example-nets.json), and its render [`example.png`](examples/example.png).

## Tools

| Tool | Purpose |
| --- | --- |
| `diylc_create_project` | Create a new perfboard `.diy` |
| `diylc_project_info` | Board bounds, grid, component counts |
| `diylc_component_catalog` | Supported component types and anchor rules |
| `diylc_list_components` | List components, pins/points, bounding boxes |
| `diylc_get_component` | One component summary + raw XML |
| `diylc_add_components` | Batch add components / pin labels |
| `diylc_add_component` | Add one component |
| `diylc_add_routes` | Batch add traces, jumpers, links |
| `diylc_add_trace` | Add one copper trace segment |
| `diylc_add_jumper` | Add one top jumper |
| `diylc_update_component` | Move/rotate/rename/set props |
| `diylc_remove_component` | Delete a component |
| `diylc_resize_board` | Move/resize the board |
| `diylc_validate` | Geometry, route style, optional netlist check |
| `diylc_export` | Headless PNG/PDF export |
| `diylc_open` | Open in the DIYLC GUI |

All coordinates are inches. Trace/jumper endpoints snap to the project grid by default. Every save writes a `<project>.diy.bak` backup.

## Routing model

The skill follows a hand-routed perfboard style:

- Bottom copper is the primary layer; straight hole-to-hole segments, horizontal/vertical only.
- Top jumpers are straight bridges over a bottom bundle, not a general routing layer.
- Bottom links are tiny local wire jumps (roughly 0.2–0.3 in).
- Power rails use perimeter/trunk traces with `role: "power"` (orange `leadColor`); signals stay black.
- `diylc_validate` connectivity model: copper traces connect every grid hole they pass through; jumpers and links connect only their two endpoint holes; all holes are shared vias/pins.

See [`skills/diylc-control/SKILL.md`](skills/diylc-control/SKILL.md) for the full floorplanning and routing playbook.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Tests use temporary projects and do not require DIYLC to be installed. Rendering (`diylc_export`) requires DIYLC.

## Limitations

- This is not an autorouter: the agent chooses placement/routes; the server applies and verifies them.
- Perfboard/single-sided workflow (0.1 in hole grid) is the main target; it does not do PCB design rules, copper pours, or schematic capture.
- Validation checks connectivity and routing style, not current capacity, clearance, or mechanical fit.
- Tested with DIYLC 6.13 on Linux. Other OSes use the same CLI through `DIYLC_BIN`; not covered by CI.
- An already-open DIYLC GUI window does not reload external edits; reopen the file to see changes.

## License

MIT — see [LICENSE](LICENSE).
