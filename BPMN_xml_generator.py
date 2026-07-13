"""
Step 6: BPMN 2.0 XML Generation
----------------------------------
Consumes Step 5's transformed graph (classified types + DI-ready
coordinates) and generates an actual BPMN 2.0 XML file, including the
BPMNDI diagram section, ready for import into Signavio.

--- Two structurally different outputs, chosen per page ---

1. NO POOLS on the page:
     <definitions><process>...flow elements + sequenceFlows...</process>
       <BPMNDiagram><BPMNPlane bpmnElement="the process">...shapes/edges...

2. POOLS exist on the page:
     BPMN requires ONE <process> PER POOL (not one shared process), all
     wrapped in a <collaboration> with one <participant> per pool.
     Critically: a sequenceFlow cannot cross a pool boundary. An edge
     whose source and target are in different pools is NOT a
     sequenceFlow — it must become a <messageFlow> at the collaboration
     level instead. Getting this wrong produces XML that looks fine but
     is semantically invalid BPMN.
     Lanes become <laneSet><lane> entries inside their pool's process,
     each listing <flowNodeRef> ids for the nodes it contains.
     A flow node with no pool ancestor at all (an orphan, when pools
     exist elsewhere on the page) cannot be placed in any process or
     participant — it is EXCLUDED from the generated XML, with a loud
     warning, rather than silently forced into an arbitrary pool.

--- Other correctness notes ---

- IDs are prefixed (Node_, Flow_, Pool_, Lane_, ...) because raw numeric
  ids (e.g. "1") are not valid XML ID values — xsd:ID requires an
  NCName, which cannot start with a digit. This isn't just collision
  avoidance, it's a hard XML requirement.
- Nodes classified as "unknown" (Step 3 couldn't determine a type) are
  EXCLUDED from the generated XML, with a warning — guessing a type
  here would silently fabricate structure that was never actually
  determined. Any edge touching an excluded node is excluded too, and
  also warned about.
- No XSD/schema validation happens in this step. That is deliberately
  Step 7's job (validate the generated file & check Signavio-specific
  strictness). Step 6's only job is correct generation.

--- Output ---
Writes a .bpmn (XML) file directly. Also returns a list of generation
warnings (nodes/edges excluded, etc.).
"""

import json
import sys
from pathlib import Path

from lxml import etree

BPMN_NS = "http://www.omg.org/spec/BPMN/20100524/MODEL"
BPMNDI_NS = "http://www.omg.org/spec/BPMN/20100524/DI"
DC_NS = "http://www.omg.org/spec/DD/20100524/DC"
DI_NS = "http://www.omg.org/spec/DD/20100524/DI"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"

NSMAP = {"bpmn": BPMN_NS, "bpmndi": BPMNDI_NS, "dc": DC_NS, "di": DI_NS, "xsi": XSI_NS}

BPMN_TAG = {
    "startEvent": "startEvent",
    "endEvent": "endEvent",
    "intermediateEvent": "intermediateThrowEvent",  # no direction info available; see README
    "task": "task",
    "exclusiveGateway": "exclusiveGateway",
    "parallelGateway": "parallelGateway",
    "inclusiveGateway": "inclusiveGateway",
}


def _bpmn(tag):
    return f"{{{BPMN_NS}}}{tag}"


def _bpmndi(tag):
    return f"{{{BPMNDI_NS}}}{tag}"


def _dc(tag):
    return f"{{{DC_NS}}}{tag}"


def _di(tag):
    return f"{{{DI_NS}}}{tag}"


def _get_top_pool(node_id, node_by_id, max_depth):
    """Walk the parent_id chain to find the enclosing pool's id, if any."""
    seen = set()
    current = node_id
    for _ in range(max_depth + 1):
        node = node_by_id.get(current)
        if node is None:
            return None
        if node["bpmn_type"] == "pool":
            return node["id"]
        parent = node.get("parent_id")
        if parent is None or parent in seen:
            return None
        seen.add(parent)
        current = parent
    return None  # cycle guard exhausted


def _add_bounds(parent_el, bounds):
    etree.SubElement(parent_el, _dc("Bounds"), {
        "x": str(bounds["x"]), "y": str(bounds["y"]),
        "width": str(bounds["width"]), "height": str(bounds["height"]),
    })


def _emit_flow_nodes(process_el, plane_el, flow_nodes, relevant_edges, ids):
    in_edges = {}
    out_edges = {}
    for e in relevant_edges:
        out_edges.setdefault(e["source_id"], []).append(e["id"])
        in_edges.setdefault(e["target_id"], []).append(e["id"])

    for n in flow_nodes:
        node_id = ids["node"][n["id"]]
        tag = BPMN_TAG[n["bpmn_type"]]
        el = etree.SubElement(process_el, _bpmn(tag), {"id": node_id, "name": n.get("text", "")})
        for in_id in in_edges.get(n["id"], []):
            inc = etree.SubElement(el, _bpmn("incoming"))
            inc.text = ids["edge"][in_id]
        for out_id in out_edges.get(n["id"], []):
            out = etree.SubElement(el, _bpmn("outgoing"))
            out.text = ids["edge"][out_id]

        shape = etree.SubElement(plane_el, _bpmndi("BPMNShape"), {
            "id": f"Shape_{node_id}", "bpmnElement": node_id})
        _add_bounds(shape, n["bounds"])


