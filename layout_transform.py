"""
Step 5: Layout / Coordinate Transform
---------------------------------------
Consumes Step 4's validated graph and converts all geometry from Visio's
coordinate system to BPMN DI's:

  Visio:    inches, origin BOTTOM-LEFT, Y increases upward.
            PinX/PinY is the shape's CENTER.
  BPMN DI:  pixels (by convention), origin TOP-LEFT, Y increases downward.
            Bounds x/y is the shape's TOP-LEFT corner.

This requires the page height (to flip Y) — Steps 2-4 previously dropped
this field; they've been patched to carry it forward. If you're feeding
this script JSON produced before that patch, page_height will be missing
and this script falls back to using the tallest shape's extent as an
approximate page height, with a warning — regenerate with the patched
Steps 2-4 for a fully accurate transform.

Also computes edge waypoints: a straight line from the source shape's
center toward the target shape's center, clipped to each shape's
bounding-box boundary (so arrows start/end at the shape's edge, not
buried inside it) — a standard simplification most BPMN tools use rather
than reproducing Visio's original multi-point connector routing (which
Step 1 didn't capture in full anyway).

--- Output contract (JSON) ---
{
  "source_file": str,
  "pages": [
    {
      "page_name": str,
      "page_width_px": float, "page_height_px": float,
      "nodes": [ { ...Step 4 fields..., "bounds": {"x": float, "y": float,
                   "width": float, "height": float} } ],
      "edges": [ { ...Step 4 fields..., "waypoints":
                   [{"x": float, "y": float}, {"x": float, "y": float}] | null } ]
    }
  ],
  "warnings": [str]
}
"""

import json
import sys
from pathlib import Path

DEFAULT_SCALE = 96.0  # pixels per inch


def _bbox(node: dict) -> tuple[float, float, float, float]:
    """Visio-space bbox: (left, right, bottom, top). PinX/PinY is center."""
    half_w = node["width"] / 2.0
    half_h = node["height"] / 2.0
    return (node["x"] - half_w, node["x"] + half_w, node["y"] - half_h, node["y"] + half_h)


def _transform_node(node: dict, page_height: float, scale: float) -> dict:
    left, right, bottom, top = _bbox(node)
    di_x = left * scale
    di_y = (page_height - top) * scale   # Y-flip: visio top -> DI top (smallest y)
    di_width = node["width"] * scale
    di_height = node["height"] * scale
    return {**node, "bounds": {"x": di_x, "y": di_y, "width": di_width, "height": di_height}}


def _clip_to_boundary(center: tuple[float, float], half_w: float, half_h: float,
                       dx: float, dy: float) -> tuple[float, float]:
    """Point where a ray from `center` in direction (dx, dy) exits an
    axis-aligned rectangle with half-extents (half_w, half_h)."""
    if dx == 0 and dy == 0:
        return center
    candidates = []
    if dx != 0:
        candidates.append(half_w / abs(dx))
    if dy != 0:
        candidates.append(half_h / abs(dy))
    t = min(candidates)
    return (center[0] + dx * t, center[1] + dy * t)


def _transform_edge(edge: dict, node_bounds_by_id: dict) -> dict:
    src_id, tgt_id = edge.get("source_id"), edge.get("target_id")
    if src_id not in node_bounds_by_id or tgt_id not in node_bounds_by_id:
        return {**edge, "waypoints": None}  # already flagged as an error upstream (Step 4)

    src_b = node_bounds_by_id[src_id]
    tgt_b = node_bounds_by_id[tgt_id]

    src_center = (src_b["x"] + src_b["width"] / 2, src_b["y"] + src_b["height"] / 2)
    tgt_center = (tgt_b["x"] + tgt_b["width"] / 2, tgt_b["y"] + tgt_b["height"] / 2)

    dx, dy = tgt_center[0] - src_center[0], tgt_center[1] - src_center[1]

    start_point = _clip_to_boundary(src_center, src_b["width"] / 2, src_b["height"] / 2, dx, dy)
    end_point = _clip_to_boundary(tgt_center, tgt_b["width"] / 2, tgt_b["height"] / 2, -dx, -dy)

    return {**edge, "waypoints": [
        {"x": start_point[0], "y": start_point[1]},
        {"x": end_point[0], "y": end_point[1]},
    ]}


