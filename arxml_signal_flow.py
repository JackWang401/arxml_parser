#!/usr/bin/env python3
"""Visualize AUTOSAR SW-C signal flow from ARXML connectors.

The parser focuses on the AUTOSAR software composition layer:

* SW-COMPONENT-PROTOTYPE and SW-COMPONENT-TYPE elements define modules.
* P-PORT-PROTOTYPE and R-PORT-PROTOTYPE elements define provided/required ports.
* ASSEMBLY-SW-CONNECTOR and DELEGATION-SW-CONNECTOR elements define signal paths.
* SENDER-RECEIVER-TO-SIGNAL(-GROUP)-MAPPING elements enrich ports with system
  signal names where the ARXML contains that mapping.

The script only requires the Python standard library to parse and produce CSV,
DOT, and HTML/SVG output. If networkx/matplotlib or pyvis are installed, it can
also generate those visualizations.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import math
import os
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import DefaultDict, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    from defusedxml import ElementTree as ET  # type: ignore
except ImportError:  # defusedxml is preferred, but ElementTree is acceptable.
    import xml.etree.ElementTree as ET  # type: ignore


AUTOSAR_COMPONENT_TAGS = {
    "APPLICATION-SW-COMPONENT-TYPE",
    "COMPLEX-DEVICE-DRIVER-SW-COMPONENT-TYPE",
    "COMPOSITION-SW-COMPONENT-TYPE",
    "ECU-ABSTRACTION-SW-COMPONENT-TYPE",
    "PARAMETER-SW-COMPONENT-TYPE",
    "SENSOR-ACTUATOR-SW-COMPONENT-TYPE",
    "SERVICE-PROXY-SW-COMPONENT-TYPE",
    "SERVICE-SW-COMPONENT-TYPE",
}


@dataclass(frozen=True)
class PortInfo:
    path: str
    component: str
    name: str
    direction: str
    interface_ref: str
    component_path: str


@dataclass(frozen=True)
class ComponentInfo:
    path: str
    name: str
    kind: str
    type_ref: str = ""


@dataclass(frozen=True)
class Endpoint:
    component: str
    port: str
    ref: str
    direction: str


def local_name(tag: str) -> str:
    """Return the namespace-free XML tag name."""
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def direct_child(element: ET.Element, tag_name: str) -> Optional[ET.Element]:
    for child in list(element):
        if local_name(child.tag) == tag_name:
            return child
    return None


def direct_text(element: ET.Element, tag_name: str, default: str = "") -> str:
    child = direct_child(element, tag_name)
    if child is None or child.text is None:
        return default
    return child.text.strip()


def first_descendant(element: ET.Element, tag_names: Iterable[str]) -> Optional[ET.Element]:
    wanted = set(tag_names)
    for child in element.iter():
        if child is element:
            continue
        if local_name(child.tag) in wanted:
            return child
    return None


def first_descendant_text(element: ET.Element, tag_names: Iterable[str]) -> str:
    found = first_descendant(element, tag_names)
    if found is None or found.text is None:
        return ""
    return found.text.strip()


def descendant_texts(element: ET.Element, tag_names: Iterable[str]) -> List[str]:
    wanted = set(tag_names)
    values: List[str] = []
    for child in element.iter():
        if child is element:
            continue
        if local_name(child.tag) in wanted and child.text:
            values.append(child.text.strip())
    return values


def clean_ref(ref: str) -> str:
    return (ref or "").strip()


def short_from_ref(ref: str) -> str:
    ref = clean_ref(ref)
    return ref.rstrip("/").rsplit("/", 1)[-1] if ref else ""


def component_port_from_ref(ref: str) -> Tuple[str, str]:
    """Resolve AUTOSAR absolute refs like /Pkg/Component/Port.

    Most AUTOSAR connector endpoints point at the target port prototype. The
    component/module is therefore the path segment immediately before the port
    segment. For nested instance refs, CONTEXT-COMPONENT-REF is handled
    separately by endpoint_from_iref().
    """
    parts = [part for part in clean_ref(ref).split("/") if part]
    if len(parts) >= 2:
        return parts[-2], parts[-1]
    if len(parts) == 1:
        return "", parts[0]
    return "", ""


def endpoint_from_iref(element: ET.Element, preferred_port_tags: Sequence[str]) -> Endpoint:
    """Resolve component and port from an AUTOSAR connector IREF.

    Assembly connectors in this ARXML generally use TARGET-P-PORT-REF and
    TARGET-R-PORT-REF directly. Delegation connectors can wrap the target port
    with CONTEXT-COMPONENT-REF, which points to the inner component prototype.
    When that context exists, it is the best module name for the endpoint.
    """
    port_ref = first_descendant_text(element, preferred_port_tags)
    context_ref = first_descendant_text(element, ["CONTEXT-COMPONENT-REF"])
    component, port = component_port_from_ref(port_ref)
    if context_ref:
        context_component = short_from_ref(context_ref)
        if context_component:
            component = context_component
    direction = "P" if any("P-PORT" in tag for tag in preferred_port_tags) else "R"
    return Endpoint(component=component, port=port, ref=port_ref, direction=direction)


def find_arxml_file(path_text: str) -> Path:
    path = Path(path_text).expanduser()
    if path.is_file():
        return path
    if path.is_dir():
        arxml_files = sorted(path.glob("*.arxml"))
        if not arxml_files:
            raise FileNotFoundError(f"No .arxml file found in directory: {path}")
        if len(arxml_files) > 1:
            names = ", ".join(p.name for p in arxml_files[:5])
            raise ValueError(
                f"Directory contains multiple .arxml files; pass one explicitly. Found: {names}"
            )
        return arxml_files[0]
    raise FileNotFoundError(f"ARXML path does not exist: {path}")


def parse_xml(arxml_path: Path) -> ET.Element:
    parser = None
    try:
        # defusedxml ignores custom parsers, while stdlib accepts them. The
        # default parser is sufficient because all XPath use below is namespace
        # independent.
        return ET.parse(arxml_path).getroot()
    except ET.ParseError as exc:
        raise RuntimeError(f"Failed to parse ARXML {arxml_path}: {exc}") from exc


def build_model_index(root: ET.Element) -> Tuple[Dict[str, ComponentInfo], Dict[str, PortInfo]]:
    components: Dict[str, ComponentInfo] = {}
    ports: Dict[str, PortInfo] = {}

    def visit(element: ET.Element, current_path: str) -> None:
        tag = local_name(element.tag)
        short = direct_text(element, "SHORT-NAME")
        element_path = f"{current_path}/{short}" if short else current_path

        if short and tag in AUTOSAR_COMPONENT_TAGS:
            components[element_path] = ComponentInfo(path=element_path, name=short, kind=tag)

        if short and tag == "SW-COMPONENT-PROTOTYPE":
            components[element_path] = ComponentInfo(
                path=element_path,
                name=short,
                kind=tag,
                type_ref=direct_text(element, "TYPE-TREF"),
            )

        if short and tag in {"P-PORT-PROTOTYPE", "R-PORT-PROTOTYPE"}:
            direction = "P" if tag.startswith("P-") else "R"
            interface_ref = direct_text(
                element,
                "PROVIDED-INTERFACE-TREF" if direction == "P" else "REQUIRED-INTERFACE-TREF",
            )
            component = short_from_ref(current_path)
            ports[element_path] = PortInfo(
                path=element_path,
                component=component,
                name=short,
                direction=direction,
                interface_ref=interface_ref,
                component_path=current_path,
            )

        for child in list(element):
            visit(child, element_path)

    visit(root, "")
    return components, ports


def extract_interface_data(root: ET.Element, interface_paths: Dict[str, str]) -> Dict[str, List[str]]:
    interface_data: Dict[str, List[str]] = {}

    def visit(element: ET.Element, current_path: str) -> None:
        tag = local_name(element.tag)
        short = direct_text(element, "SHORT-NAME")
        element_path = f"{current_path}/{short}" if short else current_path

        if tag == "SENDER-RECEIVER-INTERFACE" and short:
            data_elements: List[str] = []
            data_container = direct_child(element, "DATA-ELEMENTS")
            if data_container is not None:
                for child in list(data_container):
                    if local_name(child.tag) == "VARIABLE-DATA-PROTOTYPE":
                        data_short = direct_text(child, "SHORT-NAME")
                        if data_short:
                            data_elements.append(data_short)
            interface_data[element_path] = data_elements or [short]

        for child in list(element):
            visit(child, element_path)

    visit(root, "")

    # Some tools omit package paths in references or vary package naming. Add a
    # basename lookup so /Interfaces/AACM/Foo can still resolve to Foo.
    by_short = {short_from_ref(path): values for path, values in interface_data.items()}
    for ref in interface_paths.values():
        if ref and ref not in interface_data and short_from_ref(ref) in by_short:
            interface_data[ref] = by_short[short_from_ref(ref)]

    return interface_data


def extract_signal_mappings(root: ET.Element) -> Dict[str, List[str]]:
    """Map CONTEXT-PORT-REF paths to system-signal or data-element names."""
    port_to_signals: DefaultDict[str, List[str]] = defaultdict(list)

    for element in root.iter():
        tag = local_name(element.tag)
        if tag not in {
            "SENDER-RECEIVER-TO-SIGNAL-MAPPING",
            "SENDER-RECEIVER-TO-SIGNAL-GROUP-MAPPING",
        }:
            continue

        port_ref = first_descendant_text(element, ["CONTEXT-PORT-REF"])
        if not port_ref:
            continue

        names = [short_from_ref(ref) for ref in descendant_texts(element, ["SYSTEM-SIGNAL-REF"])]
        group_ref = first_descendant_text(element, ["SIGNAL-GROUP-REF", "SYSTEM-SIGNAL-GROUP-REF"])
        if group_ref:
            names.append(short_from_ref(group_ref))

        data_ref = first_descendant_text(element, ["TARGET-DATA-PROTOTYPE-REF"])
        if data_ref:
            names.append(short_from_ref(data_ref))

        for name in names:
            if name and name not in port_to_signals[port_ref]:
                port_to_signals[port_ref].append(name)

    return dict(port_to_signals)


def signals_for_port(
    port_ref: str,
    ports: Dict[str, PortInfo],
    port_signal_map: Dict[str, List[str]],
    interface_data: Dict[str, List[str]],
) -> List[str]:
    if port_ref in port_signal_map:
        return port_signal_map[port_ref]

    port = ports.get(port_ref)
    if port and port.interface_ref:
        if port.interface_ref in interface_data:
            return interface_data[port.interface_ref]
        return [short_from_ref(port.interface_ref)]

    return [short_from_ref(port_ref) or "(unknown)"]


def extract_connections(
    root: ET.Element,
    ports: Dict[str, PortInfo],
    port_signal_map: Dict[str, List[str]],
    interface_data: Dict[str, List[str]],
) -> List[Dict[str, str]]:
    connections: List[Dict[str, str]] = []

    for connector in root.iter():
        tag = local_name(connector.tag)
        if tag == "ASSEMBLY-SW-CONNECTOR":
            provider = first_descendant(connector, ["PROVIDER-IREF"])
            requester = first_descendant(connector, ["REQUESTER-IREF"])
            if provider is None or requester is None:
                continue
            source = endpoint_from_iref(provider, ["TARGET-P-PORT-REF"])
            target = endpoint_from_iref(requester, ["TARGET-R-PORT-REF"])
            connector_name = direct_text(connector, "SHORT-NAME")
            signals = signals_for_port(source.ref, ports, port_signal_map, interface_data)
            if not signals:
                signals = signals_for_port(target.ref, ports, port_signal_map, interface_data)
            connections.append(connection_row(tag, connector_name, source, target, signals))

        elif tag == "DELEGATION-SW-CONNECTOR":
            inner = first_descendant(connector, ["INNER-PORT-IREF"])
            outer_ref = first_descendant_text(connector, ["OUTER-PORT-REF"])
            if inner is None or not outer_ref:
                continue

            inner_is_provider = first_descendant(inner, ["TARGET-P-PORT-REF"]) is not None
            inner_endpoint = endpoint_from_iref(
                inner, ["TARGET-P-PORT-REF"] if inner_is_provider else ["TARGET-R-PORT-REF"]
            )
            outer_component, outer_port = component_port_from_ref(outer_ref)
            outer_endpoint = Endpoint(
                component=outer_component or "CompositionBoundary",
                port=outer_port,
                ref=outer_ref,
                direction="P" if inner_is_provider else "R",
            )
            connector_name = direct_text(connector, "SHORT-NAME")
            signals = signals_for_port(inner_endpoint.ref, ports, port_signal_map, interface_data)

            # A provided inner port delegates outward. A required inner port
            # receives from the composition boundary inward.
            if inner_is_provider:
                source, target = inner_endpoint, outer_endpoint
            else:
                source, target = outer_endpoint, inner_endpoint

            connections.append(connection_row(tag, connector_name, source, target, signals))

    return connections


def connection_row(
    connector_type: str,
    connector_name: str,
    source: Endpoint,
    target: Endpoint,
    signals: Sequence[str],
) -> Dict[str, str]:
    return {
        "connector_type": connector_type,
        "connector": connector_name,
        "source_component": source.component or "(unknown)",
        "source_port": source.port or "(unknown)",
        "signal_data_element": ", ".join(dict.fromkeys(signals)) if signals else "(unknown)",
        "target_port": target.port or "(unknown)",
        "target_component": target.component or "(unknown)",
        "source_ref": source.ref,
        "target_ref": target.ref,
    }


def write_connections_csv(connections: Sequence[Dict[str, str]], output_path: Path) -> None:
    fieldnames = [
        "source_component",
        "source_port",
        "signal_data_element",
        "target_port",
        "target_component",
        "connector",
        "connector_type",
        "source_ref",
        "target_ref",
    ]
    with output_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(connections)


def module_signal_rows(connections: Sequence[Dict[str, str]], module_name: str) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    for row in connections:
        is_source = row["source_component"] == module_name
        is_target = row["target_component"] == module_name
        if not is_source and not is_target:
            continue

        if is_source and is_target:
            direction = "Internal"
        elif is_source:
            direction = "Output"
        else:
            direction = "Input"

        signals = [item.strip() for item in row["signal_data_element"].split(",") if item.strip()]
        for signal in signals or ["(unknown)"]:
            rows.append(
                {
                    "module": module_name,
                    "direction": direction,
                    "signal_data_element": signal,
                    "source_component": row["source_component"],
                    "source_port": row["source_port"],
                    "target_component": row["target_component"],
                    "target_port": row["target_port"],
                    "connector": row["connector"],
                    "connector_type": row["connector_type"],
                    "source_ref": row["source_ref"],
                    "target_ref": row["target_ref"],
                }
            )
    return rows


def xlsx_col_name(index: int) -> str:
    name = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        name = chr(65 + remainder) + name
    return name


def write_module_signals_xlsx(
    connections: Sequence[Dict[str, str]],
    module_name: str,
    output_path: Path,
) -> int:
    """Write a real XLSX workbook for one module's input/output signals."""
    rows = module_signal_rows(connections, module_name)
    fieldnames = [
        "direction",
        "signal_data_element",
        "source_component",
        "source_port",
        "target_component",
        "target_port",
        "connector",
        "connector_type",
        "source_ref",
        "target_ref",
    ]
    headers = {
        "direction": "Direction",
        "signal_data_element": "Signal / Data Element",
        "source_component": "Source Component",
        "source_port": "Source Port",
        "target_component": "Target Component",
        "target_port": "Target Port",
        "connector": "Connector",
        "connector_type": "Connector Type",
        "source_ref": "Source Port Ref",
        "target_ref": "Target Port Ref",
    }

    def cell(ref: str, value: str, style: int = 0) -> str:
        style_attr = f' s="{style}"' if style else ""
        escaped = html.escape(value or "")
        return f'<c r="{ref}" t="inlineStr"{style_attr}><is><t>{escaped}</t></is></c>'

    def architecture_worksheet() -> str:
        max_rows = max(len(inputs), len(outputs), 1)
        widths = [26, 24, 34, 5, 30, 5, 34, 24, 26]
        cols = "".join(
            f'<col min="{index}" max="{index}" width="{width}" customWidth="1"/>'
            for index, width in enumerate(widths, start=1)
        )
        sheet_rows = [
            '<row r="1">' + cell("A1", f"Software Architecture View: {module_name}", 2) + "</row>",
            '<row r="3">'
            + cell("A3", "Input Signals", 3)
            + cell("E3", module_name, 4)
            + cell("G3", "Output Signals", 5)
            + "</row>",
            '<row r="4">'
            + cell("A4", "Source Component", 1)
            + cell("B4", "Source Port", 1)
            + cell("C4", "Signal / Data Element", 1)
            + cell("D4", "", 6)
            + cell("E4", "", 4)
            + cell("F4", "", 6)
            + cell("G4", "Signal / Data Element", 1)
            + cell("H4", "Target Port", 1)
            + cell("I4", "Target Component", 1)
            + "</row>",
        ]
        for offset in range(max_rows):
            row_index = offset + 5
            input_row = inputs[offset] if offset < len(inputs) else {}
            output_row = outputs[offset] if offset < len(outputs) else {}
            cells = [
                cell(f"A{row_index}", input_row.get("source_component", "")),
                cell(f"B{row_index}", input_row.get("source_port", "")),
                cell(f"C{row_index}", input_row.get("signal_data_element", "")),
                cell(f"D{row_index}", "<-", 6 if input_row else 0),
                cell(f"E{row_index}", module_name if input_row or output_row else "", 4),
                cell(f"F{row_index}", "->", 6 if output_row else 0),
                cell(f"G{row_index}", output_row.get("signal_data_element", "")),
                cell(f"H{row_index}", output_row.get("target_port", "")),
                cell(f"I{row_index}", output_row.get("target_component", "")),
            ]
            sheet_rows.append(f'<row r="{row_index}">{"".join(cells)}</row>')

        return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheetViews><sheetView workbookViewId="0"><pane ySplit="4" topLeftCell="A5" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>
  <cols>{cols}</cols>
  <sheetData>{"".join(sheet_rows)}</sheetData>
  <mergeCells count="4">
    <mergeCell ref="A1:I1"/>
    <mergeCell ref="A3:C3"/>
    <mergeCell ref="E3:E4"/>
    <mergeCell ref="G3:I3"/>
  </mergeCells>
