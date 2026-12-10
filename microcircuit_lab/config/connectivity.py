"""What ``connectivity.yaml`` may contain: one row per projection. Its
weight and delay are in ``config/distributions.py``."""

from __future__ import annotations

import math

from pydantic import (
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    field_validator,
    model_validator,
)

from microcircuit_lab.config.distributions import (
    DelayDistribution,
    WeightDistribution,
    old_field_message,
)
from microcircuit_lab.config.frozen_config import FrozenConfig

# The field holding the number each connection rule takes.
RULE_NUMBER = {
    "fixed_total_number": "n_synapses",
    "fixed_indegree": "indegree",
    "fixed_outdegree": "outdegree",
    "pairwise_bernoulli": "p",
}

#: The arguments of a rule that is not shared, each a key of its own next to
#: the fields: a number, or true / false (``make_symmetric: true``).
RuleArguments = dict[str, StrictBool | StrictInt | StrictFloat]

#: The rules every backend implements. Any other name is looked up by the
#: backend: a rule of the simulator or of the project.
SHARED_RULES = (*RULE_NUMBER, "one_to_one", "all_to_all", "from_file")

#: Joins the populations of a connection's source or target, when it has
#: several, in the connection table and its CSV file (``E__c1;E__c2``).
POPULATION_SEPARATOR = ";"


def population_names(value: str) -> list[str]:
    """The populations of a source or target as the connection table holds
    it: one name, or several joined by ``POPULATION_SEPARATOR``."""
    return value.split(POPULATION_SEPARATOR)


class ConnectionConfig(FrozenConfig):
    """
    Description of one projection between two populations.

    ``rule`` says how the synapses are placed. Four rules take one number:

    - ``fixed_total_number``: ``n_synapses`` synapses in total;
    - ``fixed_indegree``: ``indegree`` synapses onto each target neuron;
    - ``fixed_outdegree``: ``outdegree`` synapses from each source neuron;
    - ``pairwise_bernoulli``: each source-target pair connected with
      probability ``p``.

    Two take none: ``one_to_one`` (the k-th source neuron to the k-th target
    neuron; the populations have the same size) and ``all_to_all``.
    ``from_file`` takes every synapse from the CSV ``file`` (see
    ``config/synapse_files.py``): the entry gives only the weight's unit
    (``weight: {unit: pA}``) and no delay. Any other
    name is looked up by the backend (see ``SHARED_RULES``) and takes its
    arguments as keys of their own instead of a number
    (``{rule: pairwise_poisson, pairwise_avg_num_conns: 0.3}``), each a number
    or true / false (``make_symmetric: true``). Such a rule may also use
    ``p``, ``indegree``, ``outdegree`` or ``n_synapses`` as one of its own
    arguments. The backend passes the keys to the simulator, which checks them.

    The core computes with the expected number of synapses
    (``builder_tools.mean_input.expected_synapses``), and ``scale_network`` scales
    the given number (``builder_tools.scaling.scale_rule_number``). Any other rule
    cannot be scaled yet.
    """

    # Any other key is an argument of the rule.
    model_config = ConfigDict(frozen=True, extra="allow")
    __pydantic_extra__: RuleArguments = Field(init=False)

    source: str | list[str] = Field(
        examples=["L4_E"],
        description="source population name, or a list of two or more populations connected as one source, "
        "their neurons together (e.g. the other clusters of a population: [E__c1, E__c2]); in a CSV file "
        "joined by ';' (E__c1;E__c2)",
    )
    target: str | list[str] = Field(
        examples=["L23_E"],
        description="target population name, or a list of two or more populations with one neuron model, "
        "connected as one target (their neurons together); in a CSV file joined by ';'",
    )
    rule: str = Field(
        default="fixed_total_number",
        description="how the synapses are placed: fixed_total_number, fixed_indegree, "
        "fixed_outdegree or pairwise_bernoulli, each with its own number (n_synapses, indegree, "
        "outdegree or p); one_to_one or all_to_all, with no number; from_file, with its file; or another "
        "rule, which the simulator looks up, with its arguments as keys of their own, each a number or "
        "true / false (e.g. pairwise_avg_num_conns: 0.3, make_symmetric: true)",
    )
    file: str | None = Field(
        default=None,
        description="from_file: CSV file, relative to the network folder (e.g. synapses/E_to_I.csv), with one row per synapse: "
        "source_index and target_index (from 0 in each population), weight (in the weight's unit) and "
        "delay (ms)",
    )
    n_synapses: int | None = Field(
        default=None,
        ge=0,
        examples=[1440000],
        description="fixed_total_number: total number of synapses in the projection",
    )
    indegree: int | None = Field(
        default=None, ge=0, description="fixed_indegree: synapses onto each target neuron"
    )
    outdegree: int | None = Field(
        default=None, ge=0, description="fixed_outdegree: synapses from each source neuron"
    )
    p: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="pairwise_bernoulli: probability that a source-target pair is connected",
    )
    allow_autapses: bool | None = Field(
        default=None,
        description="whether a neuron may connect to itself; omit to allow it (true)",
    )
    allow_multapses: bool | None = Field(
        default=None,
        description="whether a pair may have several synapses; omit to allow them (true)",
    )
    synapse: str | None = Field(
        default=None,
        examples=["depressing"],
        description="name of an entry in synapses.yaml; omit for the default synapse",
    )
    same_pairs: str | None = Field(
        default=None,
        examples=["E->E"],
        description="a label: the rows with the same label are made together, on the same neuron pairs, each "
        "with its own synapse, weight and delay (e.g. an AMPA and an NMDA synapse on every pair). They need "
        "the same source, target, rule, number and rule arguments; omit to draw the row's own pairs",
    )
    weight: WeightDistribution = Field(
        description="weight of each synapse; with rule: from_file, only its unit (the file gives the weights)"
    )
    delay: DelayDistribution = Field(
        default_factory=DelayDistribution,
        description="delay of each synapse; required, except with rule: from_file (the file gives the delays)",
    )

    @field_validator(*RULE_NUMBER.values(), mode="wrap")
    @classmethod
    def _limit_shared_rules_only(cls, value, handler, info):
        # A rule that is not shared takes these names as arguments of its own,
        # which its simulator checks: here only that each is a number or
        # true / false, as any other argument.
        if info.data.get("rule") in SHARED_RULES:
            return handler(value)
        if not isinstance(value, (bool, int, float)):
            raise ValueError(f"an argument of rule {info.data.get('rule')!r} is a number or true / false")
        return value

    @field_validator("source", "target")
    @classmethod
    def _check_population_lists(cls, value, info):
        names = [value] if isinstance(value, str) else value
        if any(POPULATION_SEPARATOR in name for name in names):
            raise ValueError(f"a population name has no {POPULATION_SEPARATOR!r}; write several populations as "
                             "a list, e.g. [E__c1, E__c2]")
        if isinstance(value, list) and len(value) < 2:
            raise ValueError(f"a list of populations has two or more; write one {info.field_name} as its name")
        return value

    @model_validator(mode="before")
    @classmethod
    def _refuse_parameters_and_number(cls, data):
        if isinstance(data, dict) and "parameters" in data:
            raise ValueError(old_field_message("parameters"))
        # "number" is the table's column for the rule's number, not an argument.
        if isinstance(data, dict) and "number" in data:
            raise ValueError(f"number is not a key of a connection: write the rule's number under its name, "
                             f"one of {list(RULE_NUMBER.values())}")
        return data

    @model_validator(mode="after")
    def _check_number_matches_rule(self) -> ConnectionConfig:
        needed = RULE_NUMBER.get(self.rule)
        others = [
            name for name in RULE_NUMBER.values() if name != needed and getattr(self, name) is not None
        ]
        if needed is not None and (getattr(self, needed) is None or others):
            raise ValueError(
                f"rule {self.rule!r} takes the number {needed!r} and no other"
                + (f"; remove {others}" if others else "")
            )
        # A rule that is not shared takes these names as arguments of its own.
        if needed is None and others and self.rule in SHARED_RULES:
            raise ValueError(f"rule {self.rule!r} takes no number; remove {others}")
        return self

    @model_validator(mode="after")
    def _check_file_matches_rule(self) -> ConnectionConfig:
        from_file = self.rule == "from_file"
        if from_file != (self.file is not None):
            raise ValueError("rule from_file needs file (the CSV file of its synapses); no other rule takes file")
        if from_file and (self.model_extra or self.allow_autapses is not None or self.allow_multapses is not None):
            raise ValueError("rule from_file: the file gives every synapse; remove allow_autapses, "
                             "allow_multapses and any argument")
        # Whether its weight and delay fit the rule is checked by the
        # connection table, for all connections at once.
        return self

    @property
    def number(self) -> int | float:
        """The number the rule takes (``n_synapses``, ``indegree``, ...); NaN
        for a rule that takes none."""
        return getattr(self, RULE_NUMBER[self.rule]) if self.rule in RULE_NUMBER else math.nan


