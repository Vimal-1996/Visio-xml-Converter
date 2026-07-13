"""
Step 3: Shape Classification
-----------------------------
Consumes Step 2's graph (nodes + resolved edges) and assigns each node a
BPMN 2.0 element type. This is the step where "a rectangle" becomes
"a Task", "a diamond" becomes "an Exclusive Gateway", etc.

--- Classification tiers (in order of trust) ---

1. MASTER-NAME LOOKUP (confidence: high)
   If the shape's master_name is a recognizable real BPMN stencil name
   ("Start Event", "Exclusive Gateway", "Pool", ...), map it directly.
   This is the reliable case: someone drew the diagram with an actual
   BPMN stencil.

2. CONTAINER-GEOMETRY OVERRIDE (confidence: low, flagged for review)
   If a node is referenced as another node's parent_id (i.e. Step 2
   determined other shapes sit geometrically inside it), it's
   structurally a container regardless of what its master_name says.
   A generic "Rectangle" that contains other shapes is almost certainly
   meant as a Pool or Lane, not a Task. We classify it as a Lane if it
   itself has a parent (nested inside another container), else a Pool.
   This overrides tier 3 below, but not tier 1 (an explicit "Pool"
   master name is already handled by the lookup).

3. GEOMETRY / GRAPH HEURISTICS (confidence: medium or low)
   For generic flowchart shapes with no semantic master name:
     - Rectangle           -> task (reliable heuristic)
     - Diamond              -> gateway; subtype guessed from outgoing
                               edge labels ("Yes"/"No" -> exclusive,
                               "and" -> parallel, "or" -> inclusive).
                               No labels + 2+ branches -> default to
                               exclusive, but flagged for review since
                               the guess isn't well-supported.
     - Ellipse/Oval/Circle  -> startEvent if in-degree 0, endEvent if
                               out-degree 0, else intermediateEvent
                               (flagged for review — genuinely
                               ambiguous without more context).
     - anything else        -> "unknown", flagged for review.

4. OPTIONAL LLM ASSIST (off by default)
   Nodes flagged `needs_review` can optionally be re-classified by an
   LLM call using the node's text + its neighbors' text as context. This
   requires the `anthropic` package and an ANTHROPIC_API_KEY environment
   variable; if either is missing, or the call fails for any reason,
   Step 3 silently falls back to the heuristic result — the pipeline
   never depends on the LLM to complete. Enable with --llm.

--- Output contract (JSON) ---
{
  "source_file": str,
  "pages": [
    {
      "page_name": str,
      "nodes": [ { ...Step 2 node fields..., "bpmn_type": str,
                   "confidence": "high"|"medium"|"low",
                   "classification_method": str,
                   "needs_review": bool } ],
      "edges": [ ...unchanged from Step 2... ]
    }
  ],
  "warnings": [str],
  "needs_review": [ {"page_name": str, "node_id": str, "text": str,
                      "bpmn_type": str, "reason": str} ]
}
"""

import json
import os
import sys
from pathlib import Path

MASTER_LOOKUP = {
    "start event": "startEvent",
    "end event": "endEvent",
    "intermediate event": "intermediateEvent",
    "task": "task",
    "subprocess": "subProcess",
    "sub-process": "subProcess",
    "exclusive gateway": "exclusiveGateway",
    "exclusive decision": "exclusiveGateway",
    "decision": "exclusiveGateway",
    "parallel gateway": "parallelGateway",
    "inclusive gateway": "inclusiveGateway",
    "pool": "pool",
    "vertical pool": "pool",
    "horizontal pool": "pool",
    "lane": "lane",
    "vertical lane": "lane",
    "horizontal lane": "lane",
}

GENERIC_SHAPE_KIND = {
    "rectangle": "box",
    "rounded rectangle": "box",
    "diamond": "diamond",
    "rhombus": "diamond",
    "ellipse": "circle",
    "oval": "circle",
    "circle": "circle",
}

EXCLUSIVE_LABEL_HINTS = {"yes", "no", "true", "false", "approved", "rejected"}
PARALLEL_LABEL_HINTS = {"and", "parallel"}
INCLUSIVE_LABEL_HINTS = {"or"}


def _degrees(node_id: str, edges: list[dict]) -> tuple[int, int, list[str]]:
    in_deg = sum(1 for e in edges if e["target_id"] == node_id)
    out_deg = sum(1 for e in edges if e["source_id"] == node_id)
    out_labels = [e["text"].strip().lower() for e in edges if e["source_id"] == node_id and e["text"].strip()]
    return in_deg, out_deg, out_labels


