"""Run native SiDB gate design on a layout snapshot with a hard time limit."""

import argparse
import json
import subprocess
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from mnt.designer import grids
from mnt.designer.grids import GateLayout
from mnt.pyfiction.layouts import hexagonal_gate_layout
from mnt.pyfiction.layouts.io import write_fgl_layout
from mnt.pyfiction.physical_design import hexagonalization
from mnt.pyfiction.sidb import sidb_layout
from mnt.pyfiction.sidb.generators import (
    design_sidb_gates_mode,
    on_the_fly_sidb_circuit_design,
    sidb_complex_gate_design_policy,
)
from mnt.pyfiction.sidb.io import sidb_lattice_mode, write_sidb_layout_svg, write_sqd_layout
from mnt.pyfiction.verification import gate_level_drvs

MODES = ("QUICKCELL", "AUTOMATIC_EXHAUSTIVE_GATE_DESIGNER", "RANDOM")
TIMEOUT_SECONDS = 60
TIMEOUT_GRACE_SECONDS = 5
MAX_TIMEOUT_MS = (TIMEOUT_SECONDS - TIMEOUT_GRACE_SECONDS) * 1000


class InvalidLayoutError(ValueError):
    """The layout cannot safely be converted to an SiDB circuit."""


def mapping_error(layout: GateLayout) -> str | None:
    if not (grids.is_2ddwave(layout) or grids.is_hex_row(layout)):
        return "SiDB mapping requires Cartesian 2DDWave or hexagonal ROW clocking."
    return grids.conversion_error(layout)


def bestagon_grid(layout: GateLayout) -> hexagonal_gate_layout:
    return layout if isinstance(layout, hexagonal_gate_layout) else hexagonalization(layout)


def _validate_layout(layout: GateLayout) -> None:
    if error := mapping_error(layout):
        raise InvalidLayoutError(error)
    _, errors = gate_level_drvs(layout, print_report=False)
    if errors:
        raise InvalidLayoutError(
            "The layout has design-rule errors. Check and repair the layout before designing SiDB gates."
        )


def write_svg(circuit: sidb_layout, filename: str, *, preview: bool = False) -> None:
    # Empty lattice sites cost about 175 bytes per dimer, even for a handful of SiDBs.
    lo, hi = circuit.bounding_box()
    dimers = (hi.x - lo.x + 1) * (hi.y - lo.y + 1)
    if preview or dimers > 100_000:
        write_sidb_layout_svg(circuit, filename, lattice_mode=sidb_lattice_mode.HIDE_LATTICE, sidb_size=1.15)
    else:
        write_sidb_layout_svg(circuit, filename)


def write_layout(
    layout: GateLayout,
    filename: str,
    count: int,
    mode: str,
    epsilon_r: float,
    lambda_tf: float,
    mu_minus: float,
    base: int,
    timeout: int = MAX_TIMEOUT_MS,
    *,
    on_progress: Callable[[str, int, int], None] | None = None,
) -> None:
    """Export a snapshot and isolate the native search in a killable process."""
    source = Path(filename).with_name("input.fgl")
    # Native validation and writing release the GIL; validate the same isolated snapshot that is written.
    snapshot = layout.clone()
    _validate_layout(snapshot)
    write_fgl_layout(snapshot, str(source))
    command = [
        sys.executable,
        "-m",
        "mnt.designer.sidb_design",
        str(source),
        filename,
        str(count),
        mode,
        f"--epsilon-r={epsilon_r}",
        f"--lambda-tf={lambda_tf}",
        f"--mu-minus={mu_minus}",
        f"--base={base}",
        f"--timeout={timeout}",
    ]

    def run_worker() -> None:
        subprocess.run(
            command,
            check=True,
            timeout=timeout / 1000 + TIMEOUT_GRACE_SECONDS,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    if on_progress is None:
        run_worker()
        return

    # Keep the subprocess watchdog independent of the callback. Sample only the
    # latest native update, since counts restart for each gate and search stage.
    with TemporaryDirectory(prefix="mnt-progress-") as directory, ThreadPoolExecutor(max_workers=1) as pool:
        progress = Path(directory) / "progress.json"
        command.append(f"--progress-file={progress}")
        worker = pool.submit(run_worker)
        previous = None
        while True:
            finished = wait([worker], timeout=0.1).done
            try:
                update = json.loads(progress.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                # The worker may not have reported yet or may be replacing the update.
                update = None
            if update is not None and update != previous:
                on_progress(*update)
                previous = update
            if finished:
                worker.result()
                return


def main() -> int:
    """Design gates for the private FGL snapshot and write SVG or SiQAD output."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument("output")
    parser.add_argument("count", type=int, choices=range(1, 4))
    parser.add_argument("mode", choices=MODES)
    parser.add_argument("--progress-file", type=Path)
    parser.add_argument("--epsilon-r", type=float, default=5.6)
    parser.add_argument("--lambda-tf", type=float, default=5.0)
    parser.add_argument("--mu-minus", type=float, default=-0.32)
    parser.add_argument("--base", type=int, choices=(2, 3), default=3)
    parser.add_argument(
        "--timeout", type=int, default=MAX_TIMEOUT_MS, help="Whole-circuit search budget in milliseconds"
    )
    args = parser.parse_args()
    if not 1 <= args.timeout <= MAX_TIMEOUT_MS:
        parser.error(f"timeout must be between 1 and {MAX_TIMEOUT_MS} milliseconds")

    # Different gates can report from different native threads.
    report_lock = threading.Lock()

    def report(task: str, completed: int, total: int) -> None:
        # Losing a progress update must not abort the native search.
        with report_lock, suppress(OSError):
            args.progress_file.write_text(json.dumps((task, completed, total)), encoding="utf-8")

    layout = grids.read_layout(args.source)
    try:
        _validate_layout(layout)
    except InvalidLayoutError as error:
        print(error, file=sys.stderr)
        return 3
    try:
        physical = {name: getattr(args, name) for name in ("epsilon_r", "lambda_tf", "mu_minus", "base")}
        # Predefined crossings are not rechecked under changed physical conditions.
        policy = sidb_complex_gate_design_policy.USING_PREDEFINED
        if any(value != parser.get_default(name) for name, value in physical.items()):
            policy = sidb_complex_gate_design_policy.DESIGN_ON_THE_FLY
        circuit = on_the_fly_sidb_circuit_design(
            bestagon_grid(layout),
            timeout=args.timeout,
            on_progress=report if args.progress_file else None,
            design_mode=design_sidb_gates_mode[args.mode],
            number_of_canvas_sidbs=args.count,
            maximal_random_design_attempts=10_000,
            using_predefined_crossing_and_double_wire_if_possible=policy,
            **physical,
        )
    except TimeoutError:
        return 4
    except (RuntimeError, ValueError):
        return 2
    if Path(args.output).suffix == ".sqd":
        write_sqd_layout(circuit, args.output)
    else:
        write_svg(circuit, args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
