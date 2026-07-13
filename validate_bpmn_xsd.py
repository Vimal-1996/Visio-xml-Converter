"""
Step 7: XSD Validation & Signavio Compatibility Check
--------------------------------------------------------
Consumes a .bpmn file (Step 6's output) and validates it two ways:

1. REAL XSD VALIDATION against the official OMG BPMN 2.0 schema
   (bundled in bpmn_schema/, sourced from the SpiffWorkflow package,
   which vendors the genuine OMG-published XSDs). This catches
   structural errors: wrong element order, wrong element content,
   missing required attributes, and — usefully — xsd:ID uniqueness
   (verified: lxml DOES enforce document-wide uniqueness of xsd:ID-typed
   attributes, so duplicate ids are caught here automatically).

2. REFERENTIAL INTEGRITY checks that the XSD explicitly does NOT
   perform. This was verified empirically, not assumed: most BPMN
   cross-references (sequenceFlow sourceRef/targetRef, incoming/
   outgoing, participant processRef, BPMNShape/BPMNEdge bpmnElement)
   are typed as plain xsd:QName in the OMG schema — QName only checks
   *syntax* (does it look like a valid QName), not that it resolves to
   a real element. Even attributes typed xsd:IDREF (e.g. lane's
   flowNodeRef) were confirmed NOT to be enforced by lxml's validator
   in an isolated minimal-schema test. So Step 7 walks the document
   itself and checks every reference resolves to something real:
     - sequenceFlow / messageFlow sourceRef & targetRef
     - participant processRef
     - lane flowNodeRef
     - flow node incoming / outgoing (resolve to real sequenceFlow ids)
     - BPMNShape / BPMNEdge bpmnElement (DI -> semantic element)

3. DI COMPLETENESS check (Signavio-specific strictness beyond the bare
   XSD, which makes BPMNDiagram entirely optional): every semantic
   flow node, sequence flow, participant, and lane SHOULD have a
   matching BPMNShape/BPMNEdge. Missing DI for an element is a common
   real-world cause of "imports but renders wrong" in Signavio.

--- Output ---
Prints a report to stdout. Exit code 0 if XSD-valid AND no referential
errors; exit code 1 otherwise (DI-completeness gaps are warnings only,
never fail the exit code).
"""

import sys
from pathlib import Path

from lxml import etree

BPMN_NS = "http://www.omg.org/spec/BPMN/20100524/MODEL"
BPMNDI_NS = "http://www.omg.org/spec/BPMN/20100524/DI"

NS = {"bpmn": BPMN_NS, "bpmndi": BPMNDI_NS}

SEQUENCE_FLOW_TAGS = {"sequenceFlow"}
MESSAGE_FLOW_TAGS = {"messageFlow"}
FLOW_NODE_TAGS = {"startEvent", "endEvent", "intermediateThrowEvent", "intermediateCatchEvent",
                  "task", "exclusiveGateway", "parallelGateway", "inclusiveGateway"}


def _local(tag):
    return etree.QName(tag).localname


def validate_xsd(doc, schema_dir: Path):
    schema_path = schema_dir / "BPMN20.xsd"
    if not schema_path.exists():
        return None, [f"Schema file not found at {schema_path}; skipping XSD validation."]
    schema = etree.XMLSchema(etree.parse(str(schema_path)))
    is_valid = schema.validate(doc)
    errors = [str(e) for e in schema.error_log] if not is_valid else []
    return is_valid, errors


def check_referential_integrity(doc):
    """Returns list of error strings for any reference that doesn't resolve."""
    errors = []
    root = doc.getroot()

    all_ids = set(root.xpath("//*[@id]/@id"))

    # sequenceFlow / messageFlow sourceRef & targetRef
    for tag in ("sequenceFlow", "messageFlow"):
        for el in root.iter(f"{{{BPMN_NS}}}{tag}"):
            eid = el.get("id")
            for ref_attr in ("sourceRef", "targetRef"):
                ref = el.get(ref_attr)
                if ref and ref not in all_ids:
                    errors.append(f"{tag} '{eid}': {ref_attr}='{ref}' does not resolve to any element.")

    # participant processRef
    for el in root.iter(f"{{{BPMN_NS}}}participant"):
        eid = el.get("id")
        ref = el.get("processRef")
        if ref and ref not in all_ids:
            errors.append(f"participant '{eid}': processRef='{ref}' does not resolve to any process.")

    # lane flowNodeRef
    for el in root.iter(f"{{{BPMN_NS}}}lane"):
        lane_id = el.get("id")
        for ref_el in el.iter(f"{{{BPMN_NS}}}flowNodeRef"):
            ref = (ref_el.text or "").strip()
            if ref and ref not in all_ids:
                errors.append(f"lane '{lane_id}': flowNodeRef='{ref}' does not resolve to any flow node.")

    # flow node incoming/outgoing -> must resolve to a real sequenceFlow id
    flow_ids = {el.get("id") for tag in SEQUENCE_FLOW_TAGS for el in root.iter(f"{{{BPMN_NS}}}{tag}")}
    for tag in FLOW_NODE_TAGS:
        for el in root.iter(f"{{{BPMN_NS}}}{tag}"):
            node_id = el.get("id")
            for child_tag in ("incoming", "outgoing"):
                for ref_el in el.iter(f"{{{BPMN_NS}}}{child_tag}"):
                    ref = (ref_el.text or "").strip()
                    if ref and ref not in flow_ids:
                        errors.append(f"{tag} '{node_id}': {child_tag}='{ref}' does not resolve to any sequenceFlow.")

    # DI: BPMNShape/BPMNEdge bpmnElement -> semantic element
    for tag in ("BPMNShape", "BPMNEdge"):
        for el in root.iter(f"{{{BPMNDI_NS}}}{tag}"):
            shape_id = el.get("id")
            ref = el.get("bpmnElement")
            if ref and ref not in all_ids:
                errors.append(f"{tag} '{shape_id}': bpmnElement='{ref}' does not resolve to any semantic element.")

    return errors


