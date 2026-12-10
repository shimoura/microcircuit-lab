"""Connection rules, synapse models and receptor ports."""


import nest
import numpy as np
import pytest
from conftest import EXAMPLES

from microcircuit_lab.backends.nest.simulator import NestBackend
from microcircuit_lab.builder_tools import (
    replace_background_by_mean_current,
    scale_network,
)
from microcircuit_lab.builder_tools.mean_input import expected_synapses, num_synapses
from microcircuit_lab.builder_tools.write import write_network
from microcircuit_lab.config.connection_table import ConnectionTable
from microcircuit_lab.config.connectivity import ConnectionConfig
from microcircuit_lab.config.distributions import DelayDistribution, WeightDistribution
from microcircuit_lab.config.network import NetworkConfig
from microcircuit_lab.config.neurons import NeuronConfig, NeuronParams
from microcircuit_lab.config.poisson_background import PoissonBackgroundConfig
from microcircuit_lab.config.populations import PopulationConfig
from microcircuit_lab.config.reference import ReferenceConfig
from microcircuit_lab.config.simulation import SimulationConfig
from microcircuit_lab.config.synapse_files import SynapseList
from microcircuit_lab.config.synapses import SynapseEntry

SIZES = {"S": 100, "T": 50}


def _connection(rule="fixed_total_number", weight=10.0, unit="pA", source="S", target="T", **fields):
    return ConnectionConfig(
        source=source,
        target=target,
        rule=rule,
        weight=WeightDistribution(value=weight, unit=unit),
        delay=DelayDistribution(value=1.0),
        **fields,
    )


def _network(connections, synapses=None, background_synapse=None, target_neuron=None, extra_population=None):
    neuron = NeuronConfig(
        name="plain",
        model="iaf_psc_exp",
        parameters=NeuronParams(C_m=250.0, tau_m=10.0, tau_syn_ex=0.5, tau_syn_in=0.5),
    )
    populations = {
        name: PopulationConfig(
            name=name,
            size=size,
            neuron=target_neuron if (name == "T" and target_neuron) else neuron,
        )
        for name, size in (SIZES | ({extra_population: 50} if extra_population else {})).items()
    }
    background = {
        name: PoissonBackgroundConfig(
            rate=8.0,
            indegree=100,
            weight=WeightDistribution(value=10.0, unit="pA"),
            delay=DelayDistribution(value=1.0),
            synapse=background_synapse if name == "T" else None,
        )
        for name in SIZES
    }
    return NetworkConfig(
        populations=populations,
        connections=connections,
        poisson_background=background,
        reference=ReferenceConfig(full_mean_rates={"S": 5.0, "T": 5.0}),
        synapses=synapses or {},
    )


def _scaled(network, N_scaling=1.0, K_scaling=1.0, **switches):
    return scale_network(network, N_scaling=N_scaling, K_scaling=K_scaling, scaled_from="test", **switches)


def _built_connections(network):
    backend = NestBackend(network, SimulationConfig(print_time=False))
    backend.build()
    connections = nest.GetConnections(backend.get_population("S"), backend.get_population("T"))
    return backend, connections


@pytest.mark.parametrize(
    ("fields", "check"),
    [
        ({"n_synapses": 300}, lambda targets: len(targets) == 300),
        ({"rule": "fixed_indegree", "indegree": 7},
         lambda targets: set(np.unique(targets, return_counts=True)[1]) == {7}),
        ({"rule": "fixed_outdegree", "outdegree": 3}, lambda targets: len(targets) == 300),
        ({"rule": "pairwise_bernoulli", "p": 0.2}, lambda targets: 800 < len(targets) < 1200),
    ],
)
def test_each_rule_places_its_synapses(fields, check):
    _, connections = _built_connections(_network([_connection(**fields)]))
    assert check(np.array(connections.get("target")))
    nest.ResetKernel()


def test_a_rule_takes_its_own_number_only():
    with pytest.raises(ValueError, match="takes the number 'p'"):
        _connection(rule="pairwise_bernoulli", n_synapses=10)
    with pytest.raises(ValueError, match=r"remove \['n_synapses'\]"):
        _connection(rule="fixed_indegree", indegree=5, n_synapses=10)
    with pytest.raises(ValueError, match="'one_to_one' takes no number"):
        _connection(rule="one_to_one", n_synapses=10)
    with pytest.raises(ValueError, match="'all_to_all' takes no number"):
        _connection(rule="all_to_all", p=0.1)
    with pytest.raises(ValueError, match="parameters was removed: write each argument as a key of its own"):
        _connection(rule="ring", parameters={"width": 1})


