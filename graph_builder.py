"""
Step 2: Intermediate Graph Builder
----------------------------------
Consumes Step 1's raw JSON extraction and produces a normalized graph:
nodes with resolved parent (pool/lane) containment, and edges with
corrected source/target direction.

This step does NOT classify shape types (task/gateway/event) — that is
Step 3. Step 2's job is purely structural: get direction and containment
right so Step 3 has a clean graph to classify against.

--- What this step resolves ---

1. TRUE EDGE DIRECTION
   Step 1 reports source_id/target_id based on Visio's <Connects> glue
   (which cell attaches to which shape), which assumes Begin=source,
   End=target. That assumption is wrong if the connector was drawn
   backwards in the original diagram. The actual signal for true flow
   direction is the arrowhead: a connector's BeginArrow/EndArrow cells.
     - end_arrow set, begin_arrow not set   -> normal; keep as-is
     - begin_arrow set, end_arrow not set   -> drawn backwards; FLIP
     - both set, or neither set             -> ambiguous; keep Step 1's
       assumption but emit a warning, since we cannot be sure

2. POOL/LANE CONTAINMENT
   Visio doesn't give us a semantic "this is a pool" flag at this
   structural stage (that's a Step 3 classification question). What we
   *can* determine here, purely geometrically, is containment: if node
   A's bounding box fully contains node B's, B is structurally inside A.
   We resolve the INNERMOST containing parent (smallest area) so nested
   lane-inside-pool structures come out correctly, e.g.:
     Pool -> Lane -> Task   (task's parent is the lane, not the pool)

Nodes with no containing parent, or connectors with unresolved
source/target, are passed through with parent_id / source_id / target_id
as null — Step 2 does not decide whether that's a fatal problem
(Step 4 / semantic validation does).

--- Output contract (JSON) ---
{
  "source_file": str,
  "pages": [
    {
      "page_name": str,
      "nodes": [
        {
          "id": str, "master_name": str|null, "text": str,
          "x": float, "y": float, "width": float, "height": float,
          "parent_id": str|null   # innermost containing node, if any
        }
      ],
      "edges": [
        {
          "id": str, "text": str,
          "source_id": str|null, "target_id": str|null,
          "direction_resolved_by": "arrowhead" | "assumed_begin_to_end",
          "flipped": bool   # true if we reversed Step 1's assumption
        }
      ]
    }
  ],
  "warnings": [str]
}
"""

import json
import sys
from pathlib import Path


def _bbox(node: dict) -> tuple[float, float, float, float]:
    """Return (left, right, bottom, top) in Visio coordinate space.
    PinX/PinY is the shape's CENTER in Visio, not top-left."""
    half_w = node["width"] / 2.0
    half_h = node["height"] / 2.0
    return (node["x"] - half_w, node["x"] + half_w, node["y"] - half_h, node["y"] + half_h)


def _contains(outer: dict, inner: dict, tolerance: float = 0.05) -> bool:
    """True if outer's bbox fully contains inner's bbox (with small tolerance
    for floating point / boundary-touching cases). A shape never contains
    itself."""
    if outer["id"] == inner["id"]:
        return False
    ol, o_r, ob, ot = _bbox(outer)
    il, i_r, ib, it = _bbox(inner)
    return (ol - tolerance <= il and i_r <= o_r + tolerance and
            ob - tolerance <= ib and it <= ot + tolerance)


def _area(node: dict) -> float:
    return node["width"] * node["height"]


def _resolve_containment(nodes: list[dict], warnings: list[str]) -> dict:
    """Returns {node_id: parent_id_or_None}, choosing the smallest-area
    container when a node sits inside multiple nested containers."""
    parent_of = {}
    for node in nodes:
        candidates = [other for other in nodes if _contains(other, node)]
        if not candidates:
            parent_of[node["id"]] = None
            continue
        # innermost = smallest area among all valid containers
        innermost = min(candidates, key=_area)
        parent_of[node["id"]] = innermost["id"]

        if len(candidates) > 1:
            # Not an error, just worth surfacing: sanity-check nesting is clean
            sizes = sorted(_area(c) for c in candidates)
            if len(set(sizes)) != len(sizes):
                warnings.append(
                    f"Node {node['id']} ({node['text']!r}) has multiple equally-sized "
                    f"candidate containers; containment may be ambiguous."
                )
    return parent_of


