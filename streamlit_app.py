"""
Streamlit visual demo for the Visio -> BPMN pipeline.

Run with:  streamlit run streamlit_app.py
"""

import importlib.util
import sys
import tempfile
import traceback
from pathlib import Path

import streamlit as st

from bpmn_render import render_bpmn_page

APP_DIR = Path(__file__).resolve().parent
SCHEMA_PATH = APP_DIR / "bpmn_schema" / "BPMN20.xsd"


def _load(module_name: str, filename: str):
    spec = importlib.util.spec_from_file_location(module_name, APP_DIR / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


vsdx_parser = _load("vsdx_parser", "Vsdx_parser.py")
graph_builder = _load("graph_builder", "graph_builder.py")
classify_shapes = _load("classify_shapes", "classify_shapes.py")
validate_semantics = _load("validate_semantics", "validate_semantics.py")
layout_transform = _load("layout_transform", "layout_transform.py")
bpmn_xml_generator = _load("bpmn_xml_generator", "BPMN_xml_generator.py")
validate_bpmn_xsd = _load("validate_bpmn_xsd", "validate_bpmn_xsd.py")


def run_pipeline(vsdx_path: str, source_name: str, use_llm: bool, scale: float) -> dict:
    result = {"source_name": source_name}
    error = None

    def step(name, fn, *args):
        nonlocal error
        if error is not None:
            return None
        try:
            return fn(*args)
        except Exception as e:
            error = {"step": name, "message": str(e), "traceback": traceback.format_exc()}
            return None

    step1 = step("1. Parse", vsdx_parser.parse_vsdx, vsdx_path)
    if step1 is not None:
        result["step1"] = step1

    step2 = step("2. Graph", graph_builder.build_graph, step1) if step1 is not None else None
    if step2 is not None:
        result["step2"] = step2

    step3 = step("3. Classify", classify_shapes.classify_graph, step2, use_llm) if step2 is not None else None
    if step3 is not None:
        result["step3"] = step3

    step4 = step("4. Validate", validate_semantics.validate_graph, step3) if step3 is not None else None
    if step4 is not None:
        result["step4"] = step4

    step5 = step("5. Layout", layout_transform.transform_graph, step4, scale) if step4 is not None else None
    if step5 is not None:
        result["step5"] = step5

    if step5 is not None:
        xml_result = step("6. Generate XML", bpmn_xml_generator.generate_bpmn_xml, step5)
        if xml_result is not None:
            result["step6_xml"], result["step6_warnings"] = xml_result

    if "step6_xml" in result and SCHEMA_PATH.exists():
        with tempfile.NamedTemporaryFile(suffix=".bpmn", delete=False, mode="w", encoding="utf-8") as f:
            f.write(result["step6_xml"])
            bpmn_path = f.name
        step7 = step("7. XSD Validation", validate_bpmn_xsd.validate_bpmn_file, bpmn_path, SCHEMA_PATH.parent)
        if step7 is not None:
            result["step7"] = step7
    else:
        result["step7"] = None

    result["error"] = error
    return result


st.set_page_config(page_title="Visio -> BPMN", layout="wide")
st.title("Visio -> BPMN Converter")

with st.sidebar:
    st.header("Input")
    source_choice = st.radio("Source", ["Use bundled sample (test.vsdx)", "Upload your own .vsdx"])

    uploaded_file = None
    if source_choice == "Upload your own .vsdx":
        uploaded_file = st.file_uploader("Visio file", type=["vsdx"])

    with st.expander("Advanced options"):
        use_llm = st.checkbox("Use LLM for ambiguous shape classification", value=False,
                               help="Requires the `anthropic` package and ANTHROPIC_API_KEY. "
                                    "Falls back to heuristics automatically if unavailable.")
        scale = st.number_input("Pixels per inch", min_value=1.0, value=96.0, step=1.0)

    run_clicked = st.button("Run Pipeline", type="primary")

if run_clicked:
    vsdx_path = None
    source_name = None

    if source_choice == "Use bundled sample (test.vsdx)":
        sample_path = APP_DIR / "test.vsdx"
        if sample_path.exists():
            vsdx_path = str(sample_path)
            source_name = "test.vsdx"
        else:
            st.error("Bundled sample test.vsdx not found in the project directory.")
    else:
        if uploaded_file is None:
            st.error("Please upload a .vsdx file first.")
        else:
            raw_bytes = uploaded_file.getvalue()
            if raw_bytes[:4] != b"PK\x03\x04":
                st.error("This doesn't look like a valid .vsdx file (not a zip archive).")
            else:
                with tempfile.NamedTemporaryFile(suffix=".vsdx", delete=False) as f:
                    f.write(raw_bytes)
                    vsdx_path = f.name
                source_name = uploaded_file.name

    if vsdx_path is not None:
        with st.spinner("Running pipeline..."):
            st.session_state["pipeline"] = run_pipeline(vsdx_path, source_name, use_llm, scale)

pipeline = st.session_state.get("pipeline")

if pipeline is None:
    st.info("Choose an input on the left and click **Run Pipeline** to get started.")
else:
    error = pipeline.get("error")
    step4 = pipeline.get("step4")

    if error:
        st.error(f"Pipeline stopped at step **{error['step']}**: {error['message']}")
        with st.expander("Traceback"):
            st.code(error["traceback"])
    elif step4 is not None and not step4.get("is_valid", True):
        n_errors = sum(1 for i in step4["issues"] if i["severity"] == "error")
        n_warnings = sum(1 for i in step4["issues"] if i["severity"] == "warning")
        st.error(f"Semantic validation found {n_errors} error(s) and {n_warnings} warning(s). "
                 "The pipeline continued anyway; invalid elements are excluded from the generated BPMN. "
                 "See the '4. Validate' tab.")
    elif step4 is not None:
        st.success("Semantic validation passed.")

    if pipeline.get("step7") is None and "step6_xml" in pipeline:
        st.info("Step 7 (XSD validation) skipped — bpmn_schema/BPMN20.xsd not found in the project.")

    tab_names = ["Diagram", "1. Parse", "2. Graph", "3. Classify", "4. Validate",
                 "5. Layout", "6. BPMN XML", "7. XSD Validation"]
    tabs = st.tabs(tab_names)

    with tabs[0]:
        step5 = pipeline.get("step5")
        if step5 is None:
            st.warning("No layout data available (pipeline stopped before Step 5).")
        else:
            pages = step5.get("pages", [])
            if not pages:
                st.warning("No pages found in the diagram.")
            else:
                page_names = [p["page_name"] for p in pages]
                col1, col2 = st.columns([3, 1])
                with col1:
                    selected_page = st.selectbox("Page", page_names) if len(page_names) > 1 else page_names[0]
                with col2:
                    show_unknown = st.checkbox("Show excluded/unknown shapes", value=True)

                page = next(p for p in pages if p["page_name"] == selected_page)
                fig, skipped_edges = render_bpmn_page(page, show_unknown=show_unknown)
                st.pyplot(fig)
                import matplotlib.pyplot as plt
                plt.close(fig)
                if skipped_edges:
                    st.caption(f"{skipped_edges} edge(s) could not be drawn (no resolved waypoints) — "
                               "see the '4. Validate' tab for details.")

    with tabs[1]:
        step1 = pipeline.get("step1")
        if step1 is None:
            st.warning("Step 1 did not complete.")
        else:
            for p in step1["pages"]:
                st.write(f"**{p['page_name']}**: {len(p['nodes'])} nodes, {len(p['connectors'])} connectors")
            if step1.get("warnings"):
                st.write("Warnings:")
                for w in step1["warnings"]:
                    st.write(f"- {w}")

    with tabs[2]:
        step2 = pipeline.get("step2")
        if step2 is None:
            st.warning("Step 2 did not complete.")
        else:
            for p in step2["pages"]:
                n_contained = sum(1 for n in p["nodes"] if n.get("parent_id"))
                n_flipped = sum(1 for e in p["edges"] if e.get("flipped"))
                st.write(f"**{p['page_name']}**: {n_contained} node(s) inside a container, "
                         f"{n_flipped} edge(s) direction-flipped")
            if step2.get("warnings"):
                st.write("Warnings:")
                for w in step2["warnings"]:
                    st.write(f"- {w}")

    with tabs[3]:
        step3 = pipeline.get("step3")
        if step3 is None:
            st.warning("Step 3 did not complete.")
        else:
            for p in step3["pages"]:
                st.write(f"**{p['page_name']}**")
                rows = [{"id": n["id"], "text": n.get("text", ""), "bpmn_type": n.get("bpmn_type"),
                         "confidence": n.get("confidence"), "method": n.get("classification_method")}
                        for n in p["nodes"]]
                st.dataframe(rows, use_container_width=True)
            if step3.get("needs_review"):
                st.write("Flagged for review:")
                st.dataframe(step3["needs_review"], use_container_width=True)

    with tabs[4]:
        if step4 is None:
            st.warning("Step 4 did not complete.")
        else:
            st.write(f"Valid: **{step4['is_valid']}**")
            if step4["issues"]:
                st.dataframe(step4["issues"], use_container_width=True)
            else:
                st.write("No issues found.")

    with tabs[5]:
        step5 = pipeline.get("step5")
        if step5 is None:
            st.warning("Step 5 did not complete.")
        else:
            for p in step5["pages"]:
                st.write(f"**{p['page_name']}**: {p['page_width_px']:.0f} x {p['page_height_px']:.0f} px")
            if step5.get("warnings"):
                st.write("Warnings:")
                for w in step5["warnings"]:
                    st.write(f"- {w}")
            with st.expander("Raw Step 5 JSON"):
                st.json(step5)

    with tabs[6]:
        if "step6_xml" not in pipeline:
            st.warning("Step 6 did not complete.")
        else:
            if pipeline.get("step6_warnings"):
                st.write("Generation warnings:")
                for w in pipeline["step6_warnings"]:
                    st.write(f"- {w}")
            stem = Path(pipeline["source_name"]).stem
            st.download_button("Download .bpmn", data=pipeline["step6_xml"],
                                file_name=f"{stem}.bpmn", mime="application/xml")
            with st.expander("View generated XML"):
                st.code(pipeline["step6_xml"], language="xml")

    with tabs[7]:
        step7 = pipeline.get("step7")
        if step7 is None:
            st.info("Step 7 skipped — bpmn_schema/BPMN20.xsd not found in the project. "
                     "Bundle the OMG BPMN 2.0 XSD (e.g. from the SpiffWorkflow package) under "
                     "bpmn_schema/ to enable this check.")
        else:
            st.write(f"XSD valid: **{step7['xsd_valid']}**")
            if step7["xsd_errors"]:
                st.write("XSD errors:")
                for e in step7["xsd_errors"]:
                    st.write(f"- {e}")
            if step7["referential_errors"]:
                st.write("Referential integrity errors:")
                for e in step7["referential_errors"]:
                    st.write(f"- {e}")
            if step7["di_warnings"]:
                st.write("DI completeness warnings:")
                for w in step7["di_warnings"]:
                    st.write(f"- {w}")
