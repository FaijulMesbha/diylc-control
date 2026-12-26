---
name: diylc-control
description: Design, edit, render and verify DIY Layout Creator (DIYLC) perfboard/PCB layouts through the diylc-control MCP tools. Use for any request to create or modify a .diy layout, place components, route traces, or open a layout in DIYLC.
---

# DIYLC Control

Use the `diylc-control` MCP tools. Do not use screenshots, mouse automation, or GUI clicking to edit a layout. DIYLC projects are XML and DIYLC ships a headless exporter, so edits are deterministic and fast.

## Workflow (real boards, few turns)

1. **Plan as data first.** Before editing, write down:
   - the netlist: every net and its terminal holes (pin coordinates in inches);
   - the floorplan: where each component/header goes and why;
   - the route plan: straight bottom traces, top jumpers, bottom links.
   One edit call can then apply the whole plan.
2. **Create/open the project and inspect the board.**
   - `diylc_project_info` for an existing `.diy`; `diylc_create_project` for a new one (`grid` 0.1 in for perfboard).
   - Board bounds come from `diylc_project_info`; all holes are on the grid.
3. **Place all components in one call.**
   - Use `diylc_add_components` with an `items` array (headers, passives, labels).
   - For `pin_header`, pass `pin_names` to auto-create one label per pin in the same call (`pin_<header>_<n>`, white, font 7). Order matches the header `controlPoints` order (columns outer, rows inner).
   - Use `diylc_add_component` only for a single isolated edit.
4. **Apply all routes in one call.**
   - Use `diylc_add_routes` with `traces`, `jumpers`, and `links` arrays.
   - Do not call `diylc_add_trace` / `diylc_add_jumper` per segment; that wastes turns and produces ad-hoc routing.
5. **Verify by machine before rendering.**
   - Call `diylc_validate` with `nets` = `{"NETNAME": [[x, y], ...], ...}` (terminal hole coordinates).
   - `ok: false` / errors = duplicate ids, opens, shorts. Fix errors first.
   - `warnings` = style problems. Aim for zero warnings: `top_share <= 0.20` (warn > 0.35), `same_layer_crossings == 0`, `non_manhattan == 0`, `long_jumpers == 0`, `long_links == 0`, no off-grid endpoints.
6. **Render once per milestone.**
   - `diylc_export` to PNG, then `Read` the PNG only to check appearance (not to debug connectivity/metrics; those are deterministic).
   - PDF export with `format: "pdf"`.
7. **Open the GUI only when showing the result.**
   - `diylc_open`; an already-open window does not auto-reload external edits.

## Routing style (hand-routed perfboard playbook)

Match this layered routing style; it is what makes a real perfboard buildable:

- **Roles and colors**
  - Bottom copper traces (`CopperTrace`, layer `_1`): main routing layer, ~85-90% of wire length. Signal = black (`000000`), power rails = orange (`role: "power"` sets `leadColor` `ff2b00`).
  - Top jumpers (`Jumper`, `leadColor` `0000ff`): insulated wires on the component side. They go from a hole (via) over a bundle of bottom traces and back down at another hole. Straight only.
  - Bottom links (`HookupWire`, green `00ff00`): tiny under-board wire links for local jumps (usually 0.2-0.3 in, 1-2 holes), e.g. header pin escape.
- **Bottom copper rules**
  - Every segment is straight and horizontal or vertical, with both endpoints on holes (0.1 in grid). Split bends into separate traces sharing a bend hole.
  - Route along rows/columns as channels; keep parallel runs tidy with one or more empty holes between unrelated channels.
  - No diagonals, no off-grid half steps, no stair-step meanders.
  - Bottom traces may meet only at holes: endpoints meeting, or a T-junction into the side of a trace on the same net. Never cross another net on the bottom layer.
- **Top jumpers are bridges, not a second routing layer**
  - Straight, perpendicular to the bottom bundle they cross, endpoints on holes.
  - Cross a whole bundle in one hop; use parallel ladder clusters (2-6 jumpers) when several signals must clear the same bundle.
  - Keep them short (typically 0.2-1.1 in, warn >1.5 in). Target `top_share <= 0.20`; never route long meanders or bends on top.
  - Many jumpers end at a hole where a bottom trace terminates or a pin sits; that is normal.
- **Bottom links**
  - Use only for dense pin escape where a bottom detour would be worse; keep <= 0.4 in, any orientation allowed. Do not use them as general routes.
- **Power distribution**
  - Route power first as dedicated perimeter/trunk rails on spare rows/columns (orange), then short perpendicular taps to loads. Place bulk caps at the supply entry and decoupling caps at the loads.
  - Keep power rails visually distinct from signals.
