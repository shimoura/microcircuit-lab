"""
Quantities derived from a whole network, as matrices and vectors: indegrees,
mean weights, background input and so on.

Builders and the scaling steps use them. They do not change the network.
"""

from __future__ import annotations

import numpy as np

from microcircuit_lab.config.connection_table import map_values
from microcircuit_lab.config.connectivity import population_names
from microcircuit_lab.config.network import NetworkConfig


def num_neurons(network: NetworkConfig) -> np.ndarray:
    """Return the neuron number of each population, as a vector."""

    return np.asarray(
        [pop.size for pop in network.populations.values()],
        dtype=float,
    )


def expected_synapses(rule, number, n_source, n_target):
    """
    The expected number of synapses of a connection, whatever its rule:

    ==================== ==============================
    rule                 expected synapses
    ==================== ==============================
    fixed_total_number   n_synapses
    fixed_indegree       indegree x n_target
    fixed_outdegree      outdegree x n_source
    pairwise_bernoulli   p x n_source x n_target
    one_to_one           n_target
    all_to_all           n_source x n_target
    ==================== ==============================

    ``number`` is the number the rule takes (NaN for a rule that takes none);
    every argument may be a single value or one value per connection. A
    project rule's count is not known here: NaN; nor is that of from_file,
    whose file :func:`expected_synapses_per_connection` counts.
    """

    rule, number = np.asarray(rule), np.asarray(number, dtype=float)
    n_source, n_target = np.asarray(n_source, dtype=float), np.asarray(n_target, dtype=float)
    return np.select(
        [rule == "fixed_indegree", rule == "fixed_outdegree", rule == "pairwise_bernoulli",
         rule == "one_to_one", rule == "all_to_all"],
        [number * n_target, number * n_source, number * n_source * n_target,
         n_target * np.ones_like(number), n_source * n_target * np.ones_like(number)],
        default=number,
    )


def expected_synapses_per_connection(network: NetworkConfig) -> np.ndarray:
    """:func:`expected_synapses` of every connection of the network, one value per row."""

    table = network.connections
    synapses = expected_synapses(
        table["rule"],
        table["number"],
        n_source=_total_sizes(network, "source"),
        n_target=_total_sizes(network, "target"),
    )
    # A connection from a file has the synapses of its file.
    for i in np.flatnonzero(table["rule"] == "from_file"):
        synapses[i] = len(network.synapse_lists[table["file"][i]])
    return synapses


def _total_sizes(network: NetworkConfig, column: str) -> np.ndarray:
    """Each connection's number of source or target neurons (``column``):
    the sizes of all its populations together."""

    size = {name: pop.size for name, pop in network.populations.items()}
    return map_values(network.connections[column],
                      lambda value: sum(size[name] for name in population_names(value)), float)