</worksheet>"""

    def worksheet(sheet_rows: Sequence[Dict[str, str]]) -> str:
        column_count = len(fieldnames)
        final_column = xlsx_col_name(column_count)
        widths = [14, 34, 24, 24, 24, 24, 28, 26, 54, 54]
        cols = "".join(
            f'<col min="{index}" max="{index}" width="{width}" customWidth="1"/>'
            for index, width in enumerate(widths, start=1)
        )
        sheet_data: List[str] = []
        header_cells = [
            cell(f"{xlsx_col_name(index)}1", headers[field], 1)
            for index, field in enumerate(fieldnames, start=1)
        ]
        sheet_data.append(f'<row r="1">{"".join(header_cells)}</row>')
        for row_index, sheet_row in enumerate(sheet_rows, start=2):
            cells = [
                cell(f"{xlsx_col_name(col_index)}{row_index}", sheet_row.get(field, ""))
                for col_index, field in enumerate(fieldnames, start=1)
            ]
            sheet_data.append(f'<row r="{row_index}">{"".join(cells)}</row>')
        row_count = max(len(sheet_rows) + 1, 1)
        return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>
  <cols>{cols}</cols>
  <sheetData>{"".join(sheet_data)}</sheetData>
  <autoFilter ref="A1:{final_column}{row_count}"/>
</worksheet>"""

    inputs = [row for row in rows if row["direction"] in {"Input", "Internal"}]
    outputs = [row for row in rows if row["direction"] in {"Output", "Internal"}]
    files = {
        "[Content_Types].xml": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/worksheets/sheet3.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/worksheets/sheet4.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>""",
        "_rels/.rels": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>""",
        "xl/workbook.xml": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="Architecture" sheetId="1" r:id="rId1"/>
    <sheet name="Inputs" sheetId="2" r:id="rId2"/>
    <sheet name="Outputs" sheetId="3" r:id="rId3"/>
    <sheet name="All" sheetId="4" r:id="rId4"/>
  </sheets>
</workbook>""",
        "xl/_rels/workbook.xml.rels": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet3.xml"/>
  <Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet4.xml"/>
  <Relationship Id="rId5" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>""",
        "xl/styles.xml": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="4"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font><font><b/><sz val="15"/><color rgb="FF17324D"/><name val="Calibri"/></font><font><b/><sz val="12"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font></fonts>
  <fills count="7"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF1F4E78"/><bgColor indexed="64"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="FFD9EAF7"/><bgColor indexed="64"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="FF5B8DB8"/><bgColor indexed="64"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="FF17324D"/><bgColor indexed="64"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="FF6B9F7A"/><bgColor indexed="64"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="FFEAF2F8"/><bgColor indexed="64"/></patternFill></fill></fills>
  <borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border><border><left style="thin"><color rgb="FFB7C9D6"/></left><right style="thin"><color rgb="FFB7C9D6"/></right><top style="thin"><color rgb="FFB7C9D6"/></top><bottom style="thin"><color rgb="FFB7C9D6"/></bottom><diagonal/></border></borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="7"><xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1"><alignment vertical="top" wrapText="1"/></xf><xf numFmtId="0" fontId="1" fillId="1" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf><xf numFmtId="0" fontId="2" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment horizontal="center" vertical="center"/></xf><xf numFmtId="0" fontId="3" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment horizontal="center" vertical="center"/></xf><xf numFmtId="0" fontId="3" fillId="4" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf><xf numFmtId="0" fontId="3" fillId="5" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment horizontal="center" vertical="center"/></xf><xf numFmtId="0" fontId="2" fillId="6" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment horizontal="center" vertical="center"/></xf></cellXfs>
  <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>""",
        "xl/worksheets/sheet1.xml": architecture_worksheet(),
        "xl/worksheets/sheet2.xml": worksheet(inputs),
        "xl/worksheets/sheet3.xml": worksheet(outputs),
        "xl/worksheets/sheet4.xml": worksheet(rows),
    }
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as workbook_zip:
        for filename, content in files.items():
            workbook_zip.writestr(filename, content)
    return len(rows)


def signal_trace_rows(connections: Sequence[Dict[str, str]], signal_names: Sequence[str]) -> List[Dict[str, str]]:
    selected = {name for name in signal_names if name}
    rows: List[Dict[str, str]] = []
    for row in connections:
        signals = [item.strip() for item in row["signal_data_element"].split(",") if item.strip()]
        for signal in signals or ["(unknown)"]:
            if signal not in selected:
                continue
            rows.append(
                {
                    "signal_data_element": signal,
                    "source_component": row["source_component"],
                    "source_port": row["source_port"],
                    "target_component": row["target_component"],
                    "target_port": row["target_port"],
                    "connector": row["connector"],
                    "connector_type": row["connector_type"],
                    "source_ref": row["source_ref"],
                    "target_ref": row["target_ref"],
                }
            )
    return rows


def write_signal_traces_xlsx(
    connections: Sequence[Dict[str, str]],
    signal_names: Sequence[str],
    output_path: Path,
) -> int:
    """Write a real XLSX workbook for selected signal source/destination traces."""
    rows = signal_trace_rows(connections, signal_names)
    selected_label = ", ".join(signal_names[:3])
    if len(signal_names) > 3:
        selected_label += f" +{len(signal_names) - 3} more"

    fieldnames = [
        "signal_data_element",
        "source_component",
        "source_port",
        "target_component",
        "target_port",
        "connector",
        "connector_type",
        "source_ref",
        "target_ref",
    ]
    headers = {
        "signal_data_element": "Signal / Data Element",
        "source_component": "Source Component",
        "source_port": "Source Port",
        "target_component": "Target Component",
        "target_port": "Target Port",
        "connector": "Connector",
        "connector_type": "Connector Type",
        "source_ref": "Source Port Ref",
        "target_ref": "Target Port Ref",
    }

    def cell(ref: str, value: str, style: int = 0) -> str:
        style_attr = f' s="{style}"' if style else ""
        escaped = html.escape(value or "")
        return f'<c r="{ref}" t="inlineStr"{style_attr}><is><t>{escaped}</t></is></c>'

    def trace_worksheet() -> str:
        widths = [28, 24, 5, 36, 5, 24, 28]
        cols = "".join(
            f'<col min="{index}" max="{index}" width="{width}" customWidth="1"/>'
            for index, width in enumerate(widths, start=1)
        )
        sheet_rows = [
            '<row r="1">' + cell("A1", f"Signal Source / Destination Trace: {selected_label}", 2) + "</row>",
            '<row r="3">'
            + cell("A3", "Source", 3)
            + cell("D3", "Signal", 4)
            + cell("F3", "Destination", 5)
            + "</row>",
            '<row r="4">'
            + cell("A4", "Source Component", 1)
            + cell("B4", "Source Port", 1)
            + cell("C4", "", 6)
            + cell("D4", "Signal / Data Element", 1)
            + cell("E4", "", 6)
            + cell("F4", "Target Port", 1)
            + cell("G4", "Target Component", 1)
            + "</row>",
        ]
        for row_index, trace_row in enumerate(rows, start=5):
            cells = [
                cell(f"A{row_index}", trace_row["source_component"]),
                cell(f"B{row_index}", trace_row["source_port"]),
                cell(f"C{row_index}", "->", 6),
                cell(f"D{row_index}", trace_row["signal_data_element"], 4),
                cell(f"E{row_index}", "->", 6),
                cell(f"F{row_index}", trace_row["target_port"]),
                cell(f"G{row_index}", trace_row["target_component"]),
            ]
            sheet_rows.append(f'<row r="{row_index}">{"".join(cells)}</row>')

        return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheetViews><sheetView workbookViewId="0"><pane ySplit="4" topLeftCell="A5" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>
  <cols>{cols}</cols>
  <sheetData>{"".join(sheet_rows)}</sheetData>
  <mergeCells count="3">
    <mergeCell ref="A1:G1"/>
    <mergeCell ref="A3:B3"/>
    <mergeCell ref="F3:G3"/>
  </mergeCells>
</worksheet>"""

    def detail_worksheet() -> str:
        final_column = xlsx_col_name(len(fieldnames))
        widths = [36, 26, 24, 26, 24, 28, 26, 54, 54]
        cols = "".join(
            f'<col min="{index}" max="{index}" width="{width}" customWidth="1"/>'
            for index, width in enumerate(widths, start=1)
        )
        sheet_data: List[str] = []
        header_cells = [
            cell(f"{xlsx_col_name(index)}1", headers[field], 1)
            for index, field in enumerate(fieldnames, start=1)
        ]
        sheet_data.append(f'<row r="1">{"".join(header_cells)}</row>')
        for row_index, trace_row in enumerate(rows, start=2):
            cells = [
                cell(f"{xlsx_col_name(col_index)}{row_index}", trace_row.get(field, ""))
                for col_index, field in enumerate(fieldnames, start=1)
            ]
            sheet_data.append(f'<row r="{row_index}">{"".join(cells)}</row>')
        row_count = max(len(rows) + 1, 1)
        return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>
  <cols>{cols}</cols>
  <sheetData>{"".join(sheet_data)}</sheetData>
  <autoFilter ref="A1:{final_column}{row_count}"/>
</worksheet>"""

    files = {
        "[Content_Types].xml": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>""",
        "_rels/.rels": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>""",
        "xl/workbook.xml": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="Signal Trace" sheetId="1" r:id="rId1"/>
    <sheet name="All" sheetId="2" r:id="rId2"/>
  </sheets>
</workbook>""",
        "xl/_rels/workbook.xml.rels": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>""",
        "xl/styles.xml": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="4"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font><font><b/><sz val="15"/><color rgb="FF17324D"/><name val="Calibri"/></font><font><b/><sz val="12"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font></fonts>
  <fills count="7"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF1F4E78"/><bgColor indexed="64"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="FFD9EAF7"/><bgColor indexed="64"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="FF5B8DB8"/><bgColor indexed="64"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="FF17324D"/><bgColor indexed="64"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="FF6B9F7A"/><bgColor indexed="64"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="FFEAF2F8"/><bgColor indexed="64"/></patternFill></fill></fills>
  <borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border><border><left style="thin"><color rgb="FFB7C9D6"/></left><right style="thin"><color rgb="FFB7C9D6"/></right><top style="thin"><color rgb="FFB7C9D6"/></top><bottom style="thin"><color rgb="FFB7C9D6"/></bottom><diagonal/></border></borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="7"><xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1"><alignment vertical="top" wrapText="1"/></xf><xf numFmtId="0" fontId="1" fillId="1" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf><xf numFmtId="0" fontId="2" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment horizontal="center" vertical="center"/></xf><xf numFmtId="0" fontId="3" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment horizontal="center" vertical="center"/></xf><xf numFmtId="0" fontId="3" fillId="4" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf><xf numFmtId="0" fontId="3" fillId="5" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment horizontal="center" vertical="center"/></xf><xf numFmtId="0" fontId="2" fillId="6" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment horizontal="center" vertical="center"/></xf></cellXfs>
  <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>""",
        "xl/worksheets/sheet1.xml": trace_worksheet(),
        "xl/worksheets/sheet2.xml": detail_worksheet(),
    }
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as workbook_zip:
        for filename, content in files.items():
            workbook_zip.writestr(filename, content)
    return len(rows)


