# AUTOSAR Signal Flow Viewer

Standalone browser tool for visualizing AUTOSAR ARXML signal flow.

## What It Does

- Opens an `.arxml` file directly in the browser.
- Parses software-component connectors locally on the machine.
- Lets you select multiple signals and multiple modules.
- Shows only related module-to-module paths.
- Exports a selected module's input and output signals to a formatted `.xlsx`
  workbook, including source and target ports.
- Exports selected signal source/destination traces to a formatted `.xlsx`
  workbook.
- Supports wheel zoom, drag pan, and hover explanations for modules/arrows.

No server, internet access, Python package, or ARXML upload is required.

## Quick Start

Open `index.html` in a modern browser, then choose your `.arxml` file.

To export one module's signals, select exactly one module or type the module
name, then click **Export Module Signals to Excel**. The workbook contains
an architecture-style first sheet plus separate `Inputs`, `Outputs`, and `All`
detail sheets.

To export source and destination paths for specific signals, select one or more
signals or type a signal name, then click **Export Selected Signal
Sources/Destinations**. The workbook contains a `Signal Trace` architecture-style
sheet plus an `All` detail sheet.

Recommended browsers:

- Chrome
- Edge
- Safari
- Firefox

Large ARXML files can take several seconds to parse.

## Optional Local Server

If your browser blocks local file access or feels slow from `file://`, run:

```bash
python3 serve.py
```

Then open:

```text
http://127.0.0.1:8765
```

## Deploying To Another Machine

Copy this whole folder or the zip archive to the target machine.

The target machine only needs a web browser. Python is optional and only needed for `serve.py`.

## Privacy

The ARXML is parsed in the browser. The file is not uploaded anywhere.