def _resolve_edge_direction(connector: dict, warnings: list[str]) -> dict:
    begin_arrow = connector.get("begin_arrow")
    end_arrow = connector.get("end_arrow")
    src = connector.get("source_id")
    tgt = connector.get("target_id")

    has_begin_arrow = begin_arrow is not None and begin_arrow > 0
    has_end_arrow = end_arrow is not None and end_arrow > 0

    if has_end_arrow and not has_begin_arrow:
        return {"id": connector["id"], "text": connector["text"],
                "source_id": src, "target_id": tgt,
                "direction_resolved_by": "arrowhead", "flipped": False}

    if has_begin_arrow and not has_end_arrow:
        return {"id": connector["id"], "text": connector["text"],
                "source_id": tgt, "target_id": src,
                "direction_resolved_by": "arrowhead", "flipped": True}

    # Both arrows set, or neither — cannot determine direction confidently
    reason = "both ends have arrowheads" if (has_begin_arrow and has_end_arrow) else "no arrowhead data present"
    warnings.append(
        f"Connector {connector['id']}: {reason}; assuming Begin->End "
        f"direction ({src} -> {tgt}). Verify manually if this looks wrong."
    )
    return {"id": connector["id"], "text": connector["text"],
            "source_id": src, "target_id": tgt,
            "direction_resolved_by": "assumed_begin_to_end", "flipped": False}


def build_graph(step1_data: dict) -> dict:
    warnings = list(step1_data.get("warnings", []))  # carry Step 1's warnings forward
    result = {"source_file": step1_data.get("source_file"), "pages": [], "warnings": warnings}

    for page in step1_data["pages"]:
        nodes = page["nodes"]
        parent_of = _resolve_containment(nodes, warnings)

        out_nodes = []
        for n in nodes:
            out_nodes.append({
                "id": n["id"],
                "master_name": n.get("master_name"),
                "text": n.get("text", ""),
                "x": n["x"], "y": n["y"],
                "width": n["width"], "height": n["height"],
                "parent_id": parent_of.get(n["id"]),
            })

        out_edges = [_resolve_edge_direction(c, warnings) for c in page["connectors"]]

        result["pages"].append({
            "page_name": page["page_name"],
            "page_width": page.get("page_width"),
            "page_height": page.get("page_height"),
            "nodes": out_nodes,
            "edges": out_edges,
        })

    return result


if __name__ == "__main__":
    if "-h" in sys.argv or "--help" in sys.argv:
        print("Usage: python graph_builder.py <step1_output.json> [output.json]")
        sys.exit(0)

    if len(sys.argv) < 2:
        print("ERROR: no input file given.\nUsage: python graph_builder.py <step1_output.json> [output.json]", file=sys.stderr)
        sys.exit(1)

    input_path = sys.argv[1]
    if not Path(input_path).exists():
        print(f"ERROR: file not found: {input_path}", file=sys.stderr)
        sys.exit(1)

    output_path = sys.argv[2] if len(sys.argv) > 2 else str(Path(input_path).with_suffix("").name) + "_step2.json"

    try:
        with open(input_path) as f:
            step1_data = json.load(f)
        graph = build_graph(step1_data)
    except Exception as e:
        print(f"ERROR: failed to process '{input_path}': {e}", file=sys.stderr)
        sys.exit(1)

    with open(output_path, "w") as f:
        json.dump(graph, f, indent=2)

    print(f"Processed {input_path}")
    for p in graph["pages"]:
        n_with_parent = sum(1 for n in p["nodes"] if n["parent_id"])
        n_flipped = sum(1 for e in p["edges"] if e["flipped"])
        print(f"  '{p['page_name']}': {len(p['nodes'])} nodes ({n_with_parent} contained), "
              f"{len(p['edges'])} edges ({n_flipped} direction-flipped)")
    if graph["warnings"]:
        print(f"Warnings ({len(graph['warnings'])}):")
        for w in graph["warnings"]:
            print(f"  - {w}")
    else:
        print("Warnings: none")
    print(f"Output written to {output_path}")