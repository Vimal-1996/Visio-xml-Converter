"""
Step 4: Semantic Validation
-----------------------------
Consumes Step 3's classified graph and checks it for structural problems
that would produce a broken or nonsensical BPMN file. This is the last
checkpoint before XML generation (Step 6).

Produces a single unified `issues` list (replacing the separate
`warnings` / `needs_review` lists from earlier steps — those get folded
in here as categorized, severity-tagged issues alongside new checks).

--- Severity levels ---
- "error"   : generation should not proceed silently; these represent a
              structurally broken diagram (dangling edge, no start/end
              event at all).
- "warning": worth a human's attention, but not fatal — the pipeline can
              still generate valid (if imperfect) BPMN XML.

--- Checks performed ---
1. Every page must have >=1 startEvent and >=1 endEvent (error if 0 of
   either). Multiple start events is flagged as a warning (unusual, but
   not invalid BPMN).
2. Every edge must resolve to real node ids on both ends (error if not —
   this is a "dangling edge").
3. Gateways with only 1 incoming AND only 1 outgoing edge are flagged as
   possibly unnecessary (warning) — a gateway should normally be a real
   branch/merge point.
4. Gateways with 0 outgoing edges are an error (dead-end branch point).
5. Tasks with 0 outgoing edges are flagged (warning) — likely a missing
   End Event or a missing connection, unless this is intentional.
6. Tasks with 0 incoming edges are flagged (warning) — likely
   unreachable, unless intentionally a secondary entry point.
7. Connectivity: any flow node not reachable from any Start Event (via
   forward BFS) is flagged (warning) — orphaned branch.
8. Lane consistency: if any Lane exists on the page, flow nodes with no
   parent_id are flagged (warning) — Signavio expects consistent lane
   assignment.
9. Prior-step warnings (Step 1/2's direction-assumption notes) and
   Step 3's needs_review entries are folded in as "classification" /
   "direction_assumption" category warnings.

--- Output contract (JSON) ---
{
  "source_file": str,
  "pages": [ {"page_name": str, "nodes": [...unchanged...], "edges": [...unchanged...]} ],
  "is_valid": bool,   # False if any issue has severity "error"
  "issues": [
    {"severity": "error"|"warning", "category": str, "page_name": str,
     "ids": [str, ...], "message": str}
  ]
}
"""

import json
import sys
from collections import defaultdict, deque
from pathlib import Path

FLOW_TYPES_EXCLUDED = {"pool", "lane"}  # containers, not flow-graph participants
GATEWAY_TYPES = {"exclusiveGateway", "parallelGateway", "inclusiveGateway"}


def _issue(severity, category, page_name, ids, message):
    return {"severity": severity, "category": category, "page_name": page_name,
            "ids": ids, "message": message}


