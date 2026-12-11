"""The time window ``begin`` to ``end`` that the analyses use."""

from __future__ import annotations


def resolve_end(run, begin: float, end: float | None) -> float:
    """
    The end of the analysis window: ``end``, or the end of the run if ``None``.

    Raises
    ------
    ValueError
        If ``end`` is not after ``begin``, or is after the run's ``t_sim``
        (rates would be divided by a time the run did not simulate).
    """

    t_sim = run.simulation.t_sim
    if end is None:
        end = t_sim
    if end > t_sim:
        raise ValueError(f"'end' ({end} ms) is after the end of the run (t_sim = {t_sim} ms).")
    if end <= begin:
        raise ValueError("'end' must be greater than 'begin'.")
    return end


def recorded_window(run, begin: float, end: float) -> tuple[float, float]:
    """
    The part of the window ``begin`` to ``end`` in which spikes were recorded
    (``start`` and ``stop`` of ``recording.spike_recording``), so that rates
    count only recorded time.

    Raises
    ------
    ValueError
        If no spikes were recorded in the window.
    """

    start, stop = run.simulation.recording.spike_window(run.simulation.t_sim)
    recorded_begin, recorded_end = max(begin, start), min(end, stop)
    if recorded_end <= recorded_begin:
        raise ValueError(
            f"No spikes were recorded between {begin} and {end} ms: the run recorded them from "
            f"{start} to {stop} ms (recording.spike_recording)."
        )
    return recorded_begin, recorded_end
