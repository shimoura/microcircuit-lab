"""What the simulation file may contain: run time, seeds, backend, recording and output."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import Field, model_validator

from microcircuit_lab.config.frozen_config import FrozenConfig

#: Registered backend names: each one is a folder backends/<name>/ (see
#: backends/__init__.py and "A simulator" in CONTRIBUTING.md).
BackendName = Literal["nest", "brian2"]


class BackendConfig(FrozenConfig):
    """The simulator and its own options."""

    name: BackendName = Field(default="nest", description="the simulator to run the network with")
    options: dict[str, Any] = Field(
        default={},
        examples=[{"device": "cpp_standalone"}],
        description="options of that simulator, passed to its backend as-is; the backend "
        "validates them (see https://shimoura.github.io/microcircuit-lab/docs/nest/ and "
        "https://shimoura.github.io/microcircuit-lab/docs/brian2/)",
    )


class VariableRecording(FrozenConfig):
    """One neuron variable to record: how often, and from which neurons."""

    interval: float = Field(
        default=1.0, gt=0.0, description="time between two samples (ms)"
    )
    sample_size: int | None = Field(
        default=None,
        ge=1,
        examples=[5],
        description="neurons per population to record, the first ones; null records all",
    )
    populations: list[str] | None = Field(
        default=None,
        min_length=1,
        examples=[["E", "I"]],
        description="names of the populations to record (at least one); omit it to record all",
    )


class Projection(FrozenConfig):
    """The connections from one population to another (all their synapses)."""

    source: str = Field(examples=["E"], description="source population name")
    target: str = Field(examples=["E"], description="target population name")


class RecordingConfig(FrozenConfig):
    """What to record. The backend decides how."""

    spike_recording: bool = Field(default=True, description="record the spikes of every neuron")
    variables: dict[str, VariableRecording] = Field(
        default={},
        examples=[{"V_m": {"interval": 1.0, "sample_size": 5}}],
        description="neuron variables to record, keyed by the name the simulator gives them "
        "(V_m, or the synaptic input I_syn_ex / I_syn_in or g_ex / g_in, depending on the "
        "model); none by default. The simulator reports a name the model does not have",
    )
    final_connections: bool | list[Projection] = Field(
        default=False,
        description="save the weight and delay of every synapse at the end of the run (not a synapse's "
        "other variables, e.g. plasticity traces), in "
        "final_connections/ of the run folder, as rows with rule: from_file (e.g. after "
        "plasticity): true for every connection, or a list of projections ({source: E, target: E}). "
        "Off by default: reading them back takes time and memory for a large network",
    )

    @model_validator(mode="before")
    @classmethod
    def _refuse_voltage_fields(cls, data):
        removed = [key for key in ("voltage_recording", "voltage_interval", "voltage_sample_size")
                   if isinstance(data, dict) and key in data]
        if removed:
            raise ValueError(
                f"{', '.join(removed)} {'was' if len(removed) == 1 else 'were'} removed: record V_m with "
                "`variables: {V_m: {interval: 1.0, sample_size: 5}}` "
                "(any recordable variable of the model works the same way)"
            )
        return data

    def recorded_populations(self, variable: str, network_populations) -> list[str]:
        """
        The names of the populations whose ``variable`` is recorded, in the
        network's order. Raises if ``populations`` names one the network lacks.
        """

        names = self.variables[variable].populations
        if names is None:
            return list(network_populations)
        unknown = [name for name in names if name not in network_populations]
        if unknown:
            raise ValueError(
                f"recording.variables[{variable!r}].populations names unknown population(s): {unknown}."
            )
        return [name for name in network_populations if name in names]

    def final_connection_rows(self, connections) -> list[int]:
        """
        The rows of the connection table (``connections``) whose final
        synapses are saved (see ``final_connections``). Raises if a projection
        listed there has no connection.
        """

        if self.final_connections is False:
            return []
        source, target = connections["source"], connections["target"]
        if self.final_connections is True:
            rows = list(range(len(connections)))
        else:
            rows = []
            for projection in self.final_connections:
                here = (source == projection.source) & (target == projection.target)
                if not here.any():
                    raise ValueError(
                        f"recording.final_connections names {projection.source} -> {projection.target}, "
                        "which no connection has."
                    )
                rows += np.flatnonzero(here).tolist()
            rows = sorted(set(rows))
        several = np.flatnonzero(connections.several_populations()[rows])
        if several.size:
            i = rows[several[0]]
            raise ValueError(
                f"recording.final_connections: connections.{i} ({source[i]} -> {target[i]}) has several "
                "sources or targets; saving its final synapses isn't implemented yet. List the other "
                "connections under recording.final_connections, or give each pair of a source and a target "
                "population a row of its own."
            )
        return rows


class OutputConfig(FrozenConfig):
    """Where and what to save.

    ``output_dir`` defaults to ``output/<network name>``, so runs of different
    networks never share a folder.
    """

    output_dir: Path | None = Field(
        default=None,
        examples=["output/toy"],
        description="folder for the runs; omit for output/<network name>",
    )
    overwrite: bool = Field(
        default=False,
        description="false: each run gets its own <output_dir>/<timestamp> folder; "
        "true: every run writes into output_dir itself",
    )
    save_metadata: bool = Field(
        default=True,
        description="write metadata.json (versions, node IDs, run times); "
        "needed with config.yaml to re-plot the run",
    )
    save_config: bool = Field(
        default=True,
        description="write config.yaml (the network and the simulation settings); needed to re-plot the run",
    )


class SimulationConfig(FrozenConfig):
    """How to run the simulation. The network itself is not described here."""

    t_sim: float = Field(default=100.0, gt=0.0, description="simulated time (ms)")
    resolution: float = Field(default=0.1, gt=0.0, description="simulation time step (ms)")
    rng_seed: int = Field(default=42, description="seed of the random numbers")
    local_num_threads: int = Field(default=1, ge=1, description="threads per process")
    print_time: bool = Field(default=True, description="print the simulation progress")
    backend: BackendConfig = Field(default=BackendConfig(), description="the simulator to use")
    recording: RecordingConfig = Field(default=RecordingConfig(), description="what to record")
    output: OutputConfig = Field(default=OutputConfig(), description="where and what to save")