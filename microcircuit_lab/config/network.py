"""The whole network: ``network.yaml`` and the files it names, together.

``NetworkDirectory`` is the folder as written on disk, validated at once so an
error names the file and the field. ``NetworkConfig`` is the network after
reading. Preparing it for the simulation, the simulator backend and the
analysis all use it.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import numpy as np
from pydantic import (
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    model_validator,
)

from microcircuit_lab.config.connection_table import (
    ConnectionTable,
    to_connection_table,
)
from microcircuit_lab.config.connectivity import (
    POPULATION_SEPARATOR,
    ConnectivityFile,
    population_names,
)
from microcircuit_lab.config.distributions import (
    SHARED_DISTRIBUTIONS,
    DrawnModelValue,
    not_shared_rows,
)
from microcircuit_lab.config.frozen_config import FrozenConfig
from microcircuit_lab.config.neurons import NeuronsFile
from microcircuit_lab.config.poisson_background import (
    PoissonBackgroundConfig,
    PoissonBackgroundFile,
)
from microcircuit_lab.config.populations import PopulationConfig, PopulationsFile
from microcircuit_lab.config.reference import ReferenceConfig
from microcircuit_lab.config.scaling import ScalingRecord
from microcircuit_lab.config.stimuli import (
    DcStimulusConfig,
    StimuliFile,
    StimulusConfig,
)
from microcircuit_lab.config.synapse_files import SynapseList
from microcircuit_lab.config.synapses import SynapseEntry, SynapsesFile


@dataclass(frozen=True)
class DistributionUse:
    """
    A distribution that is not shared, where the network uses it: its
    ``name``, the keys (numbers and arguments) every entry there gives, the
    keys any of them gives that the distribution must take, and whether one
    redraws past a bound. A backend checks these against what it knows
    before it builds anything.

    The keys to take are the arguments and ``std``, ``min``, ``max`` or
    ``mean`` if given (not a weight's ``mean``, which the core needs): a
    number the distribution does not take would be ignored.
    """

    where: str
    name: str
    given: frozenset[str]
    arguments: frozenset[str]
    redraw: bool


class NetworkManifest(FrozenConfig):
    """``network.yaml``: maps each part of the network to its file name."""

    populations: str = Field(examples=["populations.yaml"], description="file holding the populations list")
    neurons: str = Field(examples=["neurons.yaml"], description="file holding the neuron definitions")
    connectivity: str = Field(examples=["connectivity.yaml"], description="file holding the connection list")
    poisson_background: str = Field(
        examples=["poisson_background.yaml"],
        description="file holding the background Poisson input of each population",
    )
    scaling: str | None = Field(
        default=None,
        examples=["scaling.yaml"],
        description="file recording how this network was scaled (written by scale_network, "
        "a record only, not applied); omit the key for a network that was not scaled",
    )
    reference: str | None = Field(
        default=None,
        examples=["reference.yaml"],
        description="file holding the reference rates; omit the key for none",
    )
    stimuli: str | None = Field(
        default=None,
        examples=["stimuli.yaml"],
        description="file holding targeted stimuli; omit the key for none",
    )
    synapses: str | None = Field(
        default=None,
        examples=["synapses.yaml"],
        description="file holding the synapse definitions; omit the key to use the "
        "default synapse everywhere",
    )

    @model_validator(mode="before")
    @classmethod
    def _refuse_background_inputs(cls, data):
        if isinstance(data, dict) and "background_inputs" in data:
            raise ValueError(
                "background_inputs was renamed: write `poisson_background: poisson_background.yaml` "
                "in network.yaml (and rename the file and its top-level key the same way)"
            )
        return data


class NetworkDirectory(FrozenConfig):
    """The whole ``configs/network/<name>/`` directory, validated at once.

    Reading the files into this single object (rather than validating each
    in isolation) is what lets a message point at both the file and the
    field: ``populations.populations.0.size`` reads as "the ``size`` of
    the first row of ``populations.yaml``".
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    manifest: NetworkManifest
    populations: PopulationsFile
    neurons: NeuronsFile
    connectivity: ConnectivityFile
    poisson_background: PoissonBackgroundFile
    scaling: ScalingRecord | None = None
    reference: ReferenceConfig | None = None
    stimuli: StimuliFile = Field(default_factory=StimuliFile)
    synapses: SynapsesFile = Field(default_factory=SynapsesFile)
    # The rows of connectivity.yaml's connections_file, read from the CSV file.
    connection_table: ConnectionTable | None = None
    # The synapses of each connection with rule from_file, by its file.
    synapse_lists: dict[str, SynapseList] = Field(default_factory=dict)


class NetworkConfig(FrozenConfig):
    """
    The whole network, read from the YAML files in ``configs/network/``.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    populations: dict[str, PopulationConfig]
    # All connections as one table (config/connection_table.py). The rows of
    # connectivity.yaml, as a list, are turned into one, and a table is written
    # back as those rows.
    connections: Annotated[
        ConnectionTable,
        BeforeValidator(to_connection_table),
        PlainSerializer(lambda table: table.to_yaml_rows(), return_type=list),
    ]

    poisson_background: dict[str, PoissonBackgroundConfig]
    stimuli: list[StimulusConfig] = Field(default_factory=list)
    # How the network was scaled, if it was; never applied (see config/scaling.py).
    scaling: ScalingRecord | None = None

    reference: ReferenceConfig | None = None
    synapses: dict[str, SynapseEntry] = Field(default_factory=dict)
    # The synapses of each connection with rule from_file, by its file (as
    # connectivity.yaml names it); written as those CSV files, not in the YAML.
    synapse_lists: dict[str, SynapseList] = Field(default_factory=dict, exclude=True)

    @model_validator(mode="after")
    def _check_populations_exist(self) -> NetworkConfig:
        named = [name for name in self.populations if POPULATION_SEPARATOR in name]
        if named:
            raise ValueError(f"Population name {named[0]!r}: a name has no {POPULATION_SEPARATOR!r}, which joins "
                             "several sources or targets of a connection in connections.csv.")
        _, sources, targets = self.connections.population_pairs()
        for role, names in (("source", sources), ("target", targets)):
            unknown = sorted(set(names.tolist()) - set(self.populations))
            if unknown:
                raise ValueError(
                    f"Connection {role} population '{unknown[0]}' is not defined in populations.yaml."
                )
        for name in self.poisson_background:
            if name not in self.populations:
                raise ValueError(
                    f"poisson_background.yaml references population '{name}', "
                    "which is not defined in populations.yaml."
                )
        return self

    @model_validator(mode="after")
    def _check_targets_share_a_neuron_model(self) -> NetworkConfig:
        # A connection has one synapse and receptor port, which mean one thing
        # only for one neuron model.
        table = self.connections
        for i in np.flatnonzero(table.several_populations()):
            targets = population_names(table["target"][i])
            models = [self.populations[name].neuron.model for name in targets]
            for target, model in zip(targets, models):
                if model != models[0]:
                    raise ValueError(
                        f"connections.{i}.target: the populations of a list of targets have one neuron model "
                        f"(the connection has one synapse and receptor port); {targets[0]} has "
                        f"{models[0]!r}, {target} has {model!r}."
                    )
        return self

    @model_validator(mode="after")
    def _check_synapse_lists(self) -> NetworkConfig:
        table = self.connections
        rows = np.flatnonzero(table["rule"] == "from_file")
        # How many connections name each file, counted once for all rows.
        uses = Counter(table["file"][rows])
        for i in rows:
            file = table["file"][i]
            if file not in self.synapse_lists:
                raise ValueError(f"connections.{i}: the synapses of its file {file!r} were not read.")
            # A run folder keeps a copy of each file under the same path.
            if Path(file).is_absolute() or ".." in Path(file).parts:
                raise ValueError(f"connections.{i}: file {file!r} must be inside the network folder "
                                 "(e.g. synapses/E_to_I.csv).")
            if uses[file] > 1:
                raise ValueError(f"connections.{i}: file {file!r} is named by more than one connection; "
                                 "give each connection its own file.")
            source, target = table["source"][i], table["target"][i]
            problems = self.synapse_lists[file].problems(
                self.populations[source].size, self.populations[target].size
            )
            if problems:
                raise ValueError(f"{file} (connection {source} -> {target}): " + "; ".join(problems))
        return self

    @model_validator(mode="after")
    def _check_stimulus_targets_exist(self) -> NetworkConfig:
        for stimulus in self.stimuli:
            unknown = [t for t in stimulus.targets if t not in self.populations]
            if unknown:
                raise ValueError(
                    f"Stimulus of type {stimulus.type!r} targets unknown "
                    f"population(s): {unknown}."
                )
        return self

    @model_validator(mode="after")
    def _check_one_connection_per_synapse(self) -> NetworkConfig:
        repeated = sorted(self.connections.duplicates(["source", "target", "synapse"]), key=str)
        if repeated:
            raise ValueError(
                f"The connections (connectivity.yaml, or its connections_file) have more than one entry for (source, target, synapse) "
                f"{repeated}. A pair takes one entry per synapse; to connect it twice "
                "(e.g. AMPA and NMDA), give each entry its own synapse. A population in a list of "
                "sources or targets counts as one of its own."
            )
        return self

    @model_validator(mode="after")
    def _check_inputs_use_shared_distributions(self) -> NetworkConfig:
        users = [(f"background input of {name}", b) for name, b in self.poisson_background.items()]
        users += [(f"stimulus of {s.targets}", s) for s in self.stimuli if not isinstance(s, DcStimulusConfig)]
        for user, item in users:
            for what in ("weight", "delay"):
                # Only a connection's values can come from a file.
                problems = getattr(item, what).problems(from_file=False)
                if problems:
                    raise ValueError(f"The {user}: {what}.{problems[0]}")
                distribution = getattr(item, what).distribution
                if distribution is not None and distribution not in SHARED_DISTRIBUTIONS:
                    raise ValueError(
                        f"The {user} has a {what} from distribution {distribution!r}, which is not shared; "
                        f"background inputs and stimuli take a fixed value or {', '.join(SHARED_DISTRIBUTIONS)} "
                        "(other distributions aren't implemented yet for them)."
                    )
        return self

    @model_validator(mode="after")
    def _check_one_to_one_sizes(self) -> NetworkConfig:
        table = self.connections
        for i in np.flatnonzero(table["rule"] == "one_to_one"):
            source, target = table["source"][i], table["target"][i]
            sizes = [self.populations[name].size if name in self.populations else None
                     for name in (source, target)]
            if None not in sizes and sizes[0] != sizes[1]:
                raise ValueError(
                    f"Connection {source} -> {target}: one_to_one needs populations of the same "
                    f"size; they have {sizes[0]} and {sizes[1]} neurons."
                )
        return self

    @model_validator(mode="after")
    def _check_shared_generators(self) -> NetworkConfig:
        groups: dict[str, list[str]] = {}
        for name, entry in self.poisson_background.items():
            if entry.generator is not None:
                groups.setdefault(entry.generator, []).append(name)
        # One generator fires at one rate (rate x indegree) through one synapse
        # model (the simulator connects a device through one model). Rate and
        # indegree are compared one by one, not their product, so two inputs
        # are the same only when both match.
        for generator, names in groups.items():
            inputs = {
                name: (
                    self.poisson_background[name].rate,
                    self.poisson_background[name].indegree,
                    self.poisson_background[name].synapse,
                )
                for name in names
            }
            first = names[0]
            different = [name for name in names if inputs[name] != inputs[first]]
            if different:
                raise ValueError(
                    f"poisson_background.yaml: the populations of generator {generator!r} need "
                    "the same rate, indegree and synapse: "
                    f"{first} has {inputs[first]}, {different[0]} has {inputs[different[0]]}."
                )
        return self

    @model_validator(mode="after")
    def _check_synapses(self) -> NetworkConfig:
        # Connections: checked once per synapse name, on whole columns.
        table = self.connections
        synapse = table["synapse"]
        for name in sorted({s for s in synapse.tolist() if s is not None}):
            if name not in self.synapses:
                first = int(np.flatnonzero(synapse == name)[0])
                user = f"connection {table['source'][first]} -> {table['target'][first]}"
                raise ValueError(
                    f"The {user} uses synapse {name!r}, which is not defined in synapses.yaml."
                )

        users = [(f"background input of {name}", b) for name, b in self.poisson_background.items()]
        users += [
            (f"stimulus of {s.targets}", s)
            for s in self.stimuli
            if not isinstance(s, DcStimulusConfig)
        ]
        for user, item in users:
            if item.synapse is None:
                continue
            if item.synapse not in self.synapses:
                raise ValueError(
                    f"The {user} uses synapse {item.synapse!r}, which is not defined in "
                    "synapses.yaml."
                )
        return self

    def distributions_not_shared(self) -> list[DistributionUse]:
        """Every use of a distribution that is not shared: in the weights and
        delays of the connections (one per name and column), and in the
        values of neuron and synapse models (one per value)."""

        numbers = ("value", "mean", "std", "min", "max")
        uses = []
        table = self.connections
        for group in ("weight", "delay"):
            names = table[f"{group}.distribution"]
            keys = {name: table[f"{group}.{name}"] for name in numbers} | table.arguments(group)
            for name in sorted(set(names[not_shared_rows(names)].tolist())):
                rows = names == name
                given = {key: ~np.isnan(values[rows]) for key, values in keys.items()}
                # The first row that leaves out a key another row gives, else the first row.
                complete = np.logical_and.reduce([where for where in given.values() if where.any()])
                first = int(np.flatnonzero(rows)[np.argmin(complete)])
                uses.append(DistributionUse(
                    where=f"connections.{first}.{group}",
                    name=name,
                    given=frozenset(key for key, where in given.items() if where.all()),
                    arguments=frozenset(key for key, where in given.items()
                                        if where.any() and not (group == "weight" and key == "mean")),
                    redraw=bool((table[f"{group}.bound_mode"][rows] == "redraw").any()),
                ))
        model_values = [
            (f"{variable} of {population.name} ({file})", value)
            for population in self.populations.values()
            for file, values in (("neurons.yaml", dict(population.neuron.parameters)),
                                 ("populations.yaml", population.initial_state))
            for variable, value in values.items()
        ] + [
            (f"{variable} of {name} (synapses.yaml)", value)
            for name, entry in self.synapses.items()
            for variable, value in entry.parameters.items()
        ]
        for where, value in model_values:
            if isinstance(value, DrawnModelValue) and value.distribution not in SHARED_DISTRIBUTIONS:
                given = frozenset(key for key in [*numbers, *value.model_extra] if value.fields[key] is not None)
                uses.append(DistributionUse(
                    where=where,
                    name=value.distribution,
                    given=given,
                    arguments=given,
                    redraw=value.bound_mode == "redraw",
                ))
        return uses

    def expected_weights(self) -> np.ndarray:
        """The mean weight of each connection, before any bound (see
        ``ConnectionTable.expected``); for rule from_file, the mean of its
        file's weights."""

        weight = self.connections.expected("weight")
        table = self.connections
        for i in np.flatnonzero(table["rule"] == "from_file"):
            weight[i] = self.synapse_lists[table["file"][i]].weight.mean()
        return weight

    def check_shortest_delays(self, resolution: float, has_delay: np.ndarray | None = None) -> None:
        """
        Raise if a delay can be below half the simulation step
        (``resolution``, ms): a fixed delay, the ``lower_bound`` of a drawn
        one, or the shortest delay of a file. Such a delay rounds to 0 steps,
        which a simulator refuses while building or delivers in the same step.

        ``has_delay`` marks the rows of the connection table to check (a
        simulator's synapse model may have no delay); by default, all.
        """

        shortest = 0.5 * resolution
        table = self.connections
        fixed = np.asarray([name is None for name in table["delay.distribution"]], dtype=bool)
        smallest = np.where(fixed, table["delay.value"], table["delay.lower_bound"])
        from_file = table["rule"] == "from_file"
        for row in np.flatnonzero(from_file):
            smallest[row] = self.synapse_lists[table["file"][row]].delay.min()
        too_short = smallest < shortest
        if has_delay is not None:
            too_short &= has_delay
        if too_short.any():
            row = int(np.flatnonzero(too_short)[0])
            what = "shortest delay in its file" if from_file[row] else "fixed delay" if fixed[row] else "delay's lower_bound"
            raise ValueError(
                f"connections.{row} ({table['source'][row]} -> {table['target'][row]}): the {what} "
                f"{smallest[row]} ms is below half the resolution ({shortest} ms), so a delay "
                f"rounds to 0; use at least {shortest} ms."
            )
        delays = [(f"background input of {name!r}", b.delay) for name, b in self.poisson_background.items()]
        delays += [
            (f"stimulus onto {target!r}", stimulus.delay)
            for stimulus in self.stimuli
            for target in stimulus.targets
        ]
        for user, delay in delays:
            smallest = delay.value if delay.distribution is None else delay.lower_bound
            if smallest < shortest:
                raise ValueError(
                    f"{user}: the delay {'' if delay.distribution is None else 'lower_bound '}{smallest} ms "
                    f"is below half the resolution ({shortest} ms), so a delay rounds to 0; use at least "
                    f"{shortest} ms."
                )

    def receptor_port(self, synapse: str | None) -> int | str | None:
        """The receptor port of a synapse name (``None``: the default port)."""
        return None if synapse is None else self.synapses[synapse].receptor_port
