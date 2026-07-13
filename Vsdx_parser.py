"""
Step 1: VSDX Parser
--------------------
Extracts raw shape, master, and connector data from a .vsdx file.

Design notes (learned from building the synthetic test file):
- The `vsdx` library reliably reads NODE shapes (PinX/PinY, Master, Text)
  via its high-level API.
- It does NOT expose connector geometry (BeginX/BeginY/EndX/EndY) or the
  page-level <Connects> glue section. For those we fall back to raw XML
  parsing with lxml.
- Connector "direction" here is taken from the <Connects> section
  (FromSheet/ToSheet), which ties a connector's Begin/End cells to a
  node shape's PinX cell. This is Visio's authoritative glue data.
  NOTE: this does not yet resolve true arrow-head direction if a user
  drew a connector backwards — that refinement belongs in Step 2
  (semantic graph building), not here. Step 1's job is faithful raw
  extraction only.

Output contract (JSON):
{
  "source_file": str,
  "pages": [
    {
      "page_name": str,
      "page_width": float,
      "page_height": float,
      "nodes": [
        {
          "id": str,
          "master_id": str | null,
          "master_name": str | null,   # NameU, e.g. "Rectangle"
          "text": str,
          "x": float,        # inches, Visio coordinate space (bottom-left origin)
          "y": float,
          "width": float,
          "height": float
        }
      ],
      "connectors": [
        {
          "id": str,
          "text": str,               # edge label, e.g. "Yes"
          "begin": {"x": float, "y": float},
          "end": {"x": float, "y": float},
          "begin_arrow": float | null,  # raw BeginArrow cell; >0 usually means
                                        # an arrowhead at the BEGIN point, i.e.
                                        # the connector was drawn source<-target
          "end_arrow": float | null,    # raw EndArrow cell; >0 means arrowhead
                                        # at END (the normal/expected case)
          "source_id": str | null,   # resolved via <Connects>, node shape id
          "target_id": str | null
        }
      ]
    }
  ],
  "warnings": [str]   # anything ambiguous or missing during extraction
}
"""

import json
import sys
import zipfile
from pathlib import Path

try:
    import vsdx
except ImportError:
    print("ERROR: missing dependency 'vsdx'. Install with: pip install vsdx", file=sys.stderr)
    sys.exit(1)

try:
    from lxml import etree
except ImportError:
    print("ERROR: missing dependency 'lxml'. Install with: pip install lxml", file=sys.stderr)
    sys.exit(1)

VISIO_NS = {"v": "http://schemas.microsoft.com/office/visio/2012/main"}


def _parse_masters(vsdx_path: str) -> dict:
    """Map master ID -> NameU (e.g. '1' -> 'Rectangle') by reading masters.xml directly.
    We read this ourselves (rather than trusting vsdx's shape.master_page_ID name
    resolution) so we have one consistent source of truth for master names."""
    masters = {}
    with zipfile.ZipFile(vsdx_path) as z:
        names = z.namelist()
        masters_part = next((n for n in names if n.endswith("masters/masters.xml")), None)
        if not masters_part:
            return masters
        xml = z.read(masters_part)
        root = etree.fromstring(xml)
        for m in root.findall("v:Master", VISIO_NS):
            mid = m.get("ID")
            name_u = m.get("NameU") or m.get("Name")
            masters[mid] = name_u
    return masters


def _parse_page_raw(vsdx_path: str, page_part_name: str) -> tuple[dict, dict]:
    """Raw XML pass over a single page part. Returns (connector_geom, connects)
    connector_geom: {shape_id: {"begin": (x,y), "end": (x,y), "text": str}}
    connects: {shape_id: {"begin_target": node_id, "end_target": node_id}}
    """
    with zipfile.ZipFile(vsdx_path) as z:
        xml = z.read(page_part_name)
    root = etree.fromstring(xml)

    connector_geom = {}
    for shape in root.findall(".//v:Shapes/v:Shape", VISIO_NS):
        sid = shape.get("ID")
        master = shape.get("Master")
        if master is not None:
            continue  # node shape, not a connector — handled via vsdx library
        cells = {c.get("N"): c.get("V") for c in shape.findall("v:Cell", VISIO_NS)}
        if "BeginX" not in cells:
            continue  # not a connector either; skip silently, Step2 can flag
        text_el = shape.find("v:Text", VISIO_NS)
        label = (text_el.text or "").strip() if text_el is not None else ""
        connector_geom[sid] = {
            "begin": (float(cells["BeginX"]), float(cells["BeginY"])),
            "end": (float(cells["EndX"]), float(cells["EndY"])),
            "text": label,
            "begin_arrow": float(cells["BeginArrow"]) if "BeginArrow" in cells else None,
            "end_arrow": float(cells["EndArrow"]) if "EndArrow" in cells else None,
        }

    connects = {}
    for conn in root.findall(".//v:Connects/v:Connect", VISIO_NS):
        from_sheet = conn.get("FromSheet")
        from_cell = conn.get("FromCell")
        to_sheet = conn.get("ToSheet")
        entry = connects.setdefault(from_sheet, {})
        if from_cell == "BeginX":
            entry["begin_target"] = to_sheet
        elif from_cell == "EndX":
            entry["end_target"] = to_sheet

    return connector_geom, connects


