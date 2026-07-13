"""
BPMN diagram rendering
-----------------------
Draws a single Step 5 page (classified nodes + edges with precomputed
pixel `bounds`/`waypoints`) as a matplotlib figure, styled like a BPMN
diagram. Pure rendering only — no pipeline logic, no Streamlit import,
so it can be exercised standalone.
"""

import matplotlib.pyplot as plt
from matplotlib.patches import Ellipse, FancyArrowPatch, FancyBboxPatch, Patch, Polygon, Rectangle

CONTAINER_TYPES = {"pool", "lane"}
GATEWAY_TYPES = {"exclusiveGateway", "parallelGateway", "inclusiveGateway"}
EVENT_TYPES = {"startEvent", "endEvent", "intermediateEvent"}

COLORS = {
    "task": "#5B8FF9",
    "exclusiveGateway": "#F6BD16",
    "parallelGateway": "#F6BD16",
    "inclusiveGateway": "#F6BD16",
    "startEvent": "#5AD8A6",
    "endEvent": "#E86452",
    "intermediateEvent": "#9270CA",
    "pool": "#888888",
    "lane": "#AAAAAA",
    "unknown": "#BBBBBB",
}


def _area(node: dict) -> float:
    b = node["bounds"]
    return b["width"] * b["height"]


def _draw_node(ax, node: dict, show_unknown: bool) -> bool:
    """Returns True if the node was drawn."""
    bpmn_type = node.get("bpmn_type", "unknown")
    if bpmn_type == "unknown" and not show_unknown:
        return False

    b = node["bounds"]
    x, y, w, h = b["x"], b["y"], b["width"], b["height"]
    cx, cy = x + w / 2.0, y + h / 2.0
    color = COLORS.get(bpmn_type, COLORS["unknown"])

    if bpmn_type in CONTAINER_TYPES:
        ax.add_patch(Rectangle((x, y), w, h, fill=False, edgecolor=color, linewidth=2))
        ax.text(x + 4, y + 4, node.get("text", ""), ha="left", va="top", fontsize=8, color=color, fontweight="bold")
        return True

    if bpmn_type == "unknown":
        ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0,rounding_size=8",
                                     facecolor=color, edgecolor="black", linestyle="dashed", alpha=0.5))
    elif bpmn_type in GATEWAY_TYPES:
        pts = [(cx, y), (x + w, cy), (cx, y + h), (x, cy)]
        ax.add_patch(Polygon(pts, closed=True, facecolor=color, edgecolor="black"))
    elif bpmn_type in EVENT_TYPES:
        ax.add_patch(Ellipse((cx, cy), w, h, facecolor=color, edgecolor="black"))
    else:  # task, and any other flow node type
        ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0,rounding_size=8",
                                     facecolor=color, edgecolor="black"))

    text = node.get("text", "")
    if text:
        ax.text(cx, cy, text, ha="center", va="center", fontsize=8, wrap=True, color="black")
    return True


def _draw_edge(ax, edge: dict, drawn_node_ids: set) -> None:
    waypoints = edge.get("waypoints")
    if not waypoints:
        return
    if edge.get("source_id") not in drawn_node_ids or edge.get("target_id") not in drawn_node_ids:
        return

    p0 = (waypoints[0]["x"], waypoints[0]["y"])
    p1 = (waypoints[-1]["x"], waypoints[-1]["y"])
    arrow = FancyArrowPatch(p0, p1, arrowstyle="-|>", mutation_scale=12,
                             color="black", linewidth=1.2, shrinkA=0, shrinkB=0)
    ax.add_patch(arrow)

    text = edge.get("text", "")
    if text:
        mx, my = (p0[0] + p1[0]) / 2.0, (p0[1] + p1[1]) / 2.0
        ax.text(mx, my, text, ha="center", va="center", fontsize=7,
                bbox=dict(facecolor="white", edgecolor="none", alpha=0.85, pad=1))


def render_bpmn_page(page: dict, show_unknown: bool = True):
    """Renders one Step 5 page dict (page_width_px/page_height_px, nodes, edges)
    as a matplotlib Figure styled like a BPMN diagram."""
    page_w = page.get("page_width_px") or 1056.0
    page_h = page.get("page_height_px") or 816.0

    fig, ax = plt.subplots(figsize=(page_w / 96.0, page_h / 96.0))
    ax.set_xlim(0, page_w)
    ax.set_ylim(0, page_h)
    ax.invert_yaxis()
    ax.set_aspect("equal")
    ax.axis("off")

    nodes = sorted(page.get("nodes", []), key=_area, reverse=True)
    drawn_node_ids = set()
    for node in nodes:
        if _draw_node(ax, node, show_unknown):
            drawn_node_ids.add(node["id"])

    skipped_edges = 0
    for edge in page.get("edges", []):
        if not edge.get("waypoints"):
            skipped_edges += 1
            continue
        _draw_edge(ax, edge, drawn_node_ids)

    used_types = {n.get("bpmn_type", "unknown") for n in nodes if n["id"] in drawn_node_ids}
    legend_handles = [Patch(facecolor=COLORS.get(t, COLORS["unknown"]), edgecolor="black", label=t)
                       for t in sorted(used_types)]
    if legend_handles:
        ax.legend(handles=legend_handles, loc="upper center", bbox_to_anchor=(0.5, -0.02),
                   ncol=min(len(legend_handles), 4), fontsize=8, frameon=False)

    fig.tight_layout()
    return fig, skipped_edges