def test_one_to_one_and_all_to_all_in_nest():
    network = _network([_connection(rule="one_to_one", source="S", target="S"), _connection(rule="all_to_all")])
    backend = NestBackend(network, SimulationConfig(print_time=False))
    backend.build()
    S, T = backend.get_population("S"), backend.get_population("T")

    one = nest.GetConnections(S, S)
    assert np.array_equal(one.get("source"), one.get("target")) and len(one) == SIZES["S"]
    assert len(nest.GetConnections(S, T)) == SIZES["S"] * SIZES["T"]
    nest.ResetKernel()


def test_one_to_one_needs_populations_of_the_same_size():
    with pytest.raises(ValueError, match="one_to_one needs populations of the same size"):
        _network([_connection(rule="one_to_one")])


def test_nest_runs_its_own_rule_with_its_arguments(tmp_path):
    network = _network([_connection(rule="pairwise_poisson", pairwise_avg_num_conns=2.0)])
    _, connections = _built_connections(network)
    expected = 2.0 * SIZES["S"] * SIZES["T"]
    assert abs(len(connections) - expected) < 5 * np.sqrt(expected)
    nest.ResetKernel()

    # A rule that is not shared may take p, and true / false, as arguments.
    symmetric = _connection(rule="symmetric_pairwise_bernoulli", source="S", target="S", p=0.1,
                            make_symmetric=True, allow_autapses=False)
    backend = NestBackend(_network([symmetric]), SimulationConfig(print_time=False))
    backend.build()
    S = backend.get_population("S")
    pairs = set(zip(*nest.GetConnections(S, S).get(["source", "target"]).values()))
    assert pairs and all((target, source) in pairs for source, target in pairs)
    nest.ResetKernel()

    # They keep their kind through the table's YAML rows and CSV file.
    table = ConnectionTable.from_yaml_rows([symmetric])
    assert table.to_yaml_rows()[0]["make_symmetric"] is True
    assert ConnectionTable.from_yaml_rows(table.to_yaml_rows()) == table
    table.write_csv(tmp_path / "connections.csv")
    assert ConnectionTable.read_csv(tmp_path / "connections.csv") == table

    # Its arguments are its simulator's to check, also under a shared rule's name.
    _connection(rule="symmetric_pairwise_bernoulli", source="S", target="S", p=2.5)


@pytest.mark.parametrize(
    ("connection", "scaling", "message"),
    [
        (dict(rule="one_to_one", source="S", target="S"), dict(N_scaling=0.5, K_scaling=0.5), "K_scaling must be 1"),
        (dict(rule="all_to_all"), dict(N_scaling=0.5, K_scaling=1.0), "K_scaling must equal N_scaling"),
        (dict(rule="ring", width=2), dict(N_scaling=0.5), "rule 'ring' is not a shared one: scaling it isn't implemented yet"),
    ],
)
def test_rules_that_cannot_follow_the_scaling_are_an_error(connection, scaling, message):
    with pytest.raises(ValueError, match=message):
        _scaled(_network([_connection(**connection)]), preserve_mean_input=False, **scaling)


def test_the_new_rules_scale_where_they_can():
    network = _scaled(_network([_connection(rule="all_to_all")]), 0.5, 0.5, preserve_mean_input=False)
    assert network.connections["rule"][0] == "all_to_all"
    connection = _connection(rule="one_to_one", source="S", target="S")
    assert len(_scaled(_network([connection]), 0.5, preserve_mean_input=False).connections) == 1