def transform_page(page: dict, scale: float, warnings: list[str]) -> dict:
    page_height = page.get("page_height")
    nodes = page["nodes"]

    if page_height is None:
        # Backward-compat fallback for JSON produced before Steps 2-4 carried
        # page_height forward. Approximate using the tallest shape's top edge.
        if nodes:
            page_height = max(_bbox(n)[3] for n in nodes)
        else:
            page_height = 0.0
        warnings.append(
            f"Page {page['page_name']!r}: page_height missing from input (likely "
            f"produced before Steps 2-4 were patched to carry it forward); "
            f"approximating as {page_height:.2f} (tallest shape's top edge). "
            f"Regenerate from Step 1 for an accurate transform."
        )

    page_width = page.get("page_width") or (max((_bbox(n)[1] for n in nodes), default=0.0))

    out_nodes = [_transform_node(n, page_height, scale) for n in nodes]
    node_bounds_by_id = {n["id"]: n["bounds"] for n in out_nodes}
    out_edges = [_transform_edge(e, node_bounds_by_id) for e in page["edges"]]

    return {
        "page_name": page["page_name"],
        "page_width_px": page_width * scale,
        "page_height_px": page_height * scale,
        "nodes": out_nodes,
        "edges": out_edges,
    }


def transform_graph(step4_data: dict, scale: float = DEFAULT_SCALE) -> dict:
    result = {
        "source_file": step4_data.get("source_file"),
        "is_valid": step4_data.get("is_valid"),
        "prior_issues": step4_data.get("issues", []),
        "pages": [],
        "warnings": [],
    }
    layout_warnings = []
    for page in step4_data["pages"]:
        result["pages"].append(transform_page(page, scale, layout_warnings))
    result["warnings"] = layout_warnings
    return result


if __name__ == "__main__":
    if "-h" in sys.argv or "--help" in sys.argv:
        print("Usage: python layout_transform.py <step4_output.json> [output.json] [--scale N]")
        print(f"  --scale N : pixels per inch (default {DEFAULT_SCALE})")
        sys.exit(0)

    args = [a for a in sys.argv[1:]]
    scale = DEFAULT_SCALE
    if "--scale" in args:
        idx = args.index("--scale")
        scale = float(args[idx + 1])
        del args[idx:idx + 2]

    if len(args) < 1:
        print("ERROR: no input file given.\nUsage: python layout_transform.py <step4_output.json> [output.json] [--scale N]", file=sys.stderr)
        sys.exit(1)

    input_path = args[0]
    if not Path(input_path).exists():
        print(f"ERROR: file not found: {input_path}", file=sys.stderr)
        sys.exit(1)

    output_path = args[1] if len(args) > 1 else str(Path(input_path).with_suffix("").name) + "_step5.json"

    try:
        with open(input_path) as f:
            step4_data = json.load(f)
        result = transform_graph(step4_data, scale=scale)
    except Exception as e:
        print(f"ERROR: failed to process '{input_path}': {e}", file=sys.stderr)
        sys.exit(1)

    with open(output_path, "w") as f:
        json.dump(result, f, indent=2)

    print(f"Processed {input_path} (scale={scale} px/inch)")
    for p in result["pages"]:
        n_edges_with_waypoints = sum(1 for e in p["edges"] if e["waypoints"] is not None)
        print(f"  '{p['page_name']}': {p['page_width_px']:.1f} x {p['page_height_px']:.1f} px, "
              f"{len(p['nodes'])} nodes, {n_edges_with_waypoints}/{len(p['edges'])} edges with waypoints")
    if result["warnings"]:
        print(f"Layout warnings ({len(result['warnings'])}):")
        for w in result["warnings"]:
            print(f"  - {w}")
    else:
        print("Layout warnings: none")
    print(f"Output written to {output_path}")