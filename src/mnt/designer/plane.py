"""Crossing-free placement and input correspondence for PLANE layouts."""

from collections import Counter
from collections.abc import Callable

from mnt.designer.grids import GateLayout
from mnt.pyfiction.layouts import cartesian_gate_layout
from mnt.pyfiction.networks import technology_network
from mnt.pyfiction.physical_design import plane
from mnt.pyfiction.synthesis import network_balancing, planarization, planarization_strategy
from mnt.pyfiction.verification import eq_type, equivalence_checking, gate_level_drvs

_MAX_INPUT_NODES = 150
_MAX_EXPANDED_NODES = 500
_MAX_TILES = 10_000
_COPY_MARKER = "#P"
_LAYOUT_MARKER = "[PLANE copies]"


class PlaneError(ValueError):
    """A PLANE constraint with a message suitable for display in the editor."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.user_message = message


def _pin_labels(names: list[str]) -> list[str]:
    """Mark additional physical copies of a signal explicitly in FGL."""
    counts = Counter()
    labels = []
    for name in names:
        counts[name] += 1
        labels.append(name if counts[name] == 1 else f"{name}{_COPY_MARKER}{counts[name]}")
    return labels


def input_mapping(network: technology_network, layout: GateLayout) -> list[int]:
    """Recover PLANE copies only when all original pins and their numbered copies match.

    The FGL layout name declares the copy convention. A suffix such as #P2
    on its own can also be the name of an independent input in an imported file.
    """
    if layout.num_pis() <= network.num_pis() or not layout.get_layout_name().startswith(_LAYOUT_MARKER):
        return []
    indices = {network.get_name(pi): i for i, pi in enumerate(network.pis()) if network.has_name(pi)}
    if len(indices) != network.num_pis() or "" in indices:
        return []
    labels = [layout.get_input_name(i) for i in range(layout.num_pis())]
    names = [label.partition(_COPY_MARKER)[0] for label in labels]
    if set(names) != indices.keys() or labels != _pin_labels(names):
        return []
    return [indices[name] for name in names]


def design_plane(
    network: technology_network, *, on_progress: Callable[[str, int, int], None] | None = None
) -> tuple[cartesian_gate_layout, list[int]]:
    """Balance, planarize and place a small network within interactive size limits."""
    if not network.num_pis() or not network.num_pos():
        raise PlaneError("PLANE requires primary inputs and outputs.")
    if network.size() > _MAX_INPUT_NODES or network.num_pos() > _MAX_INPUT_NODES:
        raise PlaneError(f"PLANE supports up to {_MAX_INPUT_NODES} network nodes and {_MAX_INPUT_NODES} outputs.")
    if any(network.is_constant(driver) for driver in network.pos()):
        raise PlaneError("PLANE cannot route constant or unconnected outputs.")

    balanced = network_balancing(network, unify_outputs=True, buffer_constant_outputs=False, on_progress=on_progress)
    if balanced.size() > _MAX_EXPANDED_NODES:
        raise PlaneError(f"Balancing exceeds the PLANE limit of {_MAX_EXPANDED_NODES} nodes.")
    # Limit duplication during planarization. The final fanout and balancing buffers
    # are additional nodes, so check the result again before allocating the layout.
    planar, mapping = planarization(
        balanced,
        strategy=planarization_strategy.DUPLICATION,
        max_duplications=_MAX_EXPANDED_NODES,
        on_progress=on_progress,
    )
    if planar.size() > _MAX_EXPANDED_NODES:
        raise PlaneError(f"Planarization exceeds the PLANE limit of {_MAX_EXPANDED_NODES} nodes.")

    layout = plane(planar, on_progress=on_progress)
    if layout.width() * layout.height() > _MAX_TILES:
        raise PlaneError(f"The PLANE layout exceeds {_MAX_TILES:,} tiles.")
    if gate_level_drvs(layout)[1]:
        raise PlaneError("PLANE could not connect all gates and terminals. Check for unused inputs.")

    if layout.num_pis() > network.num_pis():
        layout.set_layout_name(f"{_LAYOUT_MARKER} {layout.get_layout_name()}".rstrip())
        names = [layout.get_input_name(i) for i in range(layout.num_pis())]
        for i, label in enumerate(_pin_labels(names)):
            if label != names[i]:
                layout.set_input_name(i, label)
        if input_mapping(network, layout) != mapping:
            raise PlaneError("PLANE requires unique, named inputs for duplicated signals.")
    if equivalence_checking(network, layout, input_mapping=mapping) == eq_type.NO:
        raise PlaneError("PLANE produced a layout that does not match the input network.")
    return layout, mapping