def _classify_gateway(out_labels: list[str], out_degree: int) -> tuple[str, str, bool, str]:
    label_set = set(out_labels)
    if label_set & EXCLUSIVE_LABEL_HINTS:
        return "exclusiveGateway", "medium", False, "heuristic_gateway_label"
    if any(hint in lbl for lbl in out_labels for hint in PARALLEL_LABEL_HINTS):
        return "parallelGateway", "medium", False, "heuristic_gateway_label"
    if any(hint in lbl for lbl in out_labels for hint in INCLUSIVE_LABEL_HINTS):
        return "inclusiveGateway", "medium", False, "heuristic_gateway_label"
    # No usable label signal at all — guess exclusive (most common) but flag it
    return "exclusiveGateway", "low", True, "heuristic_gateway_default"


def _classify_event(in_degree: int, out_degree: int) -> tuple[str, str, bool, str]:
    if in_degree == 0 and out_degree > 0:
        return "startEvent", "medium", False, "heuristic_degree"
    if out_degree == 0 and in_degree > 0:
        return "endEvent", "medium", False, "heuristic_degree"
    if in_degree == 0 and out_degree == 0:
        return "startEvent", "low", True, "heuristic_degree_isolated"
    return "intermediateEvent", "low", True, "heuristic_degree_ambiguous"


def classify_node(node: dict, edges: list[dict], container_ids: set[str]) -> dict:
    master_name = (node.get("master_name") or "").strip().lower()
    node_id = node["id"]

    # Tier 1: explicit BPMN stencil master name
    if master_name in MASTER_LOOKUP:
        return {
            "bpmn_type": MASTER_LOOKUP[master_name],
            "confidence": "high",
            "classification_method": "master_lookup",
            "needs_review": False,
        }

    # Tier 2: geometric container override (only applies to non-explicit shapes,
    # since tier 1 already caught real Pool/Lane master names above)
    if node_id in container_ids:
        is_nested = node.get("parent_id") is not None
        return {
            "bpmn_type": "lane" if is_nested else "pool",
            "confidence": "low",
            "classification_method": "heuristic_container_geometry",
            "needs_review": True,
        }

    # Tier 3: generic shape heuristics
    kind = GENERIC_SHAPE_KIND.get(master_name)
    in_degree, out_degree, out_labels = _degrees(node_id, edges)

    if kind == "box":
        return {"bpmn_type": "task", "confidence": "medium",
                "classification_method": "heuristic_rectangle", "needs_review": False}

    if kind == "diamond":
        bpmn_type, confidence, needs_review, method = _classify_gateway(out_labels, out_degree)
        return {"bpmn_type": bpmn_type, "confidence": confidence,
                "classification_method": method, "needs_review": needs_review}

    if kind == "circle":
        bpmn_type, confidence, needs_review, method = _classify_event(in_degree, out_degree)
        return {"bpmn_type": bpmn_type, "confidence": confidence,
                "classification_method": method, "needs_review": needs_review}

    # Tier 4 fallback: no lookup match, no container status, no recognized generic kind
    return {"bpmn_type": "unknown", "confidence": "low",
            "classification_method": "unresolved", "needs_review": True}


def _llm_reclassify(node: dict, edges: list[dict], all_nodes_by_id: dict, heuristic_result: dict) -> dict:
    """Optional LLM-assisted re-classification for a needs_review node.
    Returns heuristic_result unchanged if the LLM isn't configured, the
    call fails, or the response can't be parsed — this must never raise."""
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return heuristic_result

    try:
        import anthropic
    except ImportError:
        return heuristic_result

    neighbor_texts = []
    for e in edges:
        if e["source_id"] == node["id"] and e["target_id"] in all_nodes_by_id:
            neighbor_texts.append(f"-> {all_nodes_by_id[e['target_id']]['text']}")
        if e["target_id"] == node["id"] and e["source_id"] in all_nodes_by_id:
            neighbor_texts.append(f"{all_nodes_by_id[e['source_id']]['text']} ->")

    allowed_types = ["startEvent", "endEvent", "intermediateEvent", "task",
                      "exclusiveGateway", "parallelGateway", "inclusiveGateway", "unknown"]

    prompt = (
        f"Classify this business-process diagram shape into exactly one BPMN 2.0 element type.\n"
        f"Shape label: {node['text']!r}\n"
        f"Shape drawing type (generic): {node.get('master_name')}\n"
        f"Connections: {'; '.join(neighbor_texts) if neighbor_texts else 'none'}\n"
        f"Allowed types: {', '.join(allowed_types)}\n"
        f"Respond with ONLY a JSON object: {{\"bpmn_type\": \"...\", \"reasoning\": \"...\"}}"
    )

    try:
        client = anthropic.Anthropic(api_key=api_key)
        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=200,
            messages=[{"role": "user", "content": prompt}],
        )
        text = response.content[0].text.strip()
        text = text.replace("```json", "").replace("```", "").strip()
        parsed = json.loads(text)
        if parsed.get("bpmn_type") in allowed_types:
            return {
                "bpmn_type": parsed["bpmn_type"],
                "confidence": "medium",
                "classification_method": "llm",
                "needs_review": False,
                "llm_reasoning": parsed.get("reasoning", ""),
            }
    except Exception:
        pass

    return heuristic_result