def check_di_completeness(doc):
    """Returns list of warning strings for semantic elements missing a DI shape/edge."""
    warnings = []
    root = doc.getroot()

    shape_refs = set(root.xpath("//bpmndi:BPMNShape/@bpmnElement", namespaces=NS))
    edge_refs = set(root.xpath("//bpmndi:BPMNEdge/@bpmnElement", namespaces=NS))

    for tag in FLOW_NODE_TAGS | {"participant", "lane"}:
        for el in root.iter(f"{{{BPMN_NS}}}{tag}"):
            eid = el.get("id")
            if eid and eid not in shape_refs:
                warnings.append(f"{tag} '{eid}' has no matching BPMNShape in the diagram section.")

    for tag in SEQUENCE_FLOW_TAGS | MESSAGE_FLOW_TAGS:
        for el in root.iter(f"{{{BPMN_NS}}}{tag}"):
            eid = el.get("id")
            if eid and eid not in edge_refs:
                warnings.append(f"{tag} '{eid}' has no matching BPMNEdge in the diagram section.")

    return warnings


def validate_bpmn_file(bpmn_path: str, schema_dir: Path):
    doc = etree.parse(bpmn_path)

    xsd_valid, xsd_errors = validate_xsd(doc, schema_dir)
    referential_errors = check_referential_integrity(doc)
    di_warnings = check_di_completeness(doc)

    return {
        "xsd_valid": xsd_valid,
        "xsd_errors": xsd_errors,
        "referential_errors": referential_errors,
        "di_warnings": di_warnings,
    }


if __name__ == "__main__":
    if "-h" in sys.argv or "--help" in sys.argv:
        print("Usage: python validate_bpmn_xsd.py <file.bpmn> [--schema-dir DIR]")
        print("  --schema-dir DIR : folder containing BPMN20.xsd + friends (default: ./bpmn_schema)")
        sys.exit(0)

    args = sys.argv[1:]
    schema_dir = Path("bpmn_schema")
    if "--schema-dir" in args:
        idx = args.index("--schema-dir")
        schema_dir = Path(args[idx + 1])
        del args[idx:idx + 2]

    if len(args) < 1:
        print("ERROR: no input file given.\nUsage: python validate_bpmn_xsd.py <file.bpmn> [--schema-dir DIR]", file=sys.stderr)
        sys.exit(1)

    bpmn_path = args[0]
    if not Path(bpmn_path).exists():
        print(f"ERROR: file not found: {bpmn_path}", file=sys.stderr)
        sys.exit(1)

    try:
        result = validate_bpmn_file(bpmn_path, schema_dir)
    except Exception as e:
        print(f"ERROR: failed to validate '{bpmn_path}': {e}", file=sys.stderr)
        sys.exit(1)

    print(f"Validating {bpmn_path}")
    print()
    if result["xsd_valid"] is None:
        print("XSD validation: SKIPPED (schema not found)")
    else:
        print(f"XSD validation (against official BPMN 2.0 schema): {'PASS' if result['xsd_valid'] else 'FAIL'}")
        for e in result["xsd_errors"]:
            print(f"  - {e}")
    print()

    print(f"Referential integrity: {'PASS' if not result['referential_errors'] else 'FAIL'} "
          f"({len(result['referential_errors'])} issue(s))")
    for e in result["referential_errors"]:
        print(f"  - {e}")
    print()

    print(f"DI completeness: {len(result['di_warnings'])} warning(s) "
          f"(does not block import, but may cause missing shapes in Signavio)")
    for w in result["di_warnings"]:
        print(f"  - {w}")
    print()

    ok = bool(result["xsd_valid"]) and not result["referential_errors"]
    print("=" * 50)
    print("OVERALL: READY FOR SIGNAVIO IMPORT" if ok else "OVERALL: ISSUES FOUND — see above before importing")
    sys.exit(0 if ok else 1)