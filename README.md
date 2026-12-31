[![PyPI](https://img.shields.io/pypi/v/mnt.designer?logo=pypi&style=flat-square)](https://pypi.org/project/mnt.designer/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg?style=flat-square)](https://opensource.org/licenses/MIT)
[![Bindings](https://img.shields.io/github/actions/workflow/status/cda-tum/mnt-designer/deploy.yml?branch=main&style=flat-square&logo=github&label=python)](https://github.com/cda-tum/mnt-designer/actions/workflows/deploy.yml)
[![Code style: Ruff][ruff-badge]][ruff-link]

# MNT Designer: A Comprehensive Design Tool for Field-coupled Nanocomputing (FCN)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/cda-tum/mnt-nanoplacer/main/docs/_static/mnt_light.svg" width="60%">
    <img src="https://raw.githubusercontent.com/cda-tum/mnt-nanoplacer/main/docs/_static/mnt_dark.svg" width="60%">
  </picture>
</p>

MNT Designer is an open-source browser tool for field-coupled nanocomputing (FCN). Start with Verilog or
draw a circuit by hand, check the layout against your logic, and export a cell-level design for simulation.

## Installation

Designer supports Python 3.11–3.14 and uses [pyfiction](https://pypi.org/project/mnt.pyfiction/) 0.9.x.
For an isolated installation, use [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.13.5 or newer.

```console
$ uv tool install --python 3.13 mnt.designer
$ mnt-designer
```

uv downloads Python 3.13 if needed. If `mnt-designer` is missing from your PATH, run `uv tool update-shell`
and restart your terminal. Update with `uv tool upgrade mnt.designer`.
For Python imports or development, use the [project environment](#development).

To try Designer without a persistent installation, use `uvx`. It caches dependencies after the first run.

```console
$ uvx --python 3.13 --from mnt.designer mnt-designer
```

### Install with pip

If you prefer pip, create and activate a virtual environment with a supported Python version.

```console
$ python3 -m venv .venv
$ source .venv/bin/activate
```

In fish, activate with `source .venv/bin/activate.fish`. In Windows PowerShell, use `.venv\Scripts\Activate.ps1`.

```console
$ python -m pip install --upgrade mnt.designer
$ mnt-designer
```

## Design and verification

`mnt-designer` opens <http://127.0.0.1:5001>. The command `mnt.designer` also works. Run `mnt-designer --help`
for options or `mnt-designer --port 5053 --no-browser` to choose a port and open the page yourself.
**Export your layout before stopping the server with Ctrl+C.**

For a first circuit, select **Try an example** in the Verilog editor, then **Orthogonal**. You can also write
Verilog, import a `.v` file, or use **Import layout** to open an existing `.fgl` file.

### Grids and clocking

To draw by hand, set the width and height, choose **Grid** and **Clocking**, then select **Apply**.
Select a gate and follow the instructions below the canvas. Press **Esc** to cancel the current tool.

- **Cartesian** supports 2DDWave (three or four phases), USE, RES, ESR, CFE, SRS and BANCS.
  Manual layouts also support ROW and Columnar.
- **Hexagonal** uses four-phase ROW clocking with even rows offset to the right. You can draw on this grid
  or choose **Hexagonal** in **Exact** to synthesize directly on it.

Tile shades show clock phases. Signals advance one phase per tile, wrapping back to phase 1.
Resizing preserves the clock map. Choose a new **Clocking** scheme and select **Apply** to change the
phases in place. Designer then checks the existing connections for rule violations. To switch grid types
on a populated canvas, use **Hexagonalize** or **Reset the layout**. Reset clears all gates and wires.

Drag the background to pan and scroll to zoom. On grids larger than 10,000 tiles, occupied tiles stay
visible at every scale. Zoom in to reveal and edit empty tiles in the visible area.

### Synthesis

- **Orthogonal** accepts networks of up to 500 nodes.
- **Exact** accepts up to 30 nodes and requires pyfiction with Z3. Set width, height or area limits in tiles.
  With fixed size enabled, supply an area or both dimensions. If you supply all three, Exact uses the smaller
  of the area and width × height. Set only the area to let Exact choose the aspect ratio.
- **GOLD** accepts up to 150 nodes. Set a seed to repeat random choices or leave it blank for a fresh seed.
  Time limits and multithreading can affect the result. Under **Advanced placement**, reserve empty tiles
  between inputs, allow one fewer tile per gap, or require straight inverters. Inputs and gaps must fit within
  10,000 tiles.
- **PLANE** avoids crossings by duplicating logic and, when needed, input pins. For example, `b#P2` carries
  the same signal as `b`. Designer checks the result against the Verilog. PLANE accepts up to 150 nodes and
  150 outputs, limits expansion to 500 nodes and produces layouts of at most 10,000 tiles.

Long operations show elapsed time and progress for the current stage. A moving bar indicates an unknown total.
Counts may restart for each SiDB gate.

### Verify and refine

**Design rules** highlights errors in red and warnings in amber. Use the arrows below the canvas to visit
affected tiles, or select a highlighted tile with no editing tool active. The report also lists issues without
a tile, such as a missing output. Use **Equivalence** to compare the layout with your Verilog.

Once a regular Cartesian 2DDWave layout passes the design rules, you can refine it.

- **Optimize** can move gates to improve placement.
- **Reduce wires** tries shorter routes for up to 10 seconds. Designer keeps a result only if it uses fewer
  wire tiles, passes design rules and preserves the logic.
- **Hexagonalize** converts the circuit to an editable hexagonal ROW grid. Designer checks the result for
  design-rule errors and equivalence before replacing the original.

**Hexagonalize**, SiDB previews, SiDB exports and SiDB gate design reject layouts with synchronization
delays, blocked tiles or blocked connections. These operations cannot preserve those constraints.

## Inspect and export layouts

Select **Inspect** beside the dimensions to see the gate counts, wires, fanouts and crossings, even on an
unfinished layout. Complete the output paths and resolve design-rule errors to see cycles per result and
critical path length, including wires and terminals.

Resolve design-rule errors before previewing or exporting cells. Choose a technology in **Inspect** to zoom
in and save the drawing. **Export** offers the same formats.

| Technology | Grid | Downloads |
| --- | --- | --- |
| QCA (QCA ONE) | Cartesian | SVG, QCADesigner (`.qca`) |
| Molecular QCA (SIM(7)) | Cartesian | SVG |
| SiDB (Bestagon) | Cartesian 2DDWave or hexagonal ROW | SVG, SiQAD (`.sqd`) |

Previews support up to 10,000 mapped cells. SiDB drawings omit empty lattice sites in previews and when
the circuit spans more than 100,000 dimers. QCA ONE uses a simplified SVG above 10,000 tiles.
For grids above 250,000 tiles, use FGL or QCADesigner instead of DOT or QCA SVG.

### Reopen a layout

**Import layout** reads Cartesian FGL files, including legacy layouts, and even-row hexagonal layouts with
regular four-phase ROW clocking. The canvas uses the imported phases and shows the signal direction even on
wires running north or west. Custom clock maps with an explicit phase per tile are limited to one million
tiles. The repeating schemes listed above have no such limit.

Complete missing connections and check the design rules before choosing **Export → Gate-level layout**.
Designer writes FGL v2, readable with fiction 0.9.0 or later. If a legacy layout has upper wires above empty
tiles, Designer offers to move them to the ground layer in the exported copy. Near the 5 MiB upload limit,
Designer removes indentation and warns you if the file may still be too large to reopen.

If PLANE duplicated inputs, keep the `[PLANE copies]` prefix in the layout name and all input names intact.
Equivalence checking ties numbered copies together only when the marker and complete set of names match.

## SiDB gate design

Choose **Export → Design SiDB gates…** to search for SiDB implementations and download SVG or SiQAD (`.sqd`).
Gate design comes with Designer and uses the same layout requirements as Bestagon. It converts Cartesian
layouts on a copy, leaving your layout and Verilog unchanged. To skip the search, choose **SiDB layout
(Bestagon)** or **SiQAD (Bestagon)**.

Choose one to three canvas SiDBs per gate (default three). QuickCell (default) and exhaustive search stop
at the first solution. Random search tries up to 10,000 candidates per gate. Some gate types and orientations
are unsupported, and a search can fail.

You can adjust the relative permittivity εᵣ (default 5.6), Thomas–Fermi screening length λTF (5.0 nm),
charge-transition energy μ₋ (−0.32 eV) and number of charge states (two or three, default three).
Designer uses the Bestagon canvas and predefined complex gates where possible. Changing any physical parameter
also triggers a search for crossings and double wires using three canvas SiDBs for these gates.

Designer runs one search at a time on a snapshot. You can keep editing. Closing the dialog leaves the
search running. **Search timeout** applies to the whole circuit, including all gate searches and simulations.
Choose 1–55 seconds (default 55). Fiction checks the deadline periodically. Designer stops the worker process
after five extra seconds for startup and export. Neither timeout returns a partial circuit.

## Development

Clone the repository and install Designer in an isolated project environment.

```console
$ git clone https://github.com/cda-tum/mnt-designer.git
$ cd mnt-designer
$ uv venv --python 3.13
$ uv pip install --python .venv -e '.[test]'
$ uv run --no-project --python .venv python -m pytest
$ uv run --no-project --python .venv mnt-designer
```

Alternatively, activate a Python 3.11–3.14 virtual environment and use `python -m pip install -e '.[test]'`.
Install [pre-commit](https://pre-commit.com/) and run `pre-commit run --all-files` for repository checks.

### Browser and installation checks

The browser test needs network access to the same integrity-pinned frontend assets as Designer.

```console
$ uv pip install --python .venv pytest-playwright
$ uv run --no-project --python .venv python -m playwright install chromium
$ uv run --no-project --python .venv python -m pytest tests/browser_smoke.py
```

The test imports and edits Verilog, creates an orthogonal layout, inspects it and downloads FGL and QCA
files. It uses temporary data only. CI retains browser failure traces for seven days.

Linux CI tests the wheel with uv on Python 3.14, the source distribution with pip on 3.11, and SiDB gate
design and timeouts with the published pyfiction wheel on 3.13. It also checks `uv tool install` and `uvx`.
Python 3.13 installation jobs cover Windows x64 and macOS ARM. The [macOS check](.github/workflows/ci-macos.yml)
is advisory while [hosted runners are unreliable](https://github.com/actions/runner-images/issues/15291).
`pip-audit` checks freshly resolved runtime dependencies, including transitive ones, on pull requests, pushes
to `main` and weekly.

## Hosting notes

The built-in server binds to loopback by default and is intended for local use. For deployment, use a production
WSGI server with `mnt.designer.app:app`, **one worker process** and **at least two threads** so progress requests
can run alongside design operations. Layouts and logic networks live in process memory and are lost on restart.

Only loopback hostnames are trusted by default. Designer also accepts an explicit non-wildcard `--host`.
For a reverse proxy or wildcard bind, set `MNT_DESIGNER_TRUSTED_HOSTS` to the comma-separated public hostnames
(for example, `designer.example.org`) and preserve the original Host header. Designer rejects unrelated hostnames.
Restrict access at the reverse proxy. Host and CSRF checks do not authenticate users.

Scripts must first GET `/`, retain the session cookie and send the page's `csrf-token` value in `X-CSRF-Token`
on every POST. Designer disables caching for design pages and downloads and blocks iframe embedding.

Designer limits request bodies to 5 MiB, including multipart overhead, before native layout or Verilog parsing.
Rejected imports and editor saves leave the current layout and code unchanged. Set a matching limit at the
reverse proxy, including for streamed requests without a content length.

Designer generates a random session secret at startup. Set `MNT_DESIGNER_SECRET_KEY` to a securely generated
secret if you need a stable signing key. Layouts still disappear on restart. See Flask's
[deployment guidance](https://flask.palletsprojects.com/en/stable/deploying/) before exposing Designer publicly.

## References

If you use MNT Designer in your research, please cite the
[DATE paper](https://www.cda.cit.tum.de/files/eda/2025_date_physical_co-design_for_fcn.pdf) and the
[IEEE-NANO paper](https://www.cda.cit.tum.de/files/eda/2025_ieee_nano_mnt_designer.pdf).

```bibtex
@INPROCEEDINGS{hofmann2025codesign,
  author        = {S. Hofmann and M. Walter and R. Wille},
  title         = {{Late Breaking Results: Physical Co-Design for Field-coupled Nanocomputing}},
  booktitle     = {{Design, Automation and Test in Europe (DATE)}},
  year          = {2025},
}
```

```bibtex
@INPROCEEDINGS{hofmann2025mntdesigner,
  author        = {S. Hofmann and J. Drewniok and M. Walter and R. Wille},
  title         = {{MNT Designer: A Comprehensive Design Tool for Field-coupled Nanocomputing}},
  booktitle     = {{International Conference on Nanotechnology (IEEE Nano)}},
  year          = {2025},
}
```

[ruff-badge]: https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json
[ruff-link]: https://github.com/astral-sh/ruff