class ConnectivityFile(FrozenConfig):
    """``connectivity.yaml``.

    Each row is a :class:`ConnectionConfig`: ``source``/``target`` names, a
    ``rule`` with its number, an optional ``synapse`` and a ``weight`` /
    ``delay`` distribution (above). A pair may have several rows with
    different synapses (e.g. AMPA and NMDA).

    The rows are listed under ``connections``, or, for a large network, kept
    in a CSV file named by ``connections_file`` (one row per connection, the
    same fields; see ``config/connection_table.py``). Give one of the two.
    """

    connections: list[ConnectionConfig] | None = Field(
        default=None,
        description="one entry per (source, target, synapse); leave a pair out rather "
        "than writing n_synapses: 0. Required unless connections_file is given",
    )
    connections_file: str | None = Field(
        default=None,
        description="instead of connections: a CSV file, relative to the network folder, "
        "with one row per connection (e.g. connections.csv), for a large network",
    )

    @model_validator(mode="before")
    @classmethod
    def _refuse_network_bound_mode(cls, data):
        if isinstance(data, dict) and "bound_mode" in data:
            raise ValueError(
                "bound_mode at the top of connectivity.yaml was removed: each weight and delay has its "
                "own, with its bound (e.g. weight: {distribution: normal, mean: 87.8, std: 8.78, "
                "lower_bound: 0, bound_mode: redraw, unit: pA})"
            )
        return data

    @model_validator(mode="after")
    def _check_one_source_of_rows(self) -> ConnectivityFile:
        if (self.connections is None) == (self.connections_file is None):
            raise ValueError("give either connections (a list) or connections_file (a CSV file)")
        return self