def _emit_sequence_flows(process_el, plane_el, edges, ids):
    for e in edges:
        flow_id = ids["edge"][e["id"]]
        attrs = {"id": flow_id, "sourceRef": ids["node"][e["source_id"]], "targetRef": ids["node"][e["target_id"]]}
        if e.get("text"):
            attrs["name"] = e["text"]
        etree.SubElement(process_el, _bpmn("sequenceFlow"), attrs)

        bpmn_edge = etree.SubElement(plane_el, _bpmndi("BPMNEdge"), {
            "id": f"Shape_{flow_id}", "bpmnElement": flow_id})
        for wp in e.get("waypoints") or []:
            etree.SubElement(bpmn_edge, _di("waypoint"), {"x": str(wp["x"]), "y": str(wp["y"])})


def _build_id_maps(step5_data):
    node_ids, edge_ids, pool_ids, lane_ids = {}, {}, {}, {}
    for page in step5_data["pages"]:
        for n in page["nodes"]:
            if n["bpmn_type"] == "pool":
                pool_ids[n["id"]] = f"Pool_{n['id']}"
            elif n["bpmn_type"] == "lane":
                lane_ids[n["id"]] = f"Lane_{n['id']}"
            else:
                node_ids[n["id"]] = f"Node_{n['id']}"
        for e in page["edges"]:
            edge_ids[e["id"]] = f"Flow_{e['id']}"
    return {"node": node_ids, "edge": edge_ids, "pool": pool_ids, "lane": lane_ids}