def test_project_distributions_are_for_connections_only_and_scale_their_delays_only():
    with pytest.raises(ValueError, match="normal takes mean and std, not a"):
        WeightDistribution(mean=1.0, std=0.1, unit="pA", distribution="normal", a=1)

    def connection(weight=None, delay=None):
        weight_fields = {"value": 10.0}
        delay_fields = {"value": 1.0}
        if weight:
            weight_fields = {"mean": 10.0, "distribution": weight, "a": 1}
        if delay:
            delay_fields = {
                "mean": 1.0, "distribution": delay, "a": 1, "lower_bound": 0.05, "bound_mode": "clip",
            }
        return _connection(n_synapses=100).model_copy(update={
            "weight": WeightDistribution(unit="pA", **weight_fields),
            "delay": DelayDistribution(**delay_fields),
        })

    # Scaling would divide the weight's mean but not its arguments (a).
    for preserve_mean_input in (True, False):
        with pytest.raises(ValueError, match="weights from distribution 'mine' are drawn with its arguments"):
            _scaled(_network([connection(weight="mine")]), 0.5, 0.5, preserve_mean_input=preserve_mean_input)
    _scaled(_network([connection(weight="mine")]), 0.5, 1.0, preserve_mean_input=False)
    _scaled(_network([connection(delay="mine")]), 0.5, 0.5, preserve_mean_input=False)

    network = _network([connection()])
    background = network.poisson_background["S"].model_copy(
        update={"weight": WeightDistribution(mean=10.0, unit="pA", distribution="mine", a=1)}
    )
    with pytest.raises(ValueError, match="background input of S has a weight from distribution 'mine', which is not shared"):
        NetworkConfig.model_validate({**network.model_dump(), "poisson_background": {**network.poisson_background, "S": background}})


def test_csv_keeps_project_rules_and_their_arguments(tmp_path):
    rows = [
        _connection(n_synapses=300),
        _connection(rule="one_to_one", source="S", target="S"),
        _connection(rule="ring", source="T", target="T", width=2, p0=0.5),
        _connection(source="T", target="S", n_synapses=10).model_copy(update={
            "weight": WeightDistribution(mean=1.0, unit="pA", distribution="mine", a=1.5),
        }),
    ]
    table = ConnectionTable.from_yaml_rows(rows)
    table.write_csv(tmp_path / "connections.csv")

    assert ConnectionTable.read_csv(tmp_path / "connections.csv") == table
    ring, mine = table.to_yaml_rows()[2:]
    assert (ring["width"], ring["p0"], mine["weight"]["a"]) == (2, 0.5, 1.5) and "width" not in mine
    assert "n_synapses" not in table.to_yaml_rows()[1]


def _from_file_network(synapse_list):
    row = ConnectionConfig(source="S", target="T", rule="from_file", file="synapses/S_to_T.csv",
                           weight=WeightDistribution(unit="pA"))
    return _network([_connection(n_synapses=10)]).model_copy(update={
        "connections": ConnectionTable.from_yaml_rows([row]),
        "synapse_lists": {"synapses/S_to_T.csv": synapse_list},
    })


def test_connections_from_a_file_are_written_read_and_built_as_given(tmp_path):
    synapses = SynapseList(np.array([0, 0, 99]), np.array([1, 2, 49]), np.array([5.0, -2.0, 7.5]), np.array([1.0, 1.5, 2.0]))
    network = write_network(_from_file_network(synapses), tmp_path / "net")
    assert (tmp_path / "net" / "synapses" / "S_to_T.csv").is_file()

    backend = NestBackend(network, SimulationConfig(print_time=False))
    backend.build()
    source, target = backend.get_population("S"), backend.get_population("T")
    built = nest.GetConnections(source, target).get(["source", "target", "weight", "delay"], output="pandas")
    built = built.sort_values(["source", "target"])
    assert np.array_equal(built["source"] - source[0].global_id, synapses.source_index)
    assert np.array_equal(built["target"] - target[0].global_id, synapses.target_index)
    assert np.allclose(built["weight"], synapses.weight) and np.allclose(built["delay"], synapses.delay)
    nest.ResetKernel()

    past = SynapseList(np.array([0, 100]), np.array([1, 2]), np.array([5.0, 5.0]), np.array([1.0, 1.0]))
    with pytest.raises(ValueError, match="line 3, source_index: must be from 0 to 99"):
        write_network(_from_file_network(past), tmp_path / "past")


def test_final_connections_are_written_as_rows_from_files(tmp_path):
    from microcircuit_lab.network.load import read_network
    from microcircuit_lab.run_folder.write import write_final_connections

    network = _network([_connection(rule="fixed_indegree", indegree=5, weight=-7.0)])
    backend = NestBackend(network, SimulationConfig(print_time=False))
    backend.build()
    (synapses,) = backend.final_connections([0]).values()
    assert len(synapses) == 5 * SIZES["T"] and set(synapses.weight) == {-7.0} and set(synapses.delay) == {1.0}
    assert set(np.bincount(synapses.target_index)) == {5} and synapses.source_index.max() < SIZES["S"]
    nest.ResetKernel()

    # Copied into a network folder, the rows run again with these synapses.
    write_final_connections(tmp_path, network, {0: synapses})
    folder = tmp_path / "final_connections"
    write_network(network, tmp_path / "again")
    (tmp_path / "again" / "connectivity.yaml").write_text((folder / "connectivity.yaml").read_text())
    (tmp_path / "again" / "synapses").mkdir()
    (tmp_path / "again" / "synapses" / "S_to_T.csv").write_text((folder / "synapses" / "S_to_T.csv").read_text())
    again = read_network(tmp_path / "again")
    assert again.connections["rule"].tolist() == ["from_file"]
    assert np.array_equal(again.synapse_lists["synapses/S_to_T.csv"].target_index, synapses.target_index)