def _pair_shares(network: NetworkConfig) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Each connection's pairs of a source and a target population, one entry
    per pair: the rows, the positions in ``network.populations`` of the
    sources and of the targets, and the share of the row's synapses in the
    pair (1 for one source and one target)."""

    rows, sources, targets = network.connections.population_pairs()
    position = {name: i for i, name in enumerate(network.populations)}
    source, target = map_values(sources, position.get, np.int64), map_values(targets, position.get, np.int64)
    # The rules treat every pair of a source and a target neuron of a row
    # alike, so a pair of populations gets its share of the row's neuron pairs.
    sizes = num_neurons(network)
    neuron_pairs = sizes[source] * sizes[target]
    share = neuron_pairs / np.bincount(rows, weights=neuron_pairs, minlength=len(network.connections))[rows]
    return rows, source, target, share


def num_synapses(network: NetworkConfig) -> np.ndarray:
    """
    Return the synapse numbers as a matrix (target x source).

    Each entry is the expected number of synapses of the pair, summed over
    its connections (several when a pair is connected through several
    synapses; a connection with several sources or targets gives each pair
    its share).
    """

    n = len(network.populations)
    rows, source, target, share = _pair_shares(network)

    matrix = np.zeros((n, n), dtype=float)
    np.add.at(matrix, (target, source), expected_synapses_per_connection(network)[rows] * share)
    return matrix


def indegree_matrix(network: NetworkConfig) -> np.ndarray:
    """
    Return the indegree matrix (target x source): synapses per target neuron.
    """

    neurons = num_neurons(network)
    synapses = num_synapses(network)

    return synapses / neurons[:, np.newaxis]


def full_mean_rates(network: NetworkConfig) -> np.ndarray:
    """
    Return the full mean firing rates as a vector.
    """

    rates = {} if network.reference is None else network.reference.full_mean_rates
    missing = [name for name in network.populations if name not in rates]
    if missing:
        raise ValueError(
            f"reference.full_mean_rates has no rate for population(s) {missing}. The DC "
            "compensation of a scaled network needs the full-scale mean rate of every "
            "population; add them to reference.yaml, or scale with compensate_recurrent_input "
            "false (background only) or preserve_mean_input false (no current)."
        )

    return np.asarray([rates[name] for name in network.populations], dtype=float)


def background_indegrees(network: NetworkConfig) -> np.ndarray:
    """The number of background Poisson synapses per neuron of each population, 0 for
    one without background input."""
    return np.asarray(
        [
            network.poisson_background[name].indegree if name in network.poisson_background else 0.0
            for name in network.populations
        ],
        dtype=float,
    )


def background_weights(network: NetworkConfig) -> np.ndarray:
    """The background weight of each population, 0 for one without background input."""
    return np.asarray(
        [
            network.poisson_background[name].weight.expected if name in network.poisson_background else 0.0
            for name in network.populations
        ],
        dtype=float,
    )


def background_rates(network: NetworkConfig) -> np.ndarray:
    """The background rate per synapse of each population (spikes/s), 0 for one
    without background input."""
    return np.asarray(
        [
            network.poisson_background[name].rate if name in network.poisson_background else 0.0
            for name in network.populations
        ],
        dtype=float,
    )


def mean_psc_matrix(
    network: NetworkConfig,
) -> np.ndarray:
    """
    Return the mean weight matrix (target x source), weights as given; the
    compensation uses only those in pA. A pair connected through several
    synapses gets the mean over all its synapses; a connection with several
    sources or targets counts for each pair, with its share of the synapses.
    """

    n = len(network.populations)
    rows, source, target, share = _pair_shares(network)

    weight = network.expected_weights()[rows]
    synapses = expected_synapses_per_connection(network)[rows] * share
    pair = (target, source)

    def sum_per_pair(values):
        matrix = np.zeros((n, n))
        np.add.at(matrix, pair, values)
        return matrix

    # Most pairs have one connection: their weight as it is. A pair with
    # several (one per synapse model) gets the mean of their weights,
    # weighted by the expected synapses of each (the plain mean if none).
    connections = sum_per_pair(1.0)
    weights = sum_per_pair(weight)
    synapse_count = sum_per_pair(synapses)
    with np.errstate(invalid="ignore", divide="ignore"):
        several = np.where(
            synapse_count > 0, sum_per_pair(weight * synapses) / synapse_count, weights / connections
        )
    return np.select([connections == 1, connections > 1], [weights, several], default=0.0)


def _tau_syn(network: NetworkConfig, parameter: str, needed=None) -> np.ndarray:
    """Return neuron parameter ``parameter`` (a synaptic time constant) for
    each population. A population whose neuron parameters don't include it
    raises a clear error naming that population, instead of a bare
    AttributeError. With ``needed`` (one bool per population), the others
    get 0 and are not read: a neuron with only other receptor ports has no
    ``tau_syn_ex``."""

    values = []
    for index, (name, population) in enumerate(network.populations.items()):
        if needed is not None and not needed[index]:
            values.append(0.0)
            continue
        try:
            values.append(population.neuron.parameters.require(parameter)[parameter])
        except KeyError as exc:
            raise ValueError(f"Population {name!r}: {exc.args[0]}") from exc

    return np.asarray(values, dtype=float)


def tau_syn_ex(
    network: NetworkConfig,
    needed=None,
) -> np.ndarray:
    """
    Return the excitatory synaptic time constant for each population
    (only for those ``needed``, if given; 0 for the others).

    Used by DC-current scaling compensation, which assumes current-based
    synapses with exponential currents.
    """

    return _tau_syn(network, "tau_syn_ex", needed)


def tau_syn_in(
    network: NetworkConfig,
    needed=None,
) -> np.ndarray:
    """Return the inhibitory synaptic time constant for each population
    (only for those ``needed``, if given; 0 for the others)."""

    return _tau_syn(network, "tau_syn_in", needed)


def synaptic_tau(
    network: NetworkConfig,
    mean_PSC: np.ndarray,
) -> np.ndarray:
    """
    Return the synaptic time constant (ms) of the input of each population,
    given its mean PSC (one value per population): the population's
    ``tau_syn_ex`` for a positive PSC and its ``tau_syn_in`` for a negative
    one (the weight's sign picks the receptor, as in NEST). A population
    without input (PSC 0) gets 0, and its time constants are not read.
    """

    excitatory = tau_syn_ex(network, needed=mean_PSC > 0)
    inhibitory = tau_syn_in(network, needed=mean_PSC < 0)
    return np.where(mean_PSC < 0, inhibitory, excitatory)