def classify_page(page: dict, use_llm: bool) -> tuple[dict, list[dict]]:
    nodes = page["nodes"]
    edges = page["edges"]
    nodes_by_id = {n["id"]: n for n in nodes}
    container_ids = {n["parent_id"] for n in nodes if n.get("parent_id")}

    review_items = []
    out_nodes = []
    for node in nodes:
        classification = classify_node(node, edges, container_ids)

        if use_llm and classification["needs_review"]:
            classification = _llm_reclassify(node, edges, nodes_by_id, classification)

        merged = {**node, **classification}
        out_nodes.append(merged)

        if merged["needs_review"]:
            review_items.append({
                "page_name": page["page_name"],
                "node_id": node["id"],
                "text": node.get("text", ""),
                "bpmn_type": merged["bpmn_type"],
                "reason": merged["classification_method"],
            })

    return {"page_name": page["page_name"], "page_width": page.get("page_width"),
            "page_height": page.get("page_height"), "nodes": out_nodes, "edges": edges}, review_items


def classify_graph(step2_data: dict, use_llm: bool = False) -> dict:
    warnings = list(step2_data.get("warnings", []))
    result = {"source_file": step2_data.get("source_file"), "pages": [], "warnings": warnings, "needs_review": []}

    for page in step2_data["pages"]:
        out_page, review_items = classify_page(page, use_llm)
        result["pages"].append(out_page)
        result["needs_review"].extend(review_items)

    return result


if __name__ == "__main__":
    if "-h" in sys.argv or "--help" in sys.argv:
        print("Usage: python classify_shapes.py <step2_output.json> [output.json] [--llm]")
        print("  --llm : attempt LLM re-classification of ambiguous nodes")
        print("          (requires `pip install anthropic` and ANTHROPIC_API_KEY set)")
        sys.exit(0)

    args = [a for a in sys.argv[1:] if a != "--llm"]
    use_llm = "--llm" in sys.argv

    if len(args) < 1:
        print("ERROR: no input file given.\nUsage: python classify_shapes.py <step2_output.json> [output.json] [--llm]", file=sys.stderr)
        sys.exit(1)

    input_path = args[0]
    if not Path(input_path).exists():
        print(f"ERROR: file not found: {input_path}", file=sys.stderr)
        sys.exit(1)

    output_path = args[1] if len(args) > 1 else str(Path(input_path).with_suffix("").name) + "_step3.json"

    if use_llm and not os.environ.get("ANTHROPIC_API_KEY"):
        print("WARNING: --llm passed but ANTHROPIC_API_KEY is not set; falling back to heuristics only.", file=sys.stderr)

    try:
        with open(input_path) as f:
            step2_data = json.load(f)
        classified = classify_graph(step2_data, use_llm=use_llm)
    except Exception as e:
        print(f"ERROR: failed to process '{input_path}': {e}", file=sys.stderr)
        sys.exit(1)

    with open(output_path, "w") as f:
        json.dump(classified, f, indent=2)

    print(f"Processed {input_path}")
    for p in classified["pages"]:
        counts = {}
        for n in p["nodes"]:
            counts[n["bpmn_type"]] = counts.get(n["bpmn_type"], 0) + 1
        summary = ", ".join(f"{k}:{v}" for k, v in sorted(counts.items()))
        print(f"  '{p['page_name']}': {len(p['nodes'])} nodes classified ({summary})")
    if classified["needs_review"]:
        print(f"Needs review ({len(classified['needs_review'])}):")
        for r in classified["needs_review"]:
            print(f"  - node {r['node_id']} ({r['text']!r}) -> {r['bpmn_type']} [{r['reason']}]")
    else:
        print("Needs review: none")
    print(f"Output written to {output_path}")