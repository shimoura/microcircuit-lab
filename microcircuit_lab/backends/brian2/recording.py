"""
Recording in the Brian2 backend: the monitors, and saving what they recorded.

Functions of ``Brian2Backend`` (``simulator.py``), kept here to keep that file
short; each takes the backend. Spikes are saved as ``spikes.csv`` and each
recorded variable as ``<variable>.csv``, in the layout of NEST's files.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import brian2 as b2
import numpy as np

from microcircuit_lab.backends import spikes

if TYPE_CHECKING:
    from microcircuit_lab.backends.brian2.simulator import Brian2Backend, _Group

#: The factor that gives a recorded variable in the unit of the config files
#: (mV, ms, pA, nS, Hz) from Brian2's base unit; any other dimension is saved in
#: Brian2's base unit.
RECORDING_SCALE = {
    b2.volt.dim: 1e3,
    b2.second.dim: 1e3,
    b2.amp.dim: 1e12,
    b2.siemens.dim: 1e9,
}


def create_spike_recorders(backend: Brian2Backend) -> None:
    """
    Create the spike monitors of the recorded populations
    (``recording.spike_recording``): one per run of neighbouring recorded
    populations in a group, so a group whose populations are all recorded gets
    one monitor of the whole group. The monitors record the whole run:
    :func:`load_spikes` keeps ``start`` to ``stop``.
    """

    recorded = set(backend.simulation_config.recording.spike_populations(backend.populations))
    for group in backend.groups:
        for first, stop in _recorded_ranges(backend, group, recorded):
            if (first, stop) == (0, group.size):
                neurons, name = group.neurons, f"{group.neurons.name}_spikes"
            else:
                neurons, name = group.neurons[first:stop], f"{group.neurons.name}_spikes_{first}"
            backend.spike_recorders.append((group, first, b2.SpikeMonitor(neurons, name=name)))

def _recorded_ranges(backend: Brian2Backend, group: _Group, recorded: set[str]) -> list[tuple[int, int]]:
    """The neurons of a group's recorded populations, as ranges of indices in
    the group (first, stop); neighbouring recorded populations share one range."""

    ranges: list[tuple[int, int]] = []
    for pop, start in zip(group.populations, group.starts):
        if pop not in recorded:
            continue
        stop = start + backend.network.populations[pop].size
        if ranges and ranges[-1][1] == start:
            ranges[-1] = (ranges[-1][0], stop)
        else:
            ranges.append((start, stop))
    return ranges

def create_multimeters(backend: Brian2Backend) -> None:
    """
    Create, for each variable of ``recording.variables``, one state monitor
    per group: of the first ``sample_size`` neurons (all, if not set) of
    the populations the variable is recorded from.
    """

    recording = backend.simulation_config.recording
    for name, variable in recording.variables.items():
        recorded = recording.recorded_populations(name, backend.populations)
        backend.multimeters[name] = []
        for group in backend.groups:
            record = []
            for pop, start in zip(group.populations, group.starts):
                if pop in recorded:
                    size = backend.network.populations[pop].size
                    record.append(start + np.arange(min(variable.sample_size or size, size)))
            if record:
                monitor = b2.StateMonitor(
                    group.neurons, name, record=np.concatenate(record),
                    dt=variable.interval * b2.ms, name=f"{group.neurons.name}_{name}",
                )
                backend.multimeters[name].append((group, monitor))

def node_ids(backend: Brian2Backend, group: _Group, indices: np.ndarray) -> np.ndarray:
    """The NEST-style node IDs of neurons of a group, from their indices in it."""

    starts = np.asarray(group.starts)
    population = np.searchsorted(starts, indices, side="right") - 1
    first_ids = np.asarray([backend.first_ids[pop] for pop in group.populations])
    return first_ids[population] + indices - starts[population]

def load_spikes(backend: Brian2Backend) -> tuple[np.ndarray, np.ndarray]:
    """
    All spikes of the run as (senders, times), sorted by sender, with
    times as NEST gives them. Kept until the next simulate().
    """

    if backend.cached_spikes is not None:
        return backend.cached_spikes

    if not backend.spike_recorders:
        backend.cached_spikes = spikes.empty_spikes()
        return backend.cached_spikes

    # The monitors record the whole run: keep start to stop, as NEST's
    # recorder does (start < t <= stop).
    start, stop = backend.simulation_config.recording.spike_window(backend.simulation_config.t_sim)
    # Brian2 gives a spike the time at the start of the step in which the
    # threshold is crossed, NEST the time at its end: one step later.
    step = backend.simulation_config.resolution
    senders, times = [], []
    for group, first, monitor in backend.spike_recorders:
        monitor_times = np.asarray(monitor.t / b2.ms, dtype=float) + step
        in_window = (monitor_times > start) & (monitor_times <= stop)
        # A monitor of part of a group numbers its neurons from the first one.
        indices = first + np.asarray(monitor.i[:], dtype=int)
        senders.append(node_ids(backend, group, indices[in_window]))
        times.append(monitor_times[in_window])
    backend.cached_spikes = spikes.sort_by_sender(np.concatenate(senders), np.concatenate(times))
    return backend.cached_spikes

def save_recordings(backend: Brian2Backend, run_dir: Path) -> list[Path]:
    """
    Write the spikes as ``recordings/spikes.csv`` and each recorded variable
    as ``recordings/<variable>.csv`` (columns ``sender``, ``time_ms`` and the
    variable's name, as NEST's files), and return the files.

    A variable is saved in the unit of the config files: mV, ms, pA, nS, Hz
    (spikes/s) or without a unit. Any other dimension is saved in Brian2's
    base unit (SI).
    """

    recordings_dir = Path(run_dir) / "recordings"
    recordings_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []

    if backend.spike_recorders:
        path = recordings_dir / "spikes.csv"
        spikes.write_csv_spikes(path, *load_spikes(backend), backend.simulation_config.resolution)
        paths.append(path)

    for name, monitors in backend.multimeters.items():
        start, stop = backend.simulation_config.recording.variables[name].window(backend.simulation_config.t_sim)
        tables = []
        for group, monitor in monitors:
            # A sample at t is the state at t, as in NEST, which records from
            # start to stop (start < t <= stop): no sample at t = 0, the initial state.
            sample_times = np.asarray(monitor.t / b2.ms)
            in_window = (sample_times > start) & (sample_times <= stop)
            times = sample_times[in_window]
            senders = node_ids(backend, group, np.asarray(monitor.record))
            quantity = getattr(monitor, name)
            scale = RECORDING_SCALE.get(b2.get_dimensions(quantity), 1.0)
            values = np.asarray(quantity)[:, in_window] * scale
            tables.append(
                np.column_stack(
                    [np.repeat(senders, len(times)), np.tile(times, len(senders)), values.ravel()]
                )
            )
        path = recordings_dir / f"{name}.csv"
        np.savetxt(
            path,
            np.concatenate(tables),
            delimiter=",",
            header=f"sender,time_ms,{name}",
            comments="",
            fmt=["%d", spikes.time_format(backend.simulation_config.resolution), "%.6g"],
        )
        paths.append(path)

    return paths