def test_scaling_keeps_each_rule_at_the_same_expected_synapses():
    rules = [
        {"n_synapses": 1000},
        {"rule": "fixed_indegree", "indegree": 20},
        {"rule": "fixed_outdegree", "outdegree": 10},
        {"rule": "pairwise_bernoulli", "p": 0.2},
    ]
    for fields in rules:
        connection = _connection(**fields)
        full = expected_synapses(connection.rule, connection.number, *SIZES.values())
        scaled = _scaled(_network([connection]), 0.5, 0.5, preserve_mean_input=False)
        sizes = [population.size for population in scaled.populations.values()]
        # both factors: half the neurons, each with half its synapses
        table = scaled.connections
        assert expected_synapses(table["rule"][0], table["number"][0], *sizes) == pytest.approx(full / 4)


def test_scaled_probability_above_one_is_an_error():
    with pytest.raises(ValueError, match="above 1"):
        _scaled(_network([_connection(rule="pairwise_bernoulli", p=0.5)]), 0.1, 1.0)


def test_a_pair_takes_one_entry_per_synapse_and_quantities_sum_them():
    synapses = {"depressing": SynapseEntry(model="tsodyks2_synapse", parameters={"U": 0.5})}
    with pytest.raises(ValueError, match="more than one entry"):
        _network([_connection(n_synapses=10), _connection(n_synapses=20)])
    with pytest.raises(ValueError, match="'missing', which is not defined"):
        _network([_connection(n_synapses=10, synapse="missing")])

    network = _network(
        [_connection(n_synapses=10), _connection(n_synapses=20, synapse="depressing")],
        synapses=synapses,
    )
    assert num_synapses(network)[1, 0] == 30
    _, connections = _built_connections(network)
    models = connections.get("synapse_model")
    assert models.count("static_synapse") == 10 and models.count("depressing") == 20
    assert set(nest.GetConnections(synapse_model="depressing").get("U")) == {0.5}
    nest.ResetKernel()


def test_receptor_ports(caplog):
    synapses = {
        "fast": SynapseEntry(model="static_synapse", receptor_port=1),
        "slow": SynapseEntry(model="static_synapse", receptor_port=2),
    }
    # T has two receptor ports (1 and 2), each with its own time constant
    multisynapse = NeuronConfig(
        name="multi",
        model="iaf_psc_exp_multisynapse",
        parameters=NeuronParams(C_m=250.0, tau_m=10.0, tau_syn=[0.5, 5.0]),
    )
    network = _network(
        [_connection(n_synapses=10, synapse="fast"), _connection(n_synapses=20, synapse="slow")],
        synapses,
        background_synapse="fast",  # a multisynapse neuron has no port 0
        target_neuron=multisynapse,
    )

    _, connections = _built_connections(network)
    receptors = connections.get("receptor")
    assert receptors.count(1) == 10 and receptors.count(2) == 20
    nest.ResetKernel()

    # Scaled: the core can't compute the input lost on other ports, so it stops
    with pytest.raises(ValueError, match="connection S -> T has synapse .* on receptor port"):
        _scaled(network, K_scaling=0.5)
    scaled = _scaled(network, K_scaling=0.5, preserve_mean_input=False)
    assert all(p.neuron.parameters.I_e is None for p in scaled.populations.values())