def build_definitions(step5_data):
    """Returns (lxml Element root, list of warning strings)."""
    ids = _build_id_maps(step5_data)
    warnings = []

    definitions = etree.Element(_bpmn("definitions"), nsmap=NSMAP, attrib={
        "id": "Definitions_1",
        "targetNamespace": "http://bpmn.io/schema/bpmn",
    })
    # Built detached and appended to `definitions` only at the very end: the XSD's
    # tDefinitions content model requires order (import*, extension*, rootElement*
    # i.e. process/collaboration, BPMNDiagram*, relationship*) — BPMNDiagram must
    # come AFTER all process/collaboration elements, not before.
    diagram = etree.Element(_bpmndi("BPMNDiagram"), {"id": "BPMNDiagram_1"})

    for page_idx, page in enumerate(step5_data["pages"]):
        nodes = page["nodes"]
        edges = page["edges"]
        node_by_id = {n["id"]: n for n in nodes}

        pools = [n for n in nodes if n["bpmn_type"] == "pool"]
        lanes = [n for n in nodes if n["bpmn_type"] == "lane"]
        all_flow_candidates = [n for n in nodes if n["bpmn_type"] not in ("pool", "lane")]

        unknown_nodes = [n for n in all_flow_candidates if n["bpmn_type"] not in BPMN_TAG]
        for n in unknown_nodes:
            warnings.append(f"Node {n['id']} ({n['text']!r}): type could not be determined "
                             f"('{n['bpmn_type']}'); excluded from generated XML.")
        known_flow_nodes = [n for n in all_flow_candidates if n["bpmn_type"] in BPMN_TAG]
        known_ids = {n["id"] for n in known_flow_nodes}

        valid_edges = []
        for e in edges:
            if e["source_id"] in known_ids and e["target_id"] in known_ids:
                valid_edges.append(e)
            else:
                warnings.append(f"Edge {e['id']}: source or target excluded/unresolved; "
                                 f"excluded from generated XML.")

        plane = etree.SubElement(diagram, _bpmndi("BPMNPlane"), {"id": f"BPMNPlane_{page_idx + 1}"})

        if not pools:
            # --- Simple case: one process, no collaboration ---
            process_id = f"Process_{page_idx + 1}"
            process = etree.SubElement(definitions, _bpmn("process"), {
                "id": process_id, "isExecutable": "false"})
            plane.set("bpmnElement", process_id)

            _emit_flow_nodes(process, plane, known_flow_nodes, valid_edges, ids)
            _emit_sequence_flows(process, plane, valid_edges, ids)
            continue

        # --- Collaboration case: one process per pool ---
        collab_id = f"Collaboration_{page_idx + 1}"
        collaboration = etree.SubElement(definitions, _bpmn("collaboration"), {"id": collab_id})
        plane.set("bpmnElement", collab_id)

        max_depth = len(nodes)
        top_pool_of = {n["id"]: _get_top_pool(n["id"], node_by_id, max_depth) for n in known_flow_nodes}

        unassigned = [n for n in known_flow_nodes if top_pool_of[n["id"]] is None]
        for n in unassigned:
            warnings.append(f"Node {n['id']} ({n['text']!r}): does not belong to any pool "
                             f"on a page that has pools; excluded from generated XML.")

        for pool in pools:
            participant_id = ids["pool"][pool["id"]]
            pool_flow_nodes = [n for n in known_flow_nodes if top_pool_of[n["id"]] == pool["id"]]
            pool_flow_ids = {n["id"] for n in pool_flow_nodes}
            pool_lanes = [l for l in lanes if l.get("parent_id") == pool["id"]]

            process_id = f"Process_for_{participant_id}"
            process = etree.SubElement(definitions, _bpmn("process"), {
                "id": process_id, "isExecutable": "false"})
            etree.SubElement(collaboration, _bpmn("participant"), {
                "id": participant_id, "name": pool.get("text", ""), "processRef": process_id})

            if pool_lanes:
                lane_set = etree.SubElement(process, _bpmn("laneSet"), {"id": f"LaneSet_{participant_id}"})
                for lane in pool_lanes:
                    lane_id = ids["lane"][lane["id"]]
                    lane_el = etree.SubElement(lane_set, _bpmn("lane"), {
                        "id": lane_id, "name": lane.get("text", "")})
                    for n in pool_flow_nodes:
                        if n.get("parent_id") == lane["id"]:
                            ref = etree.SubElement(lane_el, _bpmn("flowNodeRef"))
                            ref.text = ids["node"][n["id"]]

            intra_pool_edges = [e for e in valid_edges
                                 if e["source_id"] in pool_flow_ids and e["target_id"] in pool_flow_ids]
            _emit_flow_nodes(process, plane, pool_flow_nodes, intra_pool_edges, ids)
            _emit_sequence_flows(process, plane, intra_pool_edges, ids)

            shape = etree.SubElement(plane, _bpmndi("BPMNShape"), {
                "id": f"Shape_{participant_id}", "bpmnElement": participant_id, "isHorizontal": "true"})
            _add_bounds(shape, pool["bounds"])
            for lane in pool_lanes:
                lane_id = ids["lane"][lane["id"]]
                lshape = etree.SubElement(plane, _bpmndi("BPMNShape"), {
                    "id": f"Shape_{lane_id}", "bpmnElement": lane_id, "isHorizontal": "true"})
                _add_bounds(lshape, lane["bounds"])

        # Cross-pool edges become messageFlow, not sequenceFlow
        cross_pool_edges = [e for e in valid_edges
                             if top_pool_of.get(e["source_id"]) != top_pool_of.get(e["target_id"])]
        for e in cross_pool_edges:
            msg_id = f"MessageFlow_{e['id']}"
            etree.SubElement(collaboration, _bpmn("messageFlow"), {
                "id": msg_id, "sourceRef": ids["node"][e["source_id"]],
                "targetRef": ids["node"][e["target_id"]]})
            bpmn_edge = etree.SubElement(plane, _bpmndi("BPMNEdge"), {
                "id": f"Shape_{msg_id}", "bpmnElement": msg_id})
            for wp in e.get("waypoints") or []:
                etree.SubElement(bpmn_edge, _di("waypoint"), {"x": str(wp["x"]), "y": str(wp["y"])})

    definitions.append(diagram)  # must come after all process/collaboration elements (XSD order)
    return definitions, warnings


def generate_bpmn_xml(step5_data):
    """Returns (xml_string, list of warning strings)."""
    definitions, warnings = build_definitions(step5_data)
    xml_bytes = etree.tostring(definitions, pretty_print=True, xml_declaration=True, encoding="UTF-8")
    return xml_bytes.decode("utf-8"), warnings


if __name__ == "__main__":
    if "-h" in sys.argv or "--help" in sys.argv:
        print("Usage: python bpmn_xml_generator.py <step5_output.json> [output.bpmn]")
        sys.exit(0)

    if len(sys.argv) < 2:
        print("ERROR: no input file given.\nUsage: python bpmn_xml_generator.py <step5_output.json> [output.bpmn]", file=sys.stderr)
        sys.exit(1)

    input_path = sys.argv[1]
    if not Path(input_path).exists():
        print(f"ERROR: file not found: {input_path}", file=sys.stderr)
        sys.exit(1)

    output_path = sys.argv[2] if len(sys.argv) > 2 else str(Path(input_path).with_suffix("").name) + ".bpmn"

    try:
        with open(input_path) as f:
            step5_data = json.load(f)
        xml_str, warnings = generate_bpmn_xml(step5_data)
    except Exception as e:
        print(f"ERROR: failed to process '{input_path}': {e}", file=sys.stderr)
        sys.exit(1)

    with open(output_path, "w") as f:
        f.write(xml_str)

    print(f"Processed {input_path}")
    print(f"Output written to {output_path}")
    if warnings:
        print(f"Generation warnings ({len(warnings)}):")
        for w in warnings:
            print(f"  - {w}")
    else:
        print("Generation warnings: none")