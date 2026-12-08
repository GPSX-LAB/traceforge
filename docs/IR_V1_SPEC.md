# TraceForge JSON IR v1 Specification (`schema_version = "1.0"`)

TraceForge decouples EDA frontends (such as KiCad `pcbnew`) from the routing and DRC engine via a deterministic, versioned JSON Intermediate Representation (`IR v1`).

All coordinates and dimensions are in **millimeters (`mm`)** using a right-handed 2D coordinate system (`Point2D { x, y }`, `Rect2D { min_x, min_y, max_x, max_y }`), and angles are in degrees.

---

## 1. Input Document: `BoardIr`

Top-level JSON object accepted by `router-cli route`, `router-cli verify`, `router-cli verify-drc`, `router-cli diagnose`, `router-cli gloss`, `router-cli micro-eco`, and `router-cli probe-frontier`:

| Field | Type | Required | Description |
| :--- | :--- | :---: | :--- |
| `meta` | `BoardMeta` | Yes | Schema version (`"1.0"`), seed, and `EngineConfig`. |
| `outline` | `BoardOutline` | Yes | Board boundary polygon/bbox, interior cutouts (`holes`), and `edge_clearance_mm`. |
| `layers` | `LayerSpec[]` | Yes | Stackup layers (`id < 64`, `name`, `role`, `is_outer`, `preferred_dir`, `routing_cost_mult`). |
| `netclasses` | `NetClassSpec[]` | Yes | Net classes with priority, widths, clearances, via specs, and wildcard `patterns`. |
| `spatial_rules` | `SpatialRule[]` | No | Priority-ordered region/net/object-scoped DRC rules (`.kicad_dru` translation). |
| `zones` | `ZoneIr[]` | No | Copper pours and keepout polygons (`is_keepout`, `keepout_tracks`, `keepout_vias`). |
| `footprints` | `FootprintIr[]` | No | Component poses, courtyards, `is_ic`, `movable_passive`, and `entity_role`. |
| `pads` | `PadIr[]` | Yes | SMD and PTH pads (`shape`, `hw`, `hh`, `corner_radius_mm`, `rotation_deg`, `layer_mask`, drill dims, `local_clearance_mm`). |
| `tracks` | `TrackIr[]` | No | Pre-existing or locked copper segments (`uuid`, `layer_id`, `start`, `end`, `width_mm`, `net`, `locked`). |
| `vias` | `ViaIr[]` | No | Pre-existing or locked vias (`uuid`, `pos`, `diameter_mm`, `drill_mm`, `net`, `start_layer`, `end_layer`, `locked`). |
| `tasks` | `RouteTaskIr[]` | No | Two-point/multi-anchor routing tasks (`id`, `net`, `anchors_a`, `anchors_b`, `allow_plane_drop`, `priority`). |
| `copper_graphics` | `CopperGraphicIr[]` | No | Non-pad/non-track graphic copper obstacles on signal layers. |
| `ontology` | `OntologySpec` | No | Assembly policy (`allow_flip`, `min_courtyard_gap_mm`), role overrides, and placement constraints. |

### Layer Roles (`LayerSpec.role`)
- `"signal"`: Standard routable copper layer.
- `"reference_plane"`: Dedicated GND/reference plane; signal tracks are strictly forbidden (`0` tracks).
- `"split_power_plane"`: Split power plane layer; foreign signal routing is protected/penalized.
- `"keepout"`: Non-routable keepout layer.

### `EngineConfig` Key Fields
- Grid & solver: `coarse_grid_mm`, `fine_grid_mm`, `max_iterations`, `h_fac`, `p_init`, `p_mult`, `via_cost`, `bend_penalty`.
- Default design floors: `default_min_track_width_mm`, `default_min_clearance_mm`, `default_min_via_diameter_mm`, `default_min_via_drill_mm`, `default_min_hole_to_hole_mm`, `default_min_hole_clearance_mm`, `default_min_via_annular_width_mm`.
- Determinism & budgets: `perturb_seed` (optional; `null` = bit-identical deterministic routing), `max_astar_expansions`, `max_phase1_expansions_total`, `max_stagnant_iters`, `search_window_pad_mm`, `via_min_search_budget`, `skip_via_min_if_unrouted`, `stage_time_budget_ms`.

---

## 2. Output Document: `RouteResultIr`

Emitted by `router-cli route` and consumed by `adapters/kicad-python/router_bridge.py`:

| Field | Type | Description |
| :--- | :--- | :--- |
| `schema_version` | `string` | Always `"1.0"`. |
| `committed_tracks` | `TrackIr[]` | Newly routed (or glossed) track segments. |
| `committed_vias` | `ViaIr[]` | Newly placed vias. |
| `ripped_track_uuids` | `string[]` | Existing unlocked track UUIDs removed during negotiation/optimization. |
| `ripped_via_uuids` | `string[]` | Existing unlocked via UUIDs removed during optimization. |
| `moved_footprints` | `FootprintPoseUpdateIr[]` | Footprint pose updates when `--enable-micro-eco` moves blocking passives. |
| `metrics` | `RouteMetrics` | `iterations`, `elapsed_ms`, `routed`, `unrouted`, `peak_overuse`, `total_vias`, `total_wirelength_mm`, `clash_checks_passed`, `bus_groups_count`, `bus_parallel_ratio`, `shove_vias_saved`, `split_evacuated_tracks`. |
| `diagnostics` | `DiagnosticsReport` | Detour issues, decoupling loop issues, congestion hotspots, and summary metrics. |
| `stage_audits` | `StageAuditRecord[]` | Per-stage routing audit trail (`T0`–`T4F`) when `--staged` is enabled. |