def parse_vsdx(vsdx_path: str) -> dict:
    warnings = []
    master_names = _parse_masters(vsdx_path)

    result = {"source_file": str(Path(vsdx_path).name), "pages": [], "warnings": warnings}

    doc = vsdx.VisioFile(vsdx_path)

    with zipfile.ZipFile(vsdx_path) as z:
        page_parts = sorted(n for n in z.namelist() if n.startswith("visio/pages/page") and n.endswith(".xml"))

    for page, page_part in zip(doc.pages, page_parts):
        nodes = []
        node_ids = set()

        for shape in page.child_shapes:
            master_id = getattr(shape, "master_page_ID", None)
            master_id_str = str(master_id) if master_id is not None else None

            # Node shapes have a master and valid PinX/PinY in this file.
            # Connector shapes (no master, or missing pin coords) are skipped here
            # and picked up in the raw-XML connector pass instead.
            if master_id_str is None or shape.x is None or shape.y is None:
                continue

            nodes.append({
                "id": str(shape.ID),
                "master_id": master_id_str,
                "master_name": master_names.get(master_id_str),
                "text": (shape.text or "").strip(),
                "x": shape.x,
                "y": shape.y,
                "width": getattr(shape, "width", None),
                "height": getattr(shape, "height", None),
            })
            node_ids.add(str(shape.ID))

        connector_geom, connects = _parse_page_raw(vsdx_path, page_part)

        connectors = []
        for cid, geom in connector_geom.items():
            glue = connects.get(cid, {})
            source_id = glue.get("begin_target")
            target_id = glue.get("end_target")

            if source_id not in node_ids:
                warnings.append(f"Connector {cid}: source node id {source_id!r} not found among page nodes")
                source_id = None
            if target_id not in node_ids:
                warnings.append(f"Connector {cid}: target node id {target_id!r} not found among page nodes")
                target_id = None

            connectors.append({
                "id": cid,
                "text": geom["text"],
                "begin": {"x": geom["begin"][0], "y": geom["begin"][1]},
                "end": {"x": geom["end"][0], "y": geom["end"][1]},
                "begin_arrow": geom["begin_arrow"],
                "end_arrow": geom["end_arrow"],
                "source_id": source_id,
                "target_id": target_id,
            })

        # cross-check: any node with zero connectors touching it
        touched = set()
        for c in connectors:
            if c["source_id"]:
                touched.add(c["source_id"])
            if c["target_id"]:
                touched.add(c["target_id"])
        for n in nodes:
            if n["id"] not in touched:
                warnings.append(f"Node {n['id']} ({n['text']!r}) has no connected edges")

        result["pages"].append({
            "page_name": page.name,
            "page_width": getattr(page, "width", None),
            "page_height": getattr(page, "height", None),
            "nodes": nodes,
            "connectors": connectors,
        })

    return result


if __name__ == "__main__":
    if "-h" in sys.argv or "--help" in sys.argv:
        print("Usage: python vsdx_parser.py <input.vsdx> [output.json]")
        print("  If output.json is omitted, defaults to <input_basename>_step1.json")
        sys.exit(0)

    if len(sys.argv) < 2:
        print("ERROR: no input file given.\nUsage: python vsdx_parser.py <input.vsdx> [output.json]", file=sys.stderr)
        sys.exit(1)

    input_path = sys.argv[1]
    if not Path(input_path).exists():
        print(f"ERROR: file not found: {input_path}", file=sys.stderr)
        sys.exit(1)
    if not input_path.lower().endswith(".vsdx"):
        print(f"WARNING: expected a .vsdx file, got: {input_path}", file=sys.stderr)

    output_path = sys.argv[2] if len(sys.argv) > 2 else str(Path(input_path).with_suffix("").name) + "_step1.json"

    try:
        data = parse_vsdx(input_path)
    except Exception as e:
        print(f"ERROR: failed to parse '{input_path}': {e}", file=sys.stderr)
        sys.exit(1)

    with open(output_path, "w") as f:
        json.dump(data, f, indent=2)

    print(f"Parsed {input_path}")
    print(f"Pages: {len(data['pages'])}")
    for p in data["pages"]:
        print(f"  '{p['page_name']}': {len(p['nodes'])} nodes, {len(p['connectors'])} connectors")
    if data["warnings"]:
        print(f"Warnings ({len(data['warnings'])}):")
        for w in data["warnings"]:
            print(f"  - {w}")
    else:
        print("Warnings: none")
    print(f"Output written to {output_path}")