def aggregate_edges(connections: Sequence[Dict[str, str]]) -> Dict[Tuple[str, str], List[Dict[str, str]]]:
    edges: DefaultDict[Tuple[str, str], List[Dict[str, str]]] = defaultdict(list)
    for row in connections:
        edges[(row["source_component"], row["target_component"])].append(row)
    return dict(edges)


def write_dot(connections: Sequence[Dict[str, str]], output_path: Path) -> None:
    edges = aggregate_edges(connections)
    nodes = sorted({node for edge in edges for node in edge})

    def quote(value: str) -> str:
        return json.dumps(value)

    with output_path.open("w", encoding="utf-8") as handle:
        handle.write("digraph arxml_signal_flow {\n")
        handle.write("  graph [rankdir=LR, overlap=false, splines=true];\n")
        handle.write('  node [shape=box, style="rounded,filled", fillcolor="#eef5ff", color="#4f6f91"];\n')
        handle.write('  edge [color="#4f5f6f", arrowsize=0.7, fontsize=9];\n')
        for node in nodes:
            handle.write(f"  {quote(node)};\n")
        for (source, target), rows in sorted(edges.items()):
            examples = ", ".join(row["source_port"] for row in rows[:3])
            label = f"{len(rows)} connector(s)"
            if examples:
                label += f": {examples}"
            if len(rows) > 3:
                label += ", ..."
            handle.write(f"  {quote(source)} -> {quote(target)} [label={quote(label)}];\n")
        handle.write("}\n")