def _validate_page(page: dict) -> list[dict]:
    issues = []
    page_name = page["page_name"]
    nodes = page["nodes"]
    edges = page["edges"]

    node_by_id = {n["id"]: n for n in nodes}
    flow_nodes = [n for n in nodes if n["bpmn_type"] not in FLOW_TYPES_EXCLUDED]
    flow_ids = {n["id"] for n in flow_nodes}

    # --- Check 2: dangling edges ---
    valid_edges = []
    for e in edges:
        src, tgt = e.get("source_id"), e.get("target_id")
        if src not in node_by_id or tgt not in node_by_id:
            issues.append(_issue("error", "structural", page_name, [e["id"]],
                f"Edge {e['id']} has an unresolved endpoint (source={src!r}, target={tgt!r})."))
        else:
            valid_edges.append(e)

    in_deg = defaultdict(int)
    out_deg = defaultdict(int)
    out_edges = defaultdict(list)
    in_edges = defaultdict(list)
    for e in valid_edges:
        out_deg[e["source_id"]] += 1
        in_deg[e["target_id"]] += 1
        out_edges[e["source_id"]].append(e)
        in_edges[e["target_id"]].append(e)

    # --- Check 1: start/end events ---
    start_events = [n for n in flow_nodes if n["bpmn_type"] == "startEvent"]
    end_events = [n for n in flow_nodes if n["bpmn_type"] == "endEvent"]

    if not start_events:
        issues.append(_issue("error", "start_end", page_name, [],
            f"No Start Event found on page {page_name!r}."))
    elif len(start_events) > 1:
        issues.append(_issue("warning", "start_end", page_name,
            [n["id"] for n in start_events],
            f"Multiple Start Events found: {[n['id'] for n in start_events]}."))

    if not end_events:
        issues.append(_issue("error", "start_end", page_name, [],
            f"No End Event found on page {page_name!r}."))

    # --- Checks 3 & 4: gateway sanity ---
    for n in flow_nodes:
        if n["bpmn_type"] not in GATEWAY_TYPES:
            continue
        nid = n["id"]
        if out_deg[nid] == 0:
            issues.append(_issue("error", "gateway", page_name, [nid],
                f"Gateway {nid} ({n['text']!r}) has no outgoing edges (dead end)."))
        elif in_deg[nid] <= 1 and out_deg[nid] <= 1:
            issues.append(_issue("warning", "gateway", page_name, [nid],
                f"Gateway {nid} ({n['text']!r}) has only {in_deg[nid]} incoming and "
                f"{out_deg[nid]} outgoing edge(s); may be unnecessary."))

    # --- Checks 5 & 6: task in/out degree ---
    for n in flow_nodes:
        if n["bpmn_type"] != "task":
            continue
        nid = n["id"]
        if out_deg[nid] == 0:
            issues.append(_issue("warning", "flow", page_name, [nid],
                f"Task {nid} ({n['text']!r}) has no outgoing edge; possible missing "
                f"End Event or missing connection."))
        if in_deg[nid] == 0:
            issues.append(_issue("warning", "flow", page_name, [nid],
                f"Task {nid} ({n['text']!r}) has no incoming edge; may be unreachable."))

    # --- Check 7: connectivity from Start Events ---
    if start_events:
        adjacency = defaultdict(list)
        for e in valid_edges:
            adjacency[e["source_id"]].append(e["target_id"])

        reachable = set()
        queue = deque(n["id"] for n in start_events)
        while queue:
            cur = queue.popleft()
            if cur in reachable:
                continue
            reachable.add(cur)
            queue.extend(adjacency[cur])

        for n in flow_nodes:
            if n["id"] not in reachable:
                issues.append(_issue("warning", "connectivity", page_name, [n["id"]],
                    f"Node {n['id']} ({n['text']!r}) is unreachable from any Start Event."))

    # --- Check 8: lane assignment consistency ---
    has_lanes = any(n["bpmn_type"] == "lane" for n in nodes)
    if has_lanes:
        for n in flow_nodes:
            if n.get("parent_id") is None:
                issues.append(_issue("warning", "lane", page_name, [n["id"]],
                    f"Node {n['id']} ({n['text']!r}) is not assigned to any lane, "
                    f"but lanes exist on this page."))

    return issues


def validate_graph(step3_data: dict) -> dict:
    issues = []

    # Fold forward Step 1/2 warnings and Step 3 needs_review as categorized issues
    for w in step3_data.get("warnings", []):
        issues.append(_issue("warning", "direction_assumption", None, [], w))
    for r in step3_data.get("needs_review", []):
        issues.append(_issue("warning", "classification", r.get("page_name"),
            [r.get("node_id")],
            f"Node {r.get('node_id')} ({r.get('text')!r}) classified as "
            f"{r.get('bpmn_type')} via {r.get('reason')}; confidence was low."))

    result_pages = []
    for page in step3_data["pages"]:
        result_pages.append({"page_name": page["page_name"], "page_width": page.get("page_width"),
                              "page_height": page.get("page_height"), "nodes": page["nodes"], "edges": page["edges"]})
        issues.extend(_validate_page(page))

    is_valid = not any(i["severity"] == "error" for i in issues)

    return {
        "source_file": step3_data.get("source_file"),
        "pages": result_pages,
        "is_valid": is_valid,
        "issues": issues,
    }


if __name__ == "__main__":
    if "-h" in sys.argv or "--help" in sys.argv:
        print("Usage: python validate_semantics.py <step3_output.json> [output.json]")
        sys.exit(0)

    if len(sys.argv) < 2:
        print("ERROR: no input file given.\nUsage: python validate_semantics.py <step3_output.json> [output.json]", file=sys.stderr)
        sys.exit(1)

    input_path = sys.argv[1]
    if not Path(input_path).exists():
        print(f"ERROR: file not found: {input_path}", file=sys.stderr)
        sys.exit(1)

    output_path = sys.argv[2] if len(sys.argv) > 2 else str(Path(input_path).with_suffix("").name) + "_step4.json"

    try:
        with open(input_path) as f:
            step3_data = json.load(f)
        result = validate_graph(step3_data)
    except Exception as e:
        print(f"ERROR: failed to process '{input_path}': {e}", file=sys.stderr)
        sys.exit(1)

    with open(output_path, "w") as f:
        json.dump(result, f, indent=2)

    print(f"Processed {input_path}")
    print(f"is_valid: {result['is_valid']}")
    errors = [i for i in result["issues"] if i["severity"] == "error"]
    warnings = [i for i in result["issues"] if i["severity"] == "warning"]
    print(f"Errors ({len(errors)}):")
    for i in errors:
        print(f"  - [{i['category']}] {i['message']}")
    print(f"Warnings ({len(warnings)}):")
    for i in warnings:
        print(f"  - [{i['category']}] {i['message']}")
    print(f"Output written to {output_path}")