def test_rows_with_one_same_pairs_label_share_their_pairs():
    synapses = {"ampa": SynapseEntry(model="static_synapse"), "nmda": SynapseEntry(model="static_synapse")}
    rows = [_connection(n_synapses=300, weight=weight, synapse=synapse, same_pairs="S->T")
            for weight, synapse in ((10.0, "ampa"), (20.0, "nmda"))]
    backend, _ = _built_connections(_network(rows, synapses))
    source, target = backend.get_population("S"), backend.get_population("T")
    ampa, nmda = (nest.GetConnections(source, target, synapse_model=name).get(["source", "target", "weight"])
                  for name in ("ampa", "nmda"))
    assert len(ampa["source"]) == 300
    assert sorted(zip(ampa["source"], ampa["target"])) == sorted(zip(nmda["source"], nmda["target"]))
    assert set(ampa["weight"]) == {10.0} and set(nmda["weight"]) == {20.0}
    nest.ResetKernel()


def test_several_sources_or_targets_are_connected_as_one(tmp_path):
    # S has 100 neurons, T and U 50 each.
    rows = [_connection(source=["S", "U"], n_synapses=3000),
            _connection(source="T", target=["S", "U"], rule="fixed_indegree", indegree=7)]
    network = _network(rows, extra_population="U")
    network.connections.write_csv(tmp_path / "connections.csv")
    assert ConnectionTable.read_csv(tmp_path / "connections.csv").to_yaml_rows()[0]["source"] == ["S", "U"]

    # Each population gets its share by size: 2000 and 1000 synapses onto T, 7 per neuron from T.
    S, T, U = range(3)
    synapses = num_synapses(network)
    assert synapses[[T, T, S, U], [S, U, T, T]] == pytest.approx([2000, 1000, 700, 350])

    backend, _ = _built_connections(network)
    neurons = {name: backend.get_population(name) for name in "STU"}
    from_s, from_u = (len(nest.GetConnections(neurons[name], neurons["T"])) for name in "SU")
    assert from_s + from_u == 3000 and abs(from_s - 2000) < 150
    for name in "SU":
        _, inputs = np.unique(nest.GetConnections(neurons["T"], neurons[name]).get("target"), return_counts=True)
        assert len(inputs) == len(neurons[name]) and set(inputs) == {7}
    nest.ResetKernel()


def test_receptor_port_by_name():
    # ht_neuron has named receptors and no I_e, which is left unset here.
    ht = NeuronConfig(name="ht", model="ht_neuron", parameters=NeuronParams())
    for port in ("NMDA", "AMPA"):
        synapses = {"named": SynapseEntry(model="static_synapse", receptor_port=port)}
        network = _network(
            [_connection(n_synapses=10, synapse="named")], synapses, background_synapse="named", target_neuron=ht
        )
        backend, connections = _built_connections(network)
        # GetConnections shows NEST's internal port, not the receptor_type given.
        assert len(connections) == 10
        assert backend.synapse_spec(1.0, 1.0, "named", "T")["receptor_type"] == (
            nest.GetDefaults("ht_neuron")["receptor_types"][port]
        )
        nest.ResetKernel()

    synapses = {"named": SynapseEntry(model="static_synapse", receptor_port="NMDAR")}
    network = _network([_connection(n_synapses=10, synapse="named")], synapses, target_neuron=ht)
    backend = NestBackend(network, SimulationConfig(print_time=False))
    # synapse_spec reads each entry's drawn parameters, which build() makes here first.
    backend.create_synapse_models()
    with pytest.raises(ValueError, match="receptor_port 'NMDAR'.*'ht_neuron' of 'T' has the receptor types"):
        backend.synapse_spec(1.0, 1.0, "named", "T")
    # S is iaf_psc_exp, which has no receptor types
    with pytest.raises(ValueError, match="'iaf_psc_exp' of 'S' has no receptor types"):
        backend.synapse_spec(1.0, 1.0, "named", "S")
    # A number in quotes is not taken as a name.
    with pytest.raises(ValueError, match="without quotes: receptor_port: 1"):
        SynapseEntry(model="static_synapse", receptor_port="1")


def test_a_model_without_I_e_says_so_when_it_gets_one():
    ht = NeuronConfig(name="ht", model="ht_neuron", parameters=NeuronParams(I_e=5.0))
    synapses = {"named": SynapseEntry(model="static_synapse", receptor_port="AMPA")}
    network = _network([_connection(n_synapses=10, synapse="named")], synapses, background_synapse="named", target_neuron=ht)
    with pytest.raises(ValueError, match="'ht_neuron' has no I_e"):
        _built_connections(network)
    nest.ResetKernel()


def test_background_on_another_port():
    synapses = {"fast": SynapseEntry(model="static_synapse", receptor_port=1)}
    network = _network([_connection(n_synapses=10)], synapses, background_synapse="fast")
    with pytest.raises(ValueError, match="mean background current is computed only"):
        replace_background_by_mean_current(network)


def test_advanced_example_uses_every_feature():
    """The bundled example of these features loads, and still shows them all."""
    from microcircuit_lab.network.load import read_network

    network = read_network(EXAMPLES / "toy_two_areas/configs/network/toy_two_areas_advanced")
    rules = set(network.connections["rule"])
    assert rules == {"pairwise_bernoulli", "fixed_indegree"}
    assert {entry.model for entry in network.synapses.values()} == {"static_synapse", "tsodyks2_synapse"}
    assert any(entry.receptor_port for entry in network.synapses.values())


def test_conductance_weights_stop_the_compensation():
    """A weight in nS is not a current: compensating it would add a current
    computed from conductances, so scaling with compensation stops."""
    conductance = _connection(n_synapses=1000, weight=1.0, unit="nS")
    network = _network([conductance])
    background = {
        name: input_cfg.model_copy(
            update={"weight": input_cfg.weight.model_copy(update={"unit": "nS"})}
        )
        for name, input_cfg in network.poisson_background.items()
    }
    network = network.model_copy(update={"poisson_background": background})

    with pytest.raises(ValueError, match="connection S -> T has a weight in nS"):
        _scaled(network, K_scaling=0.5)
    scaled = _scaled(network, K_scaling=0.5, preserve_mean_input=False)
    assert all(p.neuron.parameters.I_e is None for p in scaled.populations.values())
    with pytest.raises(ValueError, match="mean background current is computed only"):
        replace_background_by_mean_current(network)


def test_a_delay_that_can_round_to_zero_steps_is_refused_before_building():
    short = DelayDistribution(distribution="normal", mean=1.0, std=0.5, lower_bound=0.0, bound_mode="redraw")
    network = _network([_connection(n_synapses=100).model_copy(update={"delay": short})])

    with pytest.raises(ValueError, match="lower_bound 0.0 ms is below half the resolution"):
        NestBackend(network, SimulationConfig(t_sim=10.0)).check()


def test_final_connections_leave_out_empty_rows_and_keep_file_names_apart(tmp_path):
    from microcircuit_lab.config.yaml_files import read_yaml
    from microcircuit_lab.run_folder.write import write_final_connections

    # S -> T through synapse "x" and S -> T_x would both be S_to_T_x.csv.
    network = _network(
        [_connection(n_synapses=10, synapse="x"), _connection(n_synapses=10, target="T_x"), _connection(n_synapses=10)],
        synapses={"x": SynapseEntry(model="static_synapse")},
        extra_population="T_x",
    )
    some = SynapseList(np.array([0]), np.array([1]), np.array([5.0]), np.array([1.0]))
    none = SynapseList(np.array([], dtype=int), np.array([], dtype=int), np.array([]), np.array([]))

    write_final_connections(tmp_path, network, {0: some, 1: some, 2: none})

    rows = read_yaml(tmp_path / "final_connections" / "connectivity.yaml")["connections"]
    assert [row["file"] for row in rows] == ["synapses/S_to_T_x.csv", "synapses/S_to_T_x_row1.csv"]


def test_a_from_file_row_that_sets_weight_fields_is_told_to_write_only_the_unit():
    row = {"source": "S", "target": "T", "rule": "from_file", "file": "synapses/S_to_T.csv",
           "weight": {"mean": 5.0, "unit": "pA"}}
    with pytest.raises(ValueError, match="connections.0.weight.mean: with rule: from_file, the file gives every value"):
        ConnectionTable.from_yaml_rows([row])


def test_a_network_made_in_python_checks_its_populations_and_files():
    with pytest.raises(ValueError, match="Connection target population 'nowhere' is not defined"):
        _network([_connection(n_synapses=10, target="nowhere")])

    outside = _from_file_network(SynapseList(np.array([0]), np.array([1]), np.array([5.0]), np.array([1.0])))
    row = ConnectionConfig(source="S", target="T", rule="from_file", file="../S_to_T.csv",
                           weight=WeightDistribution(unit="pA"))
    with pytest.raises(ValueError, match="must be inside the network folder"):
        NetworkConfig(**{
            **{name: getattr(outside, name) for name in ("populations", "poisson_background", "reference")},
            "connections": ConnectionTable.from_yaml_rows([row]),
            "synapse_lists": {"../S_to_T.csv": outside.synapse_lists["synapses/S_to_T.csv"]},
        })