def write_builtin_html(connections: Sequence[Dict[str, str]], output_path: Path, title: str) -> None:
    def split_signals(value: str) -> List[str]:
        return [item.strip() for item in value.split(",") if item.strip()]

    view_rows = []
    signal_counter: Counter[str] = Counter()
    for row in connections:
        signals = split_signals(row["signal_data_element"])
        signal_counter.update(signals)
        view_rows.append(
            {
                "source_component": row["source_component"],
                "source_port": row["source_port"],
                "signals": signals,
                "target_port": row["target_port"],
                "target_component": row["target_component"],
                "connector": row["connector"],
                "connector_type": row["connector_type"],
            }
        )

    signal_names = sorted(signal_counter)
    top_signals = [name for name, _count in signal_counter.most_common(40)]
    rows_json = json.dumps(view_rows, ensure_ascii=False)
    signals_json = json.dumps(signal_names, ensure_ascii=False)
    top_signals_json = json.dumps(top_signals, ensure_ascii=False)
    counts_json = json.dumps(signal_counter, ensure_ascii=False)

    document = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>{html.escape(title)}</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: Arial, sans-serif;
      color: #17202a;
      background: #f4f7fa;
    }}
    header {{
      height: 56px;
      padding: 12px 18px;
      background: #102a43;
      color: white;
      display: flex;
      align-items: center;
      gap: 18px;
    }}
    h1 {{ margin: 0; font-size: 18px; font-weight: 700; }}
    .shell {{
      display: grid;
      grid-template-columns: 340px minmax(0, 1fr);
      height: calc(100vh - 56px);
      min-height: 640px;
    }}
    aside {{
      border-right: 1px solid #cfd9e4;
      background: white;
      padding: 16px;
      overflow: auto;
    }}
    main {{
      min-width: 0;
      display: grid;
      grid-template-rows: auto minmax(320px, 1fr) minmax(180px, 35%);
      gap: 12px;
      padding: 14px;
      overflow: hidden;
    }}
    label {{ display: block; font-size: 12px; font-weight: 700; margin-bottom: 6px; color: #334e68; }}
    input, select, button {{
      width: 100%;
      min-height: 34px;
      border: 1px solid #bcccdc;
      border-radius: 6px;
      background: white;
      color: #102a43;
      font-size: 13px;
      padding: 7px 9px;
    }}
    button {{
      cursor: pointer;
      border-color: #1f77b4;
      background: #1f77b4;
      color: white;
      font-weight: 700;
    }}
    .control {{ margin-bottom: 14px; }}
    .quick-list {{
      display: grid;
      gap: 6px;
      margin-top: 8px;
    }}
    .quick-list button {{
      min-height: 30px;
      text-align: left;
      border-color: #d8e0e8;
      background: #f7fafc;
      color: #243b53;
      font-weight: 400;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }}
    .quick-list button:hover {{ border-color: #1f77b4; color: #0b5b91; }}
    .hint {{ color: #627d98; font-size: 12px; line-height: 1.45; margin-top: 10px; }}
    .summary {{
      display: grid;
      grid-template-columns: repeat(4, minmax(120px, 1fr));
      gap: 10px;
    }}
    .metric {{
      background: white;
      border: 1px solid #d8e0e8;
      border-radius: 6px;
      padding: 10px 12px;
      min-width: 0;
    }}
    .metric span {{ display: block; font-size: 11px; color: #627d98; margin-bottom: 3px; }}
    .metric strong {{ display: block; font-size: 19px; color: #102a43; overflow: hidden; text-overflow: ellipsis; }}
    .graph {{
      position: relative;
      min-height: 0;
      background: white;
      border: 1px solid #d8e0e8;
      border-radius: 6px;
      overflow: hidden;
      cursor: grab;
      user-select: none;
      touch-action: none;
    }}
    .graph:active {{ cursor: grabbing; }}
    svg {{ display: block; width: 100%; height: 100%; min-height: 320px; }}
    .zoom-help {{
      position: absolute;
      right: 10px;
      top: 10px;
      background: rgba(255, 255, 255, 0.88);
      border: 1px solid #d8e0e8;
      border-radius: 6px;
      color: #627d98;
      font-size: 11px;
      padding: 5px 8px;
      pointer-events: none;
    }}
    .node rect {{ fill: #eef5ff; stroke: #47709c; stroke-width: 1.2; rx: 5; }}
    .node text {{ fill: #102a43; font-size: 12px; font-weight: 700; }}
    .edge {{ stroke: #657786; stroke-opacity: 0.62; fill: none; }}
    .edge-label {{ fill: #334e68; font-size: 10px; }}
    .empty {{
      height: 100%;
      display: flex;
      align-items: center;
      justify-content: center;
      color: #627d98;
      font-size: 14px;
    }}
    .table-wrap {{
      min-height: 0;
      overflow: auto;
      border: 1px solid #d8e0e8;
      border-radius: 6px;
      background: white;
    }}
    table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
    th, td {{ border-bottom: 1px solid #e6edf3; padding: 6px 8px; text-align: left; vertical-align: top; }}
    th {{ position: sticky; top: 0; background: #e9eef4; z-index: 1; }}
    tr:nth-child(even) {{ background: #f8fafc; }}
    @media (max-width: 900px) {{
      .shell {{ grid-template-columns: 1fr; height: auto; }}
      aside {{ border-right: 0; border-bottom: 1px solid #cfd9e4; }}
      main {{ height: 900px; }}
      .summary {{ grid-template-columns: repeat(2, minmax(120px, 1fr)); }}
    }}
  </style>
</head>
<body>
  <header><h1>{html.escape(title)}</h1></header>
  <div class="shell">
    <aside>
      <div class="control">
        <label for="signalInput">Signal / Data Element</label>
        <input id="signalInput" list="signalOptions" placeholder="Type or select a signal">
        <datalist id="signalOptions"></datalist>
      </div>
      <div class="control">
        <button id="showSignal">Show Related Modules</button>
      </div>
      <div class="control">
        <label for="componentFilter">Module Filter</label>
        <input id="componentFilter" placeholder="Optional component name filter">
      </div>
      <div class="control">
        <label>Most Connected Signals</label>
        <div id="quickSignals" class="quick-list"></div>
      </div>
      <p class="hint">
        Select exactly one signal to redraw the graph. The view includes only matching connectors,
        source modules, target modules, ports, and connector names.
      </p>
    </aside>
    <main>
      <section class="summary">
        <div class="metric"><span>Selected Signal</span><strong id="selectedMetric">None</strong></div>
        <div class="metric"><span>Related Modules</span><strong id="moduleMetric">0</strong></div>
        <div class="metric"><span>Connections</span><strong id="connectionMetric">0</strong></div>
        <div class="metric"><span>Available Signals</span><strong>{len(signal_names)}</strong></div>
      </section>
      <section id="graph" class="graph">
        <div class="empty">Select a signal from the left pane.</div>
      </section>
      <section class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Source Component</th><th>Source Port</th><th>Signal/Data Element</th>
              <th>Target Port</th><th>Target Component</th><th>Connector</th><th>Type</th>
            </tr>
          </thead>
          <tbody id="connectionRows"></tbody>
        </table>
      </section>
    </main>
  </div>
  <script>
    const CONNECTIONS = {rows_json};
    const SIGNALS = {signals_json};
    const TOP_SIGNALS = {top_signals_json};
    const SIGNAL_COUNTS = {counts_json};
    const signalInput = document.getElementById('signalInput');
    const componentFilter = document.getElementById('componentFilter');
    const graph = document.getElementById('graph');
    const rowsBody = document.getElementById('connectionRows');
    const selectedMetric = document.getElementById('selectedMetric');
    const moduleMetric = document.getElementById('moduleMetric');
    const connectionMetric = document.getElementById('connectionMetric');
    let graphView = null;
    let panStart = null;

    function escapeText(value) {{
      return String(value ?? '').replace(/[&<>"']/g, (ch) => ({{
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
      }}[ch]));
    }}

    function buildSignalControls() {{
      const options = document.getElementById('signalOptions');
      options.innerHTML = SIGNALS.map((signal) => `<option value="${{escapeText(signal)}}"></option>`).join('');
      const quick = document.getElementById('quickSignals');
      quick.innerHTML = TOP_SIGNALS.map((signal) =>
        `<button type="button" title="${{escapeText(signal)}}">${{escapeText(signal)}} (${{SIGNAL_COUNTS[signal]}})</button>`
      ).join('');
      quick.querySelectorAll('button').forEach((button, index) => {{
        button.addEventListener('click', () => {{
          signalInput.value = TOP_SIGNALS[index];
          renderSelectedSignal();
        }});
      }});
    }}

    function rowsForSelection(signal) {{
      const moduleNeedle = componentFilter.value.trim().toLowerCase();
      return CONNECTIONS.filter((row) => {{
        const signalMatch = row.signals.includes(signal);
        if (!signalMatch) return false;
        if (!moduleNeedle) return true;
        return row.source_component.toLowerCase().includes(moduleNeedle)
          || row.target_component.toLowerCase().includes(moduleNeedle);
      }});
    }}

    function summarizeEdges(rows) {{
      const edgeMap = new Map();
      for (const row of rows) {{
        const key = `${{row.source_component}}\\u0000${{row.target_component}}`;
        if (!edgeMap.has(key)) {{
          edgeMap.set(key, {{
            source: row.source_component,
            target: row.target_component,
            count: 0,
            ports: new Set(),
            connectors: new Set()
          }});
        }}
        const edge = edgeMap.get(key);
        edge.count += 1;
        edge.ports.add(`${{row.source_port}} -> ${{row.target_port}}`);
        edge.connectors.add(row.connector);
      }}
      return [...edgeMap.values()];
    }}

    function layoutNodes(rows) {{
      const sourceCounts = new Map();
      const targetCounts = new Map();
      for (const row of rows) {{
        sourceCounts.set(row.source_component, (sourceCounts.get(row.source_component) || 0) + 1);
        targetCounts.set(row.target_component, (targetCounts.get(row.target_component) || 0) + 1);
      }}
      const names = [...new Set([...sourceCounts.keys(), ...targetCounts.keys()])].sort();
      const left = names.filter((name) => !targetCounts.has(name));
      const middle = names.filter((name) => sourceCounts.has(name) && targetCounts.has(name));
      const right = names.filter((name) => !sourceCounts.has(name));
      const columns = [
        {{ x: 160, nodes: left }},
        {{ x: 470, nodes: middle }},
        {{ x: 780, nodes: right }}
      ];
      const positions = new Map();
      let maxRows = 1;
      for (const column of columns) maxRows = Math.max(maxRows, column.nodes.length);
      const height = Math.max(360, maxRows * 54 + 80);
      for (const column of columns) {{
        const gap = height / (column.nodes.length + 1 || 2);
        column.nodes.forEach((name, index) => {{
          positions.set(name, {{ x: column.x, y: gap * (index + 1) }});
        }});
      }}
      return {{ positions, height, nodeCount: names.length }};
    }}

    function renderGraph(rows) {{
      if (!rows.length) {{
        graph.innerHTML = '<div class="empty">No connectors match this signal and module filter.</div>';
        graphView = null;
        return;
      }}
      const edges = summarizeEdges(rows);
      const {{ positions, height }} = layoutNodes(rows);
      const width = 940;
      const maxCount = Math.max(...edges.map((edge) => edge.count), 1);
      const edgeSvg = edges.map((edge) => {{
        const a = positions.get(edge.source);
        const b = positions.get(edge.target);
        const width = 1.2 + Math.min(5, 5 * edge.count / maxCount);
        const labelX = (a.x + b.x) / 2;
        const labelY = (a.y + b.y) / 2 - 4;
        const title = `${{edge.source}} -> ${{edge.target}}\\n${{edge.count}} connection(s)\\n${{[...edge.ports].slice(0, 8).join('\\n')}}`;
        return `
          <path class="edge" d="M ${{a.x + 86}} ${{a.y}} C ${{a.x + 170}} ${{a.y}}, ${{b.x - 170}} ${{b.y}}, ${{b.x - 86}} ${{b.y}}"
            stroke-width="${{width.toFixed(2)}}" marker-end="url(#arrow)"><title>${{escapeText(title)}}</title></path>
          <text class="edge-label" x="${{labelX}}" y="${{labelY}}" text-anchor="middle">${{edge.count}}</text>`;
      }}).join('');
      const nodeSvg = [...positions.entries()].map(([name, pos]) => {{
        const shortName = name.length > 24 ? `${{name.slice(0, 21)}}...` : name;
        return `
          <g class="node" transform="translate(${{pos.x - 86}}, ${{pos.y - 16}})">
            <rect width="172" height="32"></rect>
            <text x="86" y="20" text-anchor="middle"><title>${{escapeText(name)}}</title>${{escapeText(shortName)}}</text>
          </g>`;
      }}).join('');
      graph.innerHTML = `
        <div class="zoom-help">Wheel to zoom · drag to pan</div>
        <svg id="signalGraphSvg" viewBox="0 0 ${{width}} ${{height}}" role="img" aria-label="Selected signal flow graph">
          <defs>
            <marker id="arrow" markerWidth="10" markerHeight="10" refX="8" refY="3" orient="auto">
              <path d="M0,0 L0,6 L9,3 z" fill="#657786"></path>
            </marker>
          </defs>
          ${{edgeSvg}}
          ${{nodeSvg}}
        </svg>`;
      graphView = {{ x: 0, y: 0, width, height, baseWidth: width, baseHeight: height }};
      applyGraphViewBox();
    }}

    function graphSvg() {{
      return document.getElementById('signalGraphSvg');
    }}

    function applyGraphViewBox() {{
      const svg = graphSvg();
      if (!svg || !graphView) return;
      svg.setAttribute(
        'viewBox',
        `${{graphView.x}} ${{graphView.y}} ${{graphView.width}} ${{graphView.height}}`
      );
    }}

    function clampGraphView() {{
      if (!graphView) return;
      const minWidth = graphView.baseWidth * 0.08;
      const maxWidth = graphView.baseWidth * 3.0;
      graphView.width = Math.max(minWidth, Math.min(maxWidth, graphView.width));
      graphView.height = Math.max(
        graphView.baseHeight * 0.08,
        Math.min(graphView.baseHeight * 3.0, graphView.height)
      );
    }}

    function zoomGraphAt(event) {{
      const svg = graphSvg();
      if (!svg || !graphView) return;
      event.preventDefault();
      const rect = svg.getBoundingClientRect();
      const rx = (event.clientX - rect.left) / Math.max(rect.width, 1);
      const ry = (event.clientY - rect.top) / Math.max(rect.height, 1);
      const pointerX = graphView.x + rx * graphView.width;
      const pointerY = graphView.y + ry * graphView.height;
      const zoomFactor = event.deltaY < 0 ? 0.86 : 1.16;
      graphView.width *= zoomFactor;
      graphView.height *= zoomFactor;
      clampGraphView();
      graphView.x = pointerX - rx * graphView.width;
      graphView.y = pointerY - ry * graphView.height;
      applyGraphViewBox();
    }}

    function startPan(event) {{
      if (!graphView || !graphSvg()) return;
      panStart = {{
        clientX: event.clientX,
        clientY: event.clientY,
        x: graphView.x,
        y: graphView.y,
      }};
      graph.setPointerCapture?.(event.pointerId);
    }}

    function movePan(event) {{
      const svg = graphSvg();
      if (!panStart || !graphView || !svg) return;
      const rect = svg.getBoundingClientRect();
      const dx = (event.clientX - panStart.clientX) * graphView.width / Math.max(rect.width, 1);
      const dy = (event.clientY - panStart.clientY) * graphView.height / Math.max(rect.height, 1);
      graphView.x = panStart.x - dx;
      graphView.y = panStart.y - dy;
      applyGraphViewBox();
    }}

    function endPan(event) {{
      panStart = null;
      if (event?.pointerId !== undefined) graph.releasePointerCapture?.(event.pointerId);
    }}

    function renderTable(rows, signal) {{
      const limit = 1000;
      const visible = rows.slice(0, limit);
      rowsBody.innerHTML = visible.map((row) => `
        <tr>
          <td>${{escapeText(row.source_component)}}</td>
          <td>${{escapeText(row.source_port)}}</td>
          <td>${{escapeText(signal)}}</td>
          <td>${{escapeText(row.target_port)}}</td>
          <td>${{escapeText(row.target_component)}}</td>
          <td>${{escapeText(row.connector)}}</td>
          <td>${{escapeText(row.connector_type)}}</td>
        </tr>`).join('');
      if (rows.length > limit) {{
        rowsBody.insertAdjacentHTML('beforeend',
          `<tr><td colspan="7">Showing first ${{limit}} of ${{rows.length}} matching rows. Narrow with the module filter.</td></tr>`);
      }}
    }}

    function renderSelectedSignal() {{
      const signal = signalInput.value.trim();
      if (!signal) return;
      const rows = rowsForSelection(signal);
      const modules = new Set();
      rows.forEach((row) => {{
        modules.add(row.source_component);
        modules.add(row.target_component);
      }});
      selectedMetric.textContent = signal;
      moduleMetric.textContent = modules.size;
      connectionMetric.textContent = rows.length;
      renderGraph(rows);
      renderTable(rows, signal);
    }}

    document.getElementById('showSignal').addEventListener('click', renderSelectedSignal);
    signalInput.addEventListener('keydown', (event) => {{
      if (event.key === 'Enter') renderSelectedSignal();
    }});
    componentFilter.addEventListener('input', () => {{
      if (signalInput.value.trim()) renderSelectedSignal();
    }});
    graph.addEventListener('wheel', zoomGraphAt, {{ passive: false }});
    graph.addEventListener('pointerdown', startPan);
    graph.addEventListener('pointermove', movePan);
    graph.addEventListener('pointerup', endPan);
    graph.addEventListener('pointercancel', endPan);
    graph.addEventListener('pointerleave', endPan);

    buildSignalControls();
  </script>
</body>
</html>
"""
    output_path.write_text(document, encoding="utf-8")


def write_pyvis_html(connections: Sequence[Dict[str, str]], output_path: Path) -> bool:
    try:
        from pyvis.network import Network  # type: ignore
    except ImportError:
        return False

    edges = aggregate_edges(connections)
    net = Network(height="900px", width="100%", directed=True, notebook=False)
    net.barnes_hut(gravity=-4500, central_gravity=0.2, spring_length=180)
    for node in sorted({node for edge in edges for node in edge}):
        net.add_node(node, label=node, title=node)
    for (source, target), rows in edges.items():
        title = "<br>".join(
            html.escape(f"{row['source_port']} -> {row['target_port']}: {row['signal_data_element']}")
            for row in rows[:20]
        )
        if len(rows) > 20:
            title += f"<br>... {len(rows) - 20} more"
        net.add_edge(source, target, value=len(rows), title=title, label=str(len(rows)))
    net.write_html(str(output_path), notebook=False)
    return True


def write_networkx_png(connections: Sequence[Dict[str, str]], output_path: Path) -> bool:
    try:
        import matplotlib.pyplot as plt  # type: ignore
        import networkx as nx  # type: ignore
    except ImportError:
        return False

    edges = aggregate_edges(connections)
    graph = nx.DiGraph()
    for (source, target), rows in edges.items():
        graph.add_edge(source, target, weight=len(rows), label=str(len(rows)))

    node_count = max(graph.number_of_nodes(), 1)
    figure_size = (max(12, min(36, node_count * 0.35)), max(8, min(28, node_count * 0.25)))
    plt.figure(figsize=figure_size)
    pos = nx.spring_layout(graph, k=1.8 / math.sqrt(node_count), iterations=80, seed=7)
    weights = [1 + min(6, graph[u][v]["weight"] / 5) for u, v in graph.edges()]
    nx.draw_networkx_nodes(graph, pos, node_size=900, node_color="#dceeff", edgecolors="#47709c")
    nx.draw_networkx_edges(
        graph,
        pos,
        arrows=True,
        arrowstyle="-|>",
        arrowsize=14,
        width=weights,
        alpha=0.55,
        edge_color="#4f5f6f",
        connectionstyle="arc3,rad=0.08",
    )
    nx.draw_networkx_labels(graph, pos, font_size=7)
    edge_labels = {(u, v): graph[u][v]["label"] for u, v in graph.edges()}
    nx.draw_networkx_edge_labels(graph, pos, edge_labels=edge_labels, font_size=6)
    plt.axis("off")
    plt.tight_layout()
    plt.savefig(output_path, dpi=180)
    plt.close()
    return True


def print_summary(connections: Sequence[Dict[str, str]], output_files: Sequence[Path]) -> None:
    pair_counts = Counter((row["source_component"], row["target_component"]) for row in connections)
    connector_type_counts = Counter(row["connector_type"] for row in connections)
    components = sorted(
        {row["source_component"] for row in connections} | {row["target_component"] for row in connections}
    )

    print("ARXML signal-flow summary")
    print(f"  Components in graph: {len(components)}")
    print(f"  Connector rows:       {len(connections)}")
    for connector_type, count in sorted(connector_type_counts.items()):
        print(f"  {connector_type}: {count}")

    print("\nTop component-to-component paths:")
    for (source, target), count in pair_counts.most_common(20):
        print(f"  {source} -> {target}: {count}")

    print("\nSample connections:")
    for row in connections[:20]:
        print(
            "  "
            f"{row['source_component']}.{row['source_port']} -> "
            f"{row['target_component']}.{row['target_port']} "
            f"[{row['signal_data_element']}]"
        )

    print("\nOutputs:")
    for path in output_files:
        print(f"  {path}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Parse AUTOSAR ARXML and visualize Software Component signal flow."
    )
    parser.add_argument(
        "arxml",
        nargs="?",
        default=".",
        help="ARXML file or directory containing one .arxml file. Defaults to current directory.",
    )
    parser.add_argument(
        "--out-dir",
        default="arxml_signal_flow_out",
        help="Directory for CSV/DOT/HTML/PNG outputs.",
    )
    parser.add_argument(
        "--visual",
        choices=["auto", "html", "png", "both"],
        default="auto",
        help="Visualization format. HTML is an interactive signal-filtered viewer.",
    )
    parser.add_argument(
        "--module",
        help="Optional module name whose input/output signals should be exported to XLSX.",
    )
    parser.add_argument(
        "--module-excel",
        help="Optional output path for --module Excel export. Defaults to OUT_DIR/<arxml>_<module>_signals.xlsx.",
    )
    parser.add_argument(
        "--signal",
        action="append",
        default=[],
        help="Optional signal/data-element name to export source/destination traces. Repeat for multiple signals.",
    )
    parser.add_argument(
        "--signals-excel",
        help="Optional output path for --signal Excel export. Defaults to OUT_DIR/<arxml>_signal_traces.xlsx.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    arxml_path = find_arxml_file(args.arxml)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"Parsing {arxml_path} ...")
    root = parse_xml(arxml_path)

    print("Indexing components and ports ...")
    _components, ports = build_model_index(root)
    interface_paths = {path: port.interface_ref for path, port in ports.items()}

    print("Extracting signal/data mappings ...")
    interface_data = extract_interface_data(root, interface_paths)
    port_signal_map = extract_signal_mappings(root)

    print("Resolving connectors ...")
    connections = extract_connections(root, ports, port_signal_map, interface_data)
    if not connections:
        print("No ASSEMBLY-SW-CONNECTOR or DELEGATION-SW-CONNECTOR connections found.")
        return 1

    base = arxml_path.stem
    csv_path = out_dir / f"{base}_connections.csv"
    dot_path = out_dir / f"{base}_signal_flow.dot"
    html_path = out_dir / f"{base}_signal_flow.html"
    png_path = out_dir / f"{base}_signal_flow.png"

    write_connections_csv(connections, csv_path)
    write_dot(connections, dot_path)

    outputs: List[Path] = [csv_path, dot_path]
    if args.module:
        safe_module = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in args.module)
        module_excel_path = Path(args.module_excel) if args.module_excel else out_dir / f"{base}_{safe_module}_signals.xlsx"
        module_excel_path.parent.mkdir(parents=True, exist_ok=True)
        module_row_count = write_module_signals_xlsx(connections, args.module, module_excel_path)
        outputs.append(module_excel_path)
        if module_row_count == 0:
            print(f"Warning: no input/output signal rows found for module: {args.module}")

    if args.signal:
        safe_signal = "signal_traces" if len(args.signal) > 1 else "".join(
            ch if ch.isalnum() or ch in "._-" else "_" for ch in args.signal[0]
        )
        signals_excel_path = Path(args.signals_excel) if args.signals_excel else out_dir / f"{base}_{safe_signal}.xlsx"
        signals_excel_path.parent.mkdir(parents=True, exist_ok=True)
        signal_row_count = write_signal_traces_xlsx(connections, args.signal, signals_excel_path)
        outputs.append(signals_excel_path)
        if signal_row_count == 0:
            print(f"Warning: no source/destination rows found for signal(s): {', '.join(args.signal)}")

    visual_done = False
    if args.visual in {"auto", "html", "both"}:
        write_builtin_html(connections, html_path, f"{base} AUTOSAR Signal Flow")
        visual_done = True
        outputs.append(html_path)

    if args.visual in {"auto", "png", "both"}:
        png_done = write_networkx_png(connections, png_path)
        if png_done:
            outputs.append(png_path)
            visual_done = True
        elif args.visual == "png":
            print("PNG output requires networkx and matplotlib. Wrote CSV/DOT only.")

    if not visual_done:
        write_builtin_html(connections, html_path, f"{base} AUTOSAR Signal Flow")
        outputs.append(html_path)

    print_summary(connections, outputs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
