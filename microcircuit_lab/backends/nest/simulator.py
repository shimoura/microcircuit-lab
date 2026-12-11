"""
NEST backend: creates and connects the network and runs the simulation.

Weights, delays and per-neuron values are built in ``distributions.py``;
NEST's spike files are read in ``spike_files.py``, which does not import NEST.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

import nest
import numpy as np

from microcircuit_lab.backends import spikes
from microcircuit_lab.backends.nest import distributions, spike_files
from microcircuit_lab.config.connection_table import COLUMNS, given_arguments
from microcircuit_lab.config.connectivity import population_names
from microcircuit_lab.config.distributions import DelayDistribution, DrawnModelValue
from microcircuit_lab.config.network import NetworkConfig
from microcircuit_lab.config.populations import PopulationConfig
from microcircuit_lab.config.simulation import RecordingSelection, SimulationConfig
from microcircuit_lab.config.stimuli import (
    DcStimulusConfig,
    InhomogeneousPoissonStimulusConfig,
    PoissonStimulusConfig,
)
from microcircuit_lab.config.synapse_files import SynapseList

logger = logging.getLogger(__name__)


class NestBackend:
    """Builds the network in NEST, runs it and reads back the spikes."""

    def __init__(
        self,
        network: NetworkConfig,
        simulation_config: SimulationConfig,
        *,
        nest_modules: Sequence[str] = (),
        extensions: Sequence[str] = (),
    ) -> None:
        """
        Parameters
        ----------
        network, simulation_config
            The network and the simulation settings.
        nest_modules
            Names of compiled NEST modules to install before the network is
            built, for example a NESTML neuron model that ``neurons.yaml`` uses.
            They are installed again at every build, because NEST is reset each
            time.
        extensions
            Names of Python modules with distributions of the project, besides
            the files in ``extensions/nest/`` of the folder you run from (see
            distributions.py).
        """

        self.network = network
        self.simulation_config = simulation_config
        self._nest_modules = nest_modules
        self._extensions = extensions
        # The project's distributions, found by check().
        self._functions: dict | None = None
        self._recordings_dir: Path | None = None
        self._receptor_types: dict[str, dict] = {}
        self._forget_build()

    def _forget_build(self) -> None:
        """No nodes: before the first build, and after each reset of NEST,
        which deletes those of an earlier build."""

        self.populations: dict[str, nest.NodeCollection] = {}
        self.background_generators: dict[str, nest.NodeCollection] = {}
        self.spike_recorder: nest.NodeCollection | None = None
        #: One multimeter per recorded variable.
        self.multimeters: dict[str, nest.NodeCollection] = {}
        self.stimulus_generators: list[tuple] = []
        self.cached_spikes: tuple[np.ndarray, np.ndarray] | None = None
        #: The drawn parameters of each synapses.yaml entry, as NEST parameters.
        self.drawn_synapse_parameters: dict[str, dict] = {}

    def version(self) -> str:
        return nest.__version__

    def num_processes(self) -> int:
        return nest.NumProcesses()

    def rank(self) -> int:
        return nest.Rank()

    def sync_processes(self) -> None:
        nest.SyncProcesses()

    def prepare_output(self, run_dir: Path) -> None:
        """
        Point NEST's own ascii recording backend at ``run_dir/recordings``.

        NEST then writes the spikes to disk while it simulates, so the full
        spike history is never held in Python memory. Call it before build().
        Without it, the spike recorder keeps the spikes in memory (and
        get_spike_events and save_recordings still work).
        """

        self._recordings_dir = Path(run_dir) / "recordings"

    def initialize(self) -> None:
        """
        Initialize the NEST kernel.
        """

        nest.ResetKernel()
        self._forget_build()

        for module in self._nest_modules:
            logger.info("Installing NEST module %s", module)
            nest.Install(module)

        nest.set(
            resolution=self.simulation_config.resolution,
            local_num_threads=self.simulation_config.local_num_threads,
            rng_seed=self.simulation_config.rng_seed,
            print_time=self.simulation_config.print_time,
        )

        if self._recordings_dir is not None:
            self._recordings_dir.mkdir(parents=True, exist_ok=True)
            nest.set(
                data_path=str(self._recordings_dir),
                overwrite_files=True,
            )

    def check(self) -> None:
        """
        Find the project's distributions, and raise before anything is built
        if the network uses a distribution that neither NEST nor the project
        has, leaves out an argument its function takes, or gives one it
        does not take (most likely a typo); also if a delay can round to 0
        steps.
        Neuron and synapse model names and connection rules other than the
        shared ones are left to NEST, which knows them only once the modules
        are installed.
        """

        if self.simulation_config.recording.final_connections and self.num_processes() > 1:
            raise ValueError(
                "recording.final_connections with several MPI processes isn't implemented yet: each "
                "process holds only its own synapses."
            )
        self.network.check_shortest_delays(self.simulation_config.resolution)
        self._functions = distributions.load_functions(self._extensions)
        for use in self.network.distributions_not_shared():
            try:
                draw = distributions.lookup(use.name, self._functions)
            except ValueError as error:
                raise ValueError(f"{use.where}: {error}") from None
            takes = distributions.arguments(draw)
            missing = [name for name in takes if name not in use.given]
            unused = sorted(use.arguments - set(takes))
            if missing or unused:
                raise ValueError(
                    f"{use.where}: distribution {use.name!r} takes {list(takes)}"
                    + (f"; give {missing}" if missing else "")
                    + (f"; it does not take {unused}" if unused else "")
                    + "."
                )

    def build(self) -> None:
        """
        Build the complete network. It calls :meth:`check` first if it has
        not run yet, so a backend used without ``Simulation`` also fails
        before building.
        """

        if self._functions is None:
            self.check()
        self.initialize()

        self.create_synapse_models()
        self.create_populations()

        if self.simulation_config.recording.spike_recording:
            self.create_spike_recorders()
            self.connect_spike_recorders()

        if self.simulation_config.recording.variables:
            self.create_multimeters()
            self.connect_multimeters()

        self.create_poisson_background()
        self.connect_poisson_background()

        if self.network.stimuli:
            self.create_stimuli()
            self.connect_stimuli()

        self.create_connections()

    def create_populations(self) -> None:
        """
        Create all neuron populations.
        """

        for pop_name, pop_cfg in self.network.populations.items():
            logger.info(
                "Creating %s (%d neurons)",
                pop_name,
                pop_cfg.size,
            )

            nodes = nest.Create(
                pop_cfg.neuron.model,
                pop_cfg.size,
            )

            self.initialize_population(nodes, pop_cfg)
            self.populations[pop_name] = nodes

    def initialize_population(
        self, nodes: nest.NodeCollection, pop_cfg: PopulationConfig
    ) -> None:
        """
        Initialize the parameters and state variables of a population.

        The neuron's parameters are set first, then the initial state; a
        value given as a distribution is drawn for every neuron.
        """

        parameters = dict(pop_cfg.neuron.parameters)
        if "I_e" in parameters and "I_e" not in nest.GetDefaults(pop_cfg.neuron.model):
            raise ValueError(
                f"Population {pop_cfg.name!r}: the NEST model {pop_cfg.neuron.model!r} has no I_e, "
                "but neurons.yaml sets it (or a builder added a constant current to it)."
            )
        for values in (parameters, pop_cfg.initial_state):
            # NEST reads every neuron's status even for an empty set: about 3 GB per million neurons.
            if not values:
                continue
            nodes.set({
                name: distributions.drawn_parameter(value.fields, self._functions)
                if isinstance(value, DrawnModelValue) else value
                for name, value in values.items()
            })

    def create_synapse_models(self) -> None:
        """
        Make each entry of synapses.yaml a NEST synapse model of that name,
        a copy of its ``model`` with its fixed ``parameters``. The drawn ones
        become NEST parameters, made once here and given in the ``syn_spec``
        of every connection that names the entry (:meth:`synapse_spec`), so
        that NEST draws them for every synapse.
        """

        for name, entry in self.network.synapses.items():
            fixed = {key: value for key, value in entry.parameters.items() if not isinstance(value, DrawnModelValue)}
            nest.CopyModel(entry.model, name, fixed)
            self.drawn_synapse_parameters[name] = {
                key: distributions.drawn_parameter(value.fields, self._functions)
                for key, value in entry.parameters.items()
                if isinstance(value, DrawnModelValue)
            }

    def synapse_spec(self, weight, delay, synapse: str | None, target: str) -> dict:
        """
        The ``syn_spec`` of a connection onto the population ``target``: its
        weight and delay (made by distributions.py), and its synapse model,
        drawn parameters and receptor port if it names a synapses.yaml entry.
        A port given by name is looked up in the ``receptor_types`` of the
        target's neuron model.
        """

        spec = {"weight": weight, "delay": delay}
        if synapse is not None:
            spec["synapse_model"] = synapse
            spec |= self.drawn_synapse_parameters[synapse]
            receptor_port = self.network.receptor_port(synapse)
            if isinstance(receptor_port, str):
                model = self.network.populations[target].neuron.model
                if model not in self._receptor_types:
                    self._receptor_types[model] = nest.GetDefaults(model).get("receptor_types", {})
                names = self._receptor_types[model]
                if receptor_port not in names:
                    raise ValueError(
                        f"Synapse {synapse!r} sets receptor_port {receptor_port!r}, but the "
                        f"NEST model {model!r} of {target!r} "
                        + (f"has the receptor types {sorted(names)}." if names else "has no receptor types.")
                    )
                receptor_port = names[receptor_port]
            if receptor_port is not None:
                spec["receptor_type"] = receptor_port
        return spec

    def weight_and_delay(self, weight, delay) -> tuple:
        """The NEST weight and delay of a background input or stimulus, from its
        ``weight`` and ``delay`` as written in the config files."""

        return tuple(distributions.drawn_parameter(entry.fields, self._functions) for entry in (weight, delay))

    def create_connections(self) -> None:
        """
        Connect populations according to the connectivity configuration:
        one ``nest.Connect`` per row of the connection table, or one per
        ``same_pairs`` label for the rows that give it (with
        ``nest.CollocatedSynapses``: the same pairs, one synapse of each row).
        """

        logger.info("Creating recurrent connections:")

        # NEST's name for the number each rule takes
        nest_number = {
            "fixed_total_number": "N",
            "fixed_indegree": "indegree",
            "fixed_outdegree": "outdegree",
            "pairwise_bernoulli": "p",
        }
        # The fields of a weight and of a delay, with their column names
        # ("weight.mean", ...): worked out once, not for every row.
        fields_of = {
            group: [(name, f"{group}.{name}") for name in DelayDistribution.model_fields]
            for group in ("weight", "delay")
        }

        table = self.network.connections
        rows_per_piece = 100_000
        # The rows of one same_pairs label are connected together once their
        # last row is reached: the syn_spec of each waits here until then.
        rows_left = Counter(label for label in table["same_pairs"].tolist() if label is not None)
        waiting: dict[str, list[dict]] = {}

        for start in range(0, len(table), rows_per_piece):
            stop = min(start + rows_per_piece, len(table))
            # The rows of this piece, each column as a plain list: reading a
            # numpy array value by value is slow, and lists of whole columns
            # would take gigabytes for millions of connections.
            column = {name: table[name][start:stop].tolist() for name in COLUMNS}
            arguments = {
                group: {name: values[start:stop].tolist() for name, values in table.arguments(group).items()}
                for group in ("rule", "weight", "delay")
            }

            for i in range(stop - start):
                source, target, rule = column["source"][i], column["target"][i], column["rule"][i]
                # One population, or several connected as one (L4_E;L5_E).
                sources, targets = population_names(source), population_names(target)
                if rule == "from_file":
                    # Every synapse of the file: its k-th source neuron to its k-th target neuron.
                    synapses = self.network.synapse_lists[column["file"][i]]
                    nest.Connect(
                        synapses.source_index + self.populations[source][0].global_id,
                        synapses.target_index + self.populations[target][0].global_id,
                        conn_spec="one_to_one",
                        syn_spec=self.synapse_spec(synapses.weight, synapses.delay, column["synapse"][i], target),
                    )
                    continue
                # Its arguments go to NEST as they are, which checks them.
                conn_spec = {
                    "rule": rule,
                    **given_arguments({name: values[i] for name, values in arguments["rule"].items()}),
                }
                if rule in nest_number:
                    number = column["number"][i]
                    conn_spec[nest_number[rule]] = number if rule == "pairwise_bernoulli" else int(number)
                synapse = column["synapse"][i]
                weight, delay = (
                    distributions.drawn_parameter(
                        {name: column[key][i] for name, key in fields_of[group]}
                        | given_arguments({name: values[i] for name, values in arguments[group].items()}),
                        self._functions,
                    )
                    for group in ("weight", "delay")
                )

                logger.debug(
                    "Connecting %s -> %s (%s, synapse=%s)", source, target, conn_spec, synapse or "default"
                )

                for option in ("allow_autapses", "allow_multapses"):
                    if column[option][i] is not None:
                        conn_spec[option] = bool(column[option][i])

                # Several targets have one neuron model (checked when the files are read).
                syn_spec = self.synapse_spec(weight, delay, synapse, targets[0])
                label = column["same_pairs"][i]
                if label is not None:
                    waiting.setdefault(label, []).append(syn_spec)
                    rows_left[label] -= 1
                    if rows_left[label] > 0:
                        continue
                    syn_spec = nest.CollocatedSynapses(*waiting.pop(label))
                try:
                    nest.Connect(
                        self.neurons(sources),
                        self.neurons(targets),
                        conn_spec=conn_spec,
                        syn_spec=syn_spec,
                    )
                except nest.NESTError as error:
                    # NEST's message does not say which connection it is about.
                    rows = f"connections.{start + i}" + (f" and the other rows of same_pairs {label!r}" if label is not None else "")
                    error.add_note(f"While connecting {rows} ({source} -> {target}).")
                    raise

    def neurons(self, populations: list[str]) -> nest.NodeCollection:
        """The neurons of these populations together: NEST joins node
        collections with ``+``."""

        neurons = self.populations[populations[0]]
        for name in populations[1:]:
            neurons = neurons + self.populations[name]
        return neurons

    def final_connections(self, rows: list[int]) -> dict[int, SynapseList]:
        """
        The synapses of these rows of the connection table at the end of the
        run (see SimulationBackend.final_connections), read from NEST.
        """

        table = self.network.connections
        synapse_lists = {}
        for row in rows:
            source, target = self.populations[table["source"][row]], self.populations[table["target"][row]]
            model = table["synapse"][row] or "static_synapse"
            pieces = []
            # A few source neurons at a time: GetConnections holds about 2.6 GB
            # per million synapses at once.
            for start in range(0, len(source), 2000):
                found = nest.GetConnections(source[start:min(start + 2000, len(source))], target, synapse_model=model)
                if len(found):
                    values = found.get(["source", "target", "weight", "delay"])
                    pieces.append({name: np.atleast_1d(values[name]) for name in values})
            values = {name: np.concatenate([piece[name] for piece in pieces]) if pieces else np.array([])
                      for name in ("source", "target", "weight", "delay")}
            order = np.lexsort((values["target"], values["source"]))
            synapse_lists[row] = SynapseList(
                source_index=values["source"][order].astype(np.int64) - source[0].global_id,
                target_index=values["target"][order].astype(np.int64) - target[0].global_id,
                weight=values["weight"][order].astype(float),
                delay=values["delay"][order].astype(float),
            )
        return synapse_lists

    def get_population(
        self,
        name: str,
    ) -> nest.NodeCollection:
        """
        Get the NEST node collection corresponding to a population name.
        """

        return self.populations[name]

    def node_id_range(self, name: str) -> tuple[int, int]:
        """
        The first and last node IDs of a population. Read from its first and
        last node only: ``NodeCollection.tolist()`` reads every neuron's status.
        """

        nodes = self.populations[name]
        return nodes[0].global_id, nodes[-1].global_id

    def create_spike_recorders(self) -> None:
        """
        Create one shared spike recorder for all recorded populations, recording
        from ``start`` to ``stop`` of ``recording.spike_recording``.

        Records straight to ascii files under the directory set in
        prepare_output(), if any; otherwise keeps events in memory (NEST's
        default), matching the standalone-backend / no-output-requested case.
        """

        params = (
            {"record_to": "ascii", "label": "spikes"}
            if self._recordings_dir is not None
            else {}
        )
        params.update(_start_and_stop(self.simulation_config.recording.spike_recording))
        self.spike_recorder = nest.Create("spike_recorder", params=params)

    def connect_spike_recorders(self) -> None:
        """
        Connect the recorded populations (``recording.spike_recording``) to the
        shared spike recorder.
        """

        for pop_name in self.simulation_config.recording.spike_populations(self.populations):
            nest.Connect(
                self.get_population(pop_name),
                self.spike_recorder,
            )

    def create_multimeters(self) -> None:
        """
        Create one multimeter per variable of ``recording.variables``.

        Records straight to ascii files under the directory set in
        prepare_output(), if any, same as spike recorders, named after the
        variable (``<variable>-<id>-<thread>.dat``); otherwise keeps events in
        NEST's default in-memory mode.
        """

        for name, variable in self.simulation_config.recording.variables.items():
            params = {"record_from": [name], "interval": variable.interval, **_start_and_stop(variable)}
            if self._recordings_dir is not None:
                params.update({"record_to": "ascii", "label": name})
            self.multimeters[name] = nest.Create("multimeter", params=params)

    def connect_multimeters(self) -> None:
        """
        Connect each multimeter to the first ``sample_size`` neurons (all, if
        not set) of the populations its variable is recorded from.
        """

        recording = self.simulation_config.recording
        for name, multimeter in self.multimeters.items():
            sample_size = recording.variables[name].sample_size
            for pop_name in recording.recorded_populations(name, self.populations):
                nodes = self.get_population(pop_name)
                if sample_size is not None and sample_size < len(nodes):
                    nodes = nodes[:sample_size]
                nest.Connect(multimeter, nodes)

    def create_poisson_background(self) -> None:
        """
        Create one background Poisson generator per configured population, or
        one per ``generator`` name for the populations that share one.
        """

        logger.info("Creating background Poisson generators:")

        # Populations with the same ``generator`` name share one generator
        # (each neuron still gets its own spike train); the others get their own.
        shared: dict[str, nest.NodeCollection] = {}
        for pop_name, input_cfg in self.network.poisson_background.items():
            logger.info(
                "Creating background Poisson input for %s (rate=%g Hz, generator=%s)",
                pop_name,
                input_cfg.generator_rate,
                input_cfg.generator or "its own",
            )
            if input_cfg.generator is None:
                pg = nest.Create("poisson_generator", params={"rate": input_cfg.generator_rate})
            elif input_cfg.generator not in shared:
                pg = shared[input_cfg.generator] = nest.Create(
                    "poisson_generator", params={"rate": input_cfg.generator_rate}
                )
            else:
                pg = shared[input_cfg.generator]
            self.background_generators[pop_name] = pg

    def connect_poisson_background(self) -> None:
        """
        Connect background Poisson generators to populations.
        """

        for pop_name in self.background_generators:
            input_cfg = self.network.poisson_background[pop_name]
            weight, delay = self.weight_and_delay(input_cfg.weight, input_cfg.delay)
            nest.Connect(
                self.background_generators[pop_name],
                self.get_population(pop_name),
                syn_spec=self.synapse_spec(weight, delay, input_cfg.synapse, pop_name),
            )

    def create_stimuli(self) -> None:
        """
        Create one device per configured stimulus, according to its type
        (dc, poisson or inhomogeneous_poisson).
        """

        logger.info("Creating stimulus devices:")

        for stimulus in self.network.stimuli:
            logger.info(
                "Creating %s stimulus for %s (start=%g, stop=%s)",
                stimulus.type,
                stimulus.targets,
                stimulus.start,
                stimulus.stop,
            )

            params: dict = {"start": stimulus.start}
            if stimulus.stop is not None:
                params["stop"] = stimulus.stop

            if isinstance(stimulus, DcStimulusConfig):
                model = "dc_generator"
                params["amplitude"] = stimulus.amplitude
            elif isinstance(stimulus, PoissonStimulusConfig):
                model = "poisson_generator"
                params["rate"] = stimulus.rate
            elif isinstance(stimulus, InhomogeneousPoissonStimulusConfig):
                model = "inhomogeneous_poisson_generator"
                params["rate_times"] = stimulus.rate_times
                params["rate_values"] = stimulus.rate_values
            else:
                raise ValueError(f"Unsupported stimulus type: {type(stimulus).__name__!r}")

            device = nest.Create(model, params=params)
            self.stimulus_generators.append((stimulus, device))

    def connect_stimuli(self) -> None:
        """
        Connect each stimulus device to its target populations.

        `dc` devices are connected with their delay (and NEST's weight of 1.0
        per pA of amplitude); `poisson`/`inhomogeneous_poisson` devices
        use the configured weight, delay and synapse, same as background input.
        """

        for stimulus, device in self.stimulus_generators:
            if not isinstance(stimulus, DcStimulusConfig):
                weight, delay = self.weight_and_delay(stimulus.weight, stimulus.delay)

            for target in stimulus.targets:
                if isinstance(stimulus, DcStimulusConfig):
                    syn_spec = {"delay": stimulus.delay.value}
                else:
                    syn_spec = self.synapse_spec(weight, delay, stimulus.synapse, target)
                nest.Connect(device, self.get_population(target), syn_spec=syn_spec)

    def simulate(self) -> None:
        """
        Run the simulation, discarding any spike events cached from before it.
        """

        nest.Simulate(self.simulation_config.t_sim)
        self.cached_spikes = None

    def _load_spikes(self) -> tuple[np.ndarray, np.ndarray]:
        """
        All spikes of the run as (senders, times), sorted by sender: read from
        the ascii files NEST wrote, or taken from the recorder's memory.
        Kept until the next simulate().
        """

        if self.cached_spikes is not None:
            return self.cached_spikes

        if self.spike_recorder is None:
            self.cached_spikes = spikes.empty_spikes()
        elif self.spike_recorder.get("record_to") == "ascii":
            paths = spike_files.ascii_spike_files(self._recordings_dir)
            self.cached_spikes = spike_files.read_ascii_spikes(paths)
        else:
            self.cached_spikes = self._memory_spikes()

        return self.cached_spikes

    def _memory_spikes(self) -> tuple[np.ndarray, np.ndarray]:
        """The spikes the recorder kept in memory, sorted by sender."""

        events = self.spike_recorder.get("events")
        senders = np.asarray(events["senders"], dtype=int)
        times = np.asarray(events["times"], dtype=float)
        return spikes.sort_by_sender(senders, times)

    def get_spike_events(
        self,
        population: str,
    ) -> dict:
        """
        Return spike events for one population as {"senders": ..., "times": ...}.

        Takes the spikes of the node IDs of this population from the shared
        spike events.
        """

        senders, times = self._load_spikes()
        first_id, last_id = self.node_id_range(population)
        return spikes.spikes_in_id_range(senders, times, first_id, last_id)

    def save_recordings(self, run_dir: Path) -> list[Path]:
        """
        Return the spike (and, if enabled, variable) recording files for
        this run.

        In ascii mode NEST has already written the files during simulate().
        Without prepare_output(), the spikes are in memory and are written here
        as a CSV file. Variables are not: their traces are large, so
        variables recorded in memory are not saved.
        """

        run_dir = Path(run_dir)
        paths: list[Path] = []

        if self.spike_recorder is not None:
            if self.spike_recorder.get("record_to") == "ascii":
                paths.extend(sorted(self._recordings_dir.glob("spikes-*.dat")))
            else:
                paths.append(self._write_memory_recording_csv(run_dir))

        for name, multimeter in self.multimeters.items():
            if multimeter.get("record_to") == "ascii":
                paths.extend(sorted(self._recordings_dir.glob(f"{name}-*.dat")))

        return paths

    def _write_memory_recording_csv(self, run_dir: Path) -> Path:
        recordings_dir = run_dir / "recordings"
        recordings_dir.mkdir(parents=True, exist_ok=True)
        path = recordings_dir / "spikes.csv"

        senders, times = self._memory_spikes()
        spikes.write_csv_spikes(path, senders, times, self.simulation_config.resolution)
        return path


def _start_and_stop(recording: bool | RecordingSelection) -> dict:
    """A recorder's ``start`` and ``stop`` (ms), if the recording sets them; NEST's
    defaults (the whole run) otherwise."""

    if not isinstance(recording, RecordingSelection):
        return {}
    times = {"start": recording.start}
    if recording.stop is not None:
        times["stop"] = recording.stop
    return times


# The class get_backend() returns (see backends/__init__.py).
Backend = NestBackend