- **Floorplan before routing**
  - Group by function; place connectors/headers at the board edge near what they serve; orient headers so buses flow straight and pins needing power are nearest the power rail.
  - Put analog passives next to their MCU pins; keep power entry/regulator/caps together at an edge; reserve space/keepouts for heatsinks or modules.
  - Leave routing channels between blocks and spare rows/columns. Generous board area beats dense cramped routing.
- **Labels and cleanup**
  - Label every header pin and connector in the placement batch. No dangling stubs; every trace endpoint should be a pin, hole junction, or jumper/link endpoint. Check names are unique.

## Batch tool shapes

- `diylc_add_components`: `{"items":[{"type":"pin_header","x":0.5,"y":0.6,"pins_x":22,"pins_y":2,"name":"U1_H2","pin_names":["5V","5V",...]}, ...]}`
- `diylc_add_routes`:
  - `traces`: `{"start":[x,y],"end":[x,y],"role":"signal"|"power","thickness_mm":1.0}` — H/V only, grid holes.
  - `jumpers`: `{"start":[x,y],"end":[x,y]}` — straight H/V top jumper.
  - `links`: `{"start":[x,y],"end":[x,y]}` — short bottom wire link.
  - All items are validated before anything is saved; a bad item aborts the whole batch.
- `diylc_validate`: `{"path":"...","nets":{"3V3":[[0.5,1.8],[0.6,0.6]], ...}}`
  - Returns `route` metrics: `bottom_trace_segments`, `bottom_power_segments`, `bottom_signal_segments`, `bottom_trace_length_in`, `top_copper_segments`, `top_jumper_count`, `top_jumper_length_in`, `bottom_link_count`, `bottom_link_length_in`, `top_share`, `vias`, `same_layer_crossings`, `t_junctions`, `non_manhattan`, `long_jumpers`, `long_links`.
  - Returns `netlist`: `{"checked": N, "opens": [...], "shorts": [...]}` when `nets` is passed.
  - Connectivity model: bottom/top copper connects every hole it passes through; jumpers and links connect only their two endpoint holes (bodies are insulated); holes are shared vias/pins.

## Coordinates and component anchors

- All tool coordinates are **inches**; `0.1` in is one perfboard hole pitch.
- Board `x_min/y_min` is its top-left; x grows right, y grows down.
- `x,y` is the component's **anchor** (usually pin 1 / first lead):
  - `resistor`, `ceramic_cap`, `electrolytic_cap`, `led`, `diode`: two pins from anchor; `rotation` 0 = horizontal right, 90 = down, 180 = left, 270 = up; `span` sets pin distance.
  - `to92`: anchor is pin 1; rotation 0 pins down, 90 left, 180 up, 270 right; default pin spacing 0.1 in.
  - `dil_ic`: anchor is pin 1 at the notch. Rotation 0 is DIYLC DEFAULT (vertical, row 1 down, row 2 right); rotation 90/270 makes a horizontal IC. `pin_count` is even 4..50; default row spacing 0.3 in.
  - `pin_header`: anchor is pin 1; `pins_x` runs right and `pins_y` runs down in DEFAULT; rotation rotates around pin 1.
  - `label`: anchor is the text point; `text` required.
- `diylc_update_component` accepts `x,y` (absolute move) or `dx,dy` (relative), `new_name`, `value`, `props`, and `orientation` for `dil_ic`/`to92`/`pin_header`. Other two-pin parts: remove and re-add to rotate.
- For resistors and capacitors, put the value label in `name` (e.g. `10k`, `100n`). Keeping `display` at `NAME` avoids this DIYLC build rendering `<ohms>null` on a resistor set to `VALUE` without a power rating.
- `diylc_list_components` returns pins/points and bounding boxes; use it to derive terminal hole coordinates for `nets` and route endpoints.

## Safety / troubleshooting

- Every save keeps the previous file as `<project>.diy.bak`.
- Duplicate component ids (often from GUI copy/paste) are reported by `diylc_validate`; fix the duplicate before final handoff.
- Do not launch a GUI window for every iteration; use `diylc_export` + `Read` and `diylc_open` only when ready to show the result.
- The server finds DIYLC from `DIYLC_BIN` (or legacy `DIYLC_APPIMAGE`), PATH names (`diy_layout_creator`, `DIYLC`), or common AppImage locations. For Windows/macOS or unusual installs, set `DIYLC_BIN` to the DIYLC executable/launcher path.
