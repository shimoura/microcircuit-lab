"""What ``synapses.yaml`` may contain: one entry per synapse type, by name.

A connection, background input or stimulus names its synapse
(``synapse: nmda``); the entry holds the simulator's synapse model, its
parameters and the receptor port it reaches. Without ``synapse:``, the
simulator's default synapse is used, on the default receptor port.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import (
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    field_validator,
)

from microcircuit_lab.config.distributions import DrawnModelValue
from microcircuit_lab.config.frozen_config import FrozenConfig


class SynapseEntry(FrozenConfig):
    """
    One entry of ``synapses.yaml`` (the file key is the synapse's name).

    Weight and delay are not set here: each connection draws its own, and it
    is the model's ``weight``. With a plastic model, the weights the scaling
    compensates are the initial ones; with short-term plasticity (e.g.
    ``tsodyks2_synapse``) each spike transmits weight x u x x, so a weight
    converted from a PSP gives that PSP at u x = 1 (half of it on the first
    spike with U = 0.5).
    """

    model: str = Field(
        examples=["tsodyks2_synapse"],
        description="the simulator's synapse model name, e.g. static_synapse or stdp_synapse",
    )
    parameters: dict[str, StrictInt | StrictFloat | StrictBool | DrawnModelValue] = Field(
        default_factory=dict,
        examples=[{"U": 0.5, "tau_rec": 800.0}],
        description="parameters passed to that model as-is (not weight and delay, which each connection "
        "gives); the backend validates them. A value is a "
        "number, true or false, or drawn for every synapse, written as for a neuron parameter "
        "(e.g. U: {distribution: normal, mean: 0.5, std: 0.1, lower_bound: 0, upper_bound: 1, "
        "bound_mode: redraw})",
    )
    receptor_port: (
        Annotated[StrictInt, Field(ge=1)] | Annotated[StrictStr, Field(min_length=1)] | None
    ) = Field(
        default=None,
        examples=[1],
        description="receptor port of the target neuron: a number (e.g. 1 for AMPA in a "
        "multisynapse model) or a name the target's model defines; omit for the default port "
        "(0). The scaling compensation is only computed for the default port",
    )

    @field_validator("parameters")
    @classmethod
    def _no_weight_or_delay(cls, parameters: dict) -> dict:
        # Each connection, background input and stimulus gives its own; here they would be ignored or win silently.
        for name in ("weight", "delay"):
            if name in parameters:
                raise ValueError(
                    f"{name} is given by each connection (connectivity.yaml), background input or stimulus, "
                    "not in synapses.yaml"
                )
        return parameters

    @field_validator("receptor_port")
    @classmethod
    def _port_number_as_number(cls, port: int | str | None) -> int | str | None:
        # A port name is never only digits; "1" in quotes is a number written as text.
        if isinstance(port, str) and port.isdigit():
            raise ValueError(f"a port number is written without quotes: receptor_port: {port}")
        return port


class SynapsesFile(FrozenConfig):
    """``synapses.yaml`` (optional; only read when ``network.yaml`` names it)."""

    synapses: dict[str, SynapseEntry] = Field(
        default_factory=dict,
        description="one entry per synapse, keyed by any name; connections, background "
        "inputs and stimuli refer to it by that name",
    )
