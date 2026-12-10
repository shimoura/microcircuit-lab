"""All connections of a network as one table, one column per field.

``connectivity.py`` describes one connection (``ConnectionConfig``: its
fields, limits and defaults). This module holds all connections of a network
together, as columns: a large network (e.g. a multi-area model) can have
millions of connections, and a step that changes them (e.g. every weight
divided by ``sqrt(K_scaling)``) then changes a whole column at once, with no
loop over rows and no Python object per row.

Each column is checked with pydantic against its field in ``ConnectionConfig``,
so a connection is described in one place only.

A large network can keep its connections in a CSV file, named by
``connections_file`` in ``connectivity.yaml``, with the same columns. There the
rule's number goes under its own name (``n_synapses``, ``indegree``,
``outdegree`` or ``p``), as in the YAML file, and a column with a default
can be left out.

The arguments of a rule or distribution that is not shared are columns of
their own: ``pairwise_avg_num_conns`` for the rule, ``weight.beta`` for the
weight's distribution. A weight's or delay's argument is a number; a rule's is
a number or true / false (``make_symmetric``), all of a column the same kind.
A row that does not use one leaves it empty (NaN for numbers, None for
true / false). A rule that is not shared may also use ``p``, ``indegree``,
``outdegree`` or ``n_synapses`` as arguments: they are columns of their own
too, and ``number`` stays NaN in its rows.

A connection with several source or target populations (a list in the YAML
file) holds them joined by ``;`` (``E__c1;E__c2``), as its CSV cell does.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Annotated, Any

import numpy as np
import pandas as pd
from pydantic import TypeAdapter, ValidationError
from pydantic.fields import FieldInfo

from microcircuit_lab.config.connectivity import (
    POPULATION_SEPARATOR,
    RULE_NUMBER,
    SHARED_RULES,
    ConnectionConfig,
    population_names,
)
from microcircuit_lab.config.distributions import (
    DelayDistribution,
    WeightDistribution,
    drawn_value_problems,
    expected_values,
    is_number_field,
    is_unset,
    old_field_message,
)


def _drawn_kind(name: str) -> str:
    """How a field of a weight or delay is stored (see COLUMNS)."""
    return "number" if is_number_field(name) else "text"


# Column name: how its values are stored. The names are the paths of the
# fields in a connectivity.yaml row; ``number`` is the number the row's rule
# takes (n_synapses, indegree, outdegree or p; NaN for a rule that takes none).
# Any other column is an argument (a number, or yes/no for a rule's true / false;
# see the module docstring).
COLUMNS = {
    "source": "text",
    "target": "text",
    "rule": "text",
    "number": "number",
    "allow_autapses": "yes/no",
    "allow_multapses": "yes/no",
    "synapse": "text",
    "same_pairs": "text",
    "file": "text",
    # Every field of a weight (with its unit) and of a delay: text or a number.
    **{f"weight.{name}": _drawn_kind(name) for name in DelayDistribution.model_fields},
    "weight.unit": "text",
    **{f"delay.{name}": _drawn_kind(name) for name in DelayDistribution.model_fields},
}


def _kind(column: str) -> str:
    """How a column's values are stored: its entry in COLUMNS, or a number for an argument
    (an argument of true / false is stored as yes/no, see :func:`_as_column`)."""
    return COLUMNS.get(column, "number")


def _argument_problem(column: str) -> str | None:
    """Why a column that is not in COLUMNS cannot be an argument; None if it can."""
    group, _, name = column.rpartition(".")
    if group not in ("", "weight", "delay"):
        return f"unknown connection column {column!r}: an argument is <name>, weight.<name> or delay.<name>"
    if old_field_message(name):
        return f"{column}: {old_field_message(name)}"
    if not group and name in ConnectionConfig.model_fields and name not in RULE_NUMBER.values():
        return f"{column!r} is a field of a connection, not a column (the rule's number is the column 'number')"
    return None


def given_arguments(values: Mapping[str, float | bool | None]) -> dict[str, int | float | bool]:
    """The arguments of one row that are set (not NaN or None), a whole number
    as an int: the table holds them as floats, and a simulator may need an int
    (e.g. NEST's ``uniform_int``). True / false stay as they are."""
    return {name: value if isinstance(value, bool) or not float(value).is_integer() else int(value)
            for name, value in values.items() if value is not None and value == value}


def _check_every_field_has_a_column() -> None:
    """A field of ConnectionConfig (or of its weight or delay) without a column
    would be lost when rows become a table: fail as soon as the module loads."""

    fields = [f"{group}.{name}" for group, model in (("weight", WeightDistribution),
                                                      ("delay", DelayDistribution))
              for name in model.model_fields]
    fields += [name for name in ConnectionConfig.model_fields
               if name not in ("weight", "delay", *RULE_NUMBER.values())]
    missing = [name for name in fields if name not in COLUMNS]
    if missing:
        raise RuntimeError(f"connection field(s) {missing} have no column: add them to COLUMNS.")


def _field(column: str) -> FieldInfo:
    """The field of ``ConnectionConfig`` (or of its weight or delay) behind a column."""
    group, _, name = column.rpartition(".")
    model = {"": ConnectionConfig, "weight": WeightDistribution, "delay": DelayDistribution}[group]
    return model.model_fields[name]


_check_every_field_has_a_column()


class ConnectionTable:
    """
    The connections of a network, one row per connection, held as columns.

    ``table["weight.mean"]`` is a column, a read-only numpy array. A table
    never changes once made: :meth:`with_columns` and :meth:`keep_rows`
    return a new one.
    """

    def __init__(self, columns: Mapping[str, Any], *, copy: bool = True) -> None:
        """
        Parameters
        ----------
        columns
            ``{column name: values}``, one value per connection. A column
            with a default in ``ConnectionConfig`` can be left out.
        copy
            Copy the arrays given, so changing them later cannot change the
            table. ``False`` for arrays that nothing else holds (saves a copy
            of each column of a large table).
        """
        self._columns = _fill_defaults(columns, copy)
        _check_columns(self._columns, COLUMNS)

    # Making and writing -----------------------------------------------------

    @classmethod
    def from_yaml_rows(cls, rows: Iterable[ConnectionConfig | Mapping[str, Any]]) -> ConnectionTable:
        """A table from the rows of ``connectivity.yaml`` (dicts, or
        ``ConnectionConfig`` objects already checked)."""

        rows = [row if isinstance(row, ConnectionConfig) else ConnectionConfig.model_validate(row)
                for row in rows]
        arguments = {
            f"{group}.{name}" if group else name: None
            for row in rows
            for group, extra in (("", _rule_arguments(row)), ("weight", row.weight.model_extra),
                                 ("delay", row.delay.model_extra))
            for name in extra
        }
        return cls({column: [_value(row, column) for row in rows] for column in [*COLUMNS, *arguments]},
                   copy=False)

    @classmethod
    def read_csv(cls, path: str | Path) -> ConnectionTable:
        """A table from a CSV file (see the module docstring for its columns)."""

        # Every setting written out: pandas' defaults would read text such as
        # "NA" or "None" as missing, and guess the type of each column (numbers
        # are read exactly, since pandas 3). Here only an empty cell is "not set", and each
        # column has the type COLUMNS gives it (text read as categories: one
        # string per distinct name, not one per row; an argument is a number).
        types = {"text": "category", "yes/no": "boolean", "number": "float64"}
        # The header first: a column of earlier versions holds text (parameters: JSON).
        header = pd.read_csv(path, nrows=0).columns
        # An argument is left for pandas to read as numbers or true / false.
        dtype = {column: types[COLUMNS[column]] for column in header if column in COLUMNS}
        if "number" in header:
            raise ValueError(f"{path}: no column 'number' in a file; give each rule's number "
                             f"under its name, one of {list(RULE_NUMBER.values())}.")
        old = [f"{column}: {old_field_message(column.rpartition('.')[2])}" for column in header
               if old_field_message(column.rpartition(".")[2])]
        if old:
            raise ValueError(f"{path}: " + "; ".join(old))
        try:
            frame = pd.read_csv(path, dtype=dtype, keep_default_na=False, na_values=[""])
        except ValueError as error:
            # e.g. text in a number's column
            raise ValueError(f"{path}: {error}") from None
        columns = {name: _csv_column(frame[name]) for name in frame.columns}
        for name in columns:
            if name not in COLUMNS and columns[name].dtype.kind not in "biuf" and not _holds_bool(columns[name]):
                raise ValueError(f"{path}: {name}: an argument is a number or true / false.")

        # The rule's number, from the column named after the rule.
        rule = columns.get("rule", _field("rule").default)
        takes_number = np.broadcast_to(np.isin(rule, list(RULE_NUMBER)), (len(frame),))
        if takes_number.any() and not any(name in columns for name in RULE_NUMBER.values()):
            raise ValueError(f"{path}: no column for the number of the rule; add one of "
                             f"{list(RULE_NUMBER.values())}.")
        number = np.full(len(frame), np.nan)
        shared = np.broadcast_to(np.isin(rule, SHARED_RULES), number.shape)
        for rule_name, name in RULE_NUMBER.items():
            if name in columns:
                rows = np.broadcast_to(rule == rule_name, number.shape)
                values = np.asarray(columns.pop(name), dtype=float)
                # A number under another shared rule's name would be lost: refuse it.
                misplaced = np.flatnonzero(shared & ~rows & ~np.isnan(values))
                if misplaced.size:
                    i = misplaced[0]
                    found = rule[i] if isinstance(rule, np.ndarray) else rule
                    raise ValueError(f"{path}: line {i + 2}, {name}: set, but the rule is {found}.")
                number[rows] = values[rows]
                # Under a rule that is not shared, it is one of that rule's arguments.
                if not shared.all() and (~shared & ~np.isnan(values)).any():
                    columns[name] = np.where(shared, np.nan, values)
        columns["number"] = number

        try:
            return cls(columns, copy=False)  # arrays made here, held by nothing else
        except ValueError as error:
            # "connections.12.p" -> "line 14, p": the line in the file, after the header.
            message = re.sub(r"connections\.(\d+)\.", lambda m: f"line {int(m[1]) + 2}, ", str(error))
            raise ValueError(f"{path}: {message}") from error

    def write_csv(self, path: str | Path) -> None:
        """Write the table as CSV: the rule's number under its own name, and
        every column with a value, defaults included (e.g. ``rule``,
        ``weight.distribution``), so the file states what is simulated. A
        column no row sets (e.g. ``synapse``) is left out."""

        frame = pd.DataFrame(self._columns)
        for rule, name in RULE_NUMBER.items():
            rows = frame["rule"] == rule
            if rows.any():
                values = frame["number"].where(rows)
                # A rule that is not shared may have the name as an argument of its own.
                if name in frame.columns:
                    values = values.fillna(frame.pop(name))
                # Next to the rule, as in connectivity.yaml.
                frame.insert(frame.columns.get_loc("number"), name,
                             values if name == "p" or (values.dropna() % 1 != 0).any() else values.astype("Int64"))
        frame = frame.drop(columns="number")
        for column in list(frame.columns):
            field = _field(column) if column in COLUMNS else None
            if field is not None and (field.is_required() or field.default is not None):
                continue
            if column not in RULE_NUMBER.values() and frame[column].isna().all():
                frame = frame.drop(columns=column)
        frame.to_csv(path, index=False)

    def to_yaml_rows(self) -> list[dict[str, Any]]:
        """The rows as ``connectivity.yaml`` writes them: nested dicts, the
        rule's number under its own name, fields that are not set left out."""

        columns = {column: values.tolist() for column, values in self._columns.items()}
        rows = []
        for i in range(len(self)):
            row: dict[str, Any] = {}
            for column, values in columns.items():
                value = values[i]
                if column == "number":
                    name = RULE_NUMBER.get(columns["rule"][i])
                    if name is not None:
                        row[name] = value if name == "p" else int(value)
                elif not is_unset(value):
                    if column not in COLUMNS:
                        value = given_arguments({column: value})[column]
                    elif column in ("source", "target") and POPULATION_SEPARATOR in value:
                        value = population_names(value)
                    group, _, name = column.rpartition(".")
                    (row.setdefault(group, {}) if group else row)[name] = value
            rows.append(row)
        return rows

    # Reading ----------------------------------------------------------------

    def __len__(self) -> int:
        return len(self._columns["source"])

    def __getitem__(self, column: str) -> np.ndarray:
        """A column, e.g. ``table["weight.mean"]``."""
        return self._columns[column]

    def arguments(self, group: str) -> dict[str, np.ndarray]:
        """The argument columns of the rows' ``"rule"``, or of the
        distribution of their ``"weight"`` or ``"delay"``, by argument name:
        ``{"beta": table["weight.beta"]}``."""
        prefix = "" if group == "rule" else group
        return {column.rpartition(".")[2]: values for column, values in self._columns.items()
                if column not in COLUMNS and column.rpartition(".")[0] == prefix}

    def expected(self, group: str) -> np.ndarray:
        """The mean of each row's weight or delay (``group``) before any bound:
        its ``value``, ``mean``, or the middle of ``min`` and ``max`` (see
        :func:`~microcircuit_lab.config.distributions.expected_values`)."""
        return expected_values({name: self._columns[f"{group}.{name}"] for name in DelayDistribution.model_fields})

    def several_populations(self) -> np.ndarray:
        """Whether each row has several sources or targets (``E__c1;E__c2``)."""
        return (map_values(self._columns["source"], _has_several, bool) |
                map_values(self._columns["target"], _has_several, bool))

    def population_pairs(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Each row's pairs of a source and a target population, one entry per
        pair (a row with two sources and three targets gives six). Returns
        the rows, the sources and the targets."""

        source, target = self._columns["source"], self._columns["target"]
        several = self.several_populations()
        if not several.any():
            return np.arange(len(self)), source, target
        # A row with several populations stands for a row per pair, so such
        # rows are few: a plain loop over them.
        listed = [(i, one_source, one_target) for i in np.flatnonzero(several)
                  for one_source in population_names(source[i]) for one_target in population_names(target[i])]
        rows = np.concatenate([np.flatnonzero(~several), [i for i, _, _ in listed]]).astype(np.int64)
        sources = np.concatenate([source[~several], np.asarray([name for _, name, _ in listed], dtype=object)])
        targets = np.concatenate([target[~several], np.asarray([name for _, _, name in listed], dtype=object)])
        order = np.argsort(rows, kind="stable")
        return rows[order], sources[order], targets[order]

    def duplicates(self, columns: list[str]) -> list[tuple]:
        """The combinations of values in ``columns`` found in more than one row.
        A row with several sources or targets counts once for each pair of a
        source and a target."""

        rows, sources, targets = self.population_pairs()
        pairs = {"source": sources, "target": targets}
        # pandas finds repeated rows by hashing them.
        frame = pd.DataFrame({column: pairs[column] if column in pairs else self._columns[column][rows]
                              for column in columns})
        doubled = frame[frame.duplicated(keep=False)].drop_duplicates()
        return [tuple(None if is_unset(v) else v for v in row)
                for row in doubled.itertuples(index=False)]

    # A new table ------------------------------------------------------------

    def with_columns(self, *, copy: bool = True, **columns: Any) -> ConnectionTable:
        """A copy with these columns replaced; only they are checked again.
        For a name with a dot, pass a dict: ``with_columns(**{"weight.mean": values})``.
        ``copy=False`` for arrays that nothing else holds (see :class:`ConnectionTable`)."""

        unknown = [name for name in columns if name not in self._columns]
        if unknown:
            raise ValueError(f"unknown connection column(s) {unknown}.")
        table = ConnectionTable.__new__(ConnectionTable)
        table._columns = {**self._columns,
                          **{name: _as_column(name, values, copy) for name, values in columns.items()}}
        changed = set(columns) | ({"number"} if "rule" in columns else set())
        _check_columns(table._columns, changed)
        return table

    def keep_rows(self, keep: np.ndarray) -> ConnectionTable:
        """A copy with only the rows where ``keep`` is true."""

        keep = np.asarray(keep, dtype=bool)
        table = ConnectionTable.__new__(ConnectionTable)
        table._columns = {column: _read_only(values[keep]) for column, values in self._columns.items()}
        return table

    # The table never changes, so a copy can be the table itself.
    def __copy__(self) -> ConnectionTable:
        return self

    def __deepcopy__(self, memo) -> ConnectionTable:
        return self

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ConnectionTable):
            return NotImplemented
        return len(self) == len(other) and self._columns.keys() == other._columns.keys() and all(
            np.array_equal(self[c], other[c], equal_nan=self[c].dtype.kind == "f") for c in self._columns
        )

    def __repr__(self) -> str:
        return f"ConnectionTable({len(self)} connections)"


def to_connection_table(value: Any) -> ConnectionTable:
    """A table as it is, or a table made from the rows of connectivity.yaml."""
    return value if isinstance(value, ConnectionTable) else ConnectionTable.from_yaml_rows(value)


def _value(row: ConnectionConfig, column: str) -> Any:
    """The value of ``column`` in one row (NaN for an argument it does not give)."""
    if column == "number":
        return row.number
    if column in ("source", "target") and isinstance(getattr(row, column), list):
        return POPULATION_SEPARATOR.join(getattr(row, column))
    group, _, name = column.rpartition(".")
    entry = getattr(row, group) if group else row
    if column not in COLUMNS:
        if not group and name in _rule_arguments(row):
            return _rule_arguments(row)[name]
        return entry.model_extra.get(name, np.nan)
    return getattr(entry, name)


def _rule_arguments(row: ConnectionConfig) -> dict[str, int | float | bool]:
    """The arguments of a row's rule: its extra keys and, for a rule that is
    not shared, the fields ``p``, ``indegree``, ... when given."""
    if row.rule in SHARED_RULES:
        return row.model_extra
    return row.model_extra | {name: getattr(row, name) for name in RULE_NUMBER.values()
                              if getattr(row, name) is not None}


def _fill_defaults(columns: Mapping[str, Any], copy: bool) -> dict[str, np.ndarray]:
    """Every column as a read-only array (see :func:`_as_column`); a left-out
    column gets its field's default. A column not in COLUMNS is an argument."""

    problems = [_argument_problem(name) for name in columns if name not in COLUMNS]
    problems = [problem for problem in problems if problem]
    if problems:
        raise ValueError("; ".join(problems))
    n = len(columns["source"]) if "source" in columns else 0

    filled = {}
    for column in COLUMNS:
        if column in columns:
            filled[column] = _as_column(column, columns[column], copy)
        elif column != "number" and not _field(column).is_required():
            filled[column] = _as_column(column, [_field(column).default] * n, copy=False)
        else:
            raise ValueError(f"the connections have no column {column!r}.")
    for column in columns:
        if column not in COLUMNS:
            filled[column] = _as_column(column, columns[column], copy)
    return filled


def _holds_bool(values: Any) -> bool:
    """Whether a column's values include a true / false."""
    if isinstance(values, np.ndarray) and values.dtype.kind != "O":
        return values.dtype.kind == "b"
    return any(isinstance(value, (bool, np.bool_)) for value in values)


def _as_column(column: str, values: Any, copy: bool) -> np.ndarray:
    """One column as a read-only numpy array: numbers as floats (NaN where
    not set), text and yes/no as Python objects (None where not set). A rule's
    argument given as true / false is yes/no too. With ``copy``, never the
    array given (see :class:`ConnectionTable`)."""

    if column not in COLUMNS and "." not in column and _holds_bool(values):
        flags = [None if is_unset(value) else value for value in values]
        if not all(flag is None or isinstance(flag, (bool, np.bool_)) for flag in flags):
            raise ValueError(f"{column}: a rule's argument is true / false or a number in every row, not both.")
        return _read_only(np.array([None if flag is None else bool(flag) for flag in flags], dtype=object))
    make = np.array if copy else np.asarray
    return _read_only(make(values, dtype=float if _kind(column) == "number" else object))


def _check_columns(columns: dict[str, np.ndarray], which: Iterable[str]) -> None:
    """Check the columns named in ``which`` with pydantic, each against its
    field in ``ConnectionConfig``; the number against the field of each row's
    rule (n_synapses, ..., p). Raises one error listing every column with a
    problem, e.g. ``connections.12.weight.std: Input should be greater
    than or equal to 0``."""

    problems = []
    for column in which:
        # An argument is checked by the simulator; the table holds it as a number.
        if column != "number" and column in COLUMNS:
            problems += _problems(column, columns[column], _checker(column))
    if "number" in which:
        for rule, name in RULE_NUMBER.items():
            rows = np.flatnonzero(columns["rule"] == rule)
            if rows.size:
                problems += _problems(name, columns["number"][rows], _checker(name, required=True), rows)
    if {"rule", "number", "file", "same_pairs"} & set(which):
        problems += _rule_problems(columns)
    for column in ("source", "target"):
        if {column, "rule"} & set(which):
            problems += _list_problems(columns, column)
    # Without a same_pairs label, this returns at once.
    problems += _same_pairs_problems(columns)
    for group in ("weight", "delay"):
        if any(column.startswith(f"{group}.") for column in which):
            fields = {name: columns[f"{group}.{name}"] for name in DelayDistribution.model_fields}
            fields |= {column.partition(".")[2]: values for column, values in columns.items()
                       if column not in COLUMNS and column.startswith(f"{group}.")}
            for field, rows, message in drawn_value_problems(fields, group, columns["rule"] == "from_file"):
                i = int(np.flatnonzero(rows)[0])
                more = f" (and {rows.sum() - 1} more rows)" if rows.sum() > 1 else ""
                problems.append(f"connections.{i}.{group}.{field}: {message}{more}")
    if problems:
        raise ValueError("\n".join(problems))


def _rule_problems(columns: dict[str, np.ndarray]) -> list[str]:
    """A number for a rule that takes none; a file without rule from_file,
    or the other way round (see ConnectionConfig)."""

    problems = []
    rows = ~np.isin(columns["rule"], list(RULE_NUMBER)) & ~np.isnan(columns["number"])
    if rows.any():
        i = int(np.flatnonzero(rows)[0])
        problems.append(f"connections.{i}.rule: {columns['rule'][i]!r} takes no number")
    rows = (columns["rule"] == "from_file") != ~is_unset(columns["file"])
    if rows.any():
        i = int(np.flatnonzero(rows)[0])
        problems.append(f"connections.{i}.file: rule from_file needs file (the CSV file of its synapses); "
                        "no other rule takes file")
    rule_arguments = [column for column in columns if column not in COLUMNS and "." not in column]
    # A shared rule's number is in ``number``, not in an argument of its own.
    for column in RULE_NUMBER.values():
        rows = np.isin(columns["rule"], SHARED_RULES) & ~is_unset(columns[column]) if column in columns else []
        if np.any(rows):
            i = int(np.flatnonzero(rows)[0])
            problems.append(f"connections.{i}.{column}: rule {columns['rule'][i]!r} takes its number in "
                            "the column 'number'")
    for column in ("allow_autapses", "allow_multapses", "same_pairs", *rule_arguments):
        rows = (columns["rule"] == "from_file") & ~is_unset(columns[column])
        if rows.any():
            i = int(np.flatnonzero(rows)[0])
            problems.append(f"connections.{i}.{column}: rule from_file: the file gives every synapse; remove it")
    return problems


def map_values(values: np.ndarray, function, dtype) -> np.ndarray:
    """``function(value)`` for each of ``values``, as an array of ``dtype``,
    worked out once for each distinct value: a column of millions of rows
    has few distinct sources or targets."""

    # pandas finds the distinct values by hashing; numpy would sort millions of strings.
    codes, distinct = pd.factorize(values)
    return np.asarray([function(value) for value in distinct], dtype=dtype)[codes]


def _has_several(value: str) -> bool:
    """Whether a source or target holds several populations (``E__c1;E__c2``)."""
    return POPULATION_SEPARATOR in value


def _list_problems(columns: dict[str, np.ndarray], column: str) -> list[str]:
    """Several sources or targets (``column``; ``E__c1;E__c2``) with an empty
    or repeated name, or with a rule that doesn't take them yet."""

    several = map_values(columns[column], _has_several, bool)
    if not several.any():
        return []
    problems = []
    rows = np.flatnonzero(several & map_values(columns[column], _repeated_or_empty, bool))
    if rows.size:
        more = f" (and {rows.size - 1} more rows)" if rows.size > 1 else ""
        problems.append(f"connections.{rows[0]}.{column}: {columns[column][rows[0]]!r}: several populations are "
                        f"distinct names, each once, joined by {POPULATION_SEPARATOR!r}{more}")
    rows = np.flatnonzero(several & np.isin(columns["rule"], ["from_file", "one_to_one"]))
    if rows.size:
        more = f" (and {rows.size - 1} more rows)" if rows.size > 1 else ""
        problems.append(f"connections.{rows[0]}.{column}: several {column}s with rule {columns['rule'][rows[0]]} "
                        "aren't implemented yet; give each pair of a source and a target population a row of "
                        f"its own{more}")
    return problems


def _repeated_or_empty(value: str) -> bool:
    """Whether several populations (``E__c1;E__c2``) have an empty or repeated name."""
    names = population_names(value)
    return "" in names or len(set(names)) < len(names)


def _same_pairs_problems(columns: dict[str, np.ndarray]) -> list[str]:
    """Rows with one ``same_pairs`` label that can't be made on the same
    pairs: another source, target, rule, number, autapses, multapses or rule
    argument than the label's first row."""

    labelled = np.flatnonzero(~is_unset(columns["same_pairs"]))
    if not labelled.size:
        return []
    problems = []
    # The first row of each label, for every labelled row.
    _, first, label_number = np.unique(columns["same_pairs"][labelled].astype(str), return_index=True,
                                       return_inverse=True)
    first_row = labelled[first][label_number]
    rule_arguments = [column for column in columns if column not in COLUMNS and "." not in column]
    for column in ("source", "target", "rule", "number", "allow_autapses", "allow_multapses", *rule_arguments):
        here, there = columns[column][labelled], columns[column][first_row]
        differ = np.flatnonzero((here != there) & ~(is_unset(here) & is_unset(there)))
        if differ.size:
            i, j = int(labelled[differ[0]]), int(first_row[differ[0]])
            more = f" (and {differ.size - 1} more rows)" if differ.size > 1 else ""
            problems.append(f"connections.{i}.{column}: the rows of same_pairs {columns['same_pairs'][i]!r} are "
                            f"made on the same pairs, so they need the {column} of connections.{j}{more}")
    return problems


@functools.cache
def _checker(column: str, required: bool = False) -> TypeAdapter:
    """A pydantic check of a whole column, against the field behind it (a
    column name, or the name of a rule's number such as ``p``). With
    ``required``, ``None`` is refused even if the field allows it. Made once
    per column, then reused."""

    field = ConnectionConfig.model_fields[column] if column in RULE_NUMBER.values() else _field(column)
    annotation = field.annotation
    # The table holds several sources or targets as one text (E__c1;E__c2).
    if column in ("source", "target"):
        annotation = str
    if required:
        annotation = int if annotation == int | None else float
    if field.metadata:
        annotation = Annotated[(annotation, *field.metadata)]
    return TypeAdapter(list[annotation])


def _problems(name: str, values: np.ndarray, checker: TypeAdapter, rows=None) -> list[str]:
    """The first problem pydantic finds in a column, and how many rows have one."""

    values = values.tolist()
    if isinstance(values[0] if values else None, float):
        values = [None if v != v else v for v in values]  # NaN (not set) as None
    try:
        checker.validate_python(values)
    except ValidationError as error:
        errors = error.errors()
        i = errors[0]["loc"][0]
        row = rows[i] if rows is not None else i
        more = f" (and {len(errors) - 1} more rows)" if len(errors) > 1 else ""
        return [f"connections.{row}.{name}: {errors[0]['msg']}{more}"]
    return []


def _csv_column(column: pd.Series) -> np.ndarray:
    """A column read by pandas as a numpy array, ``None`` (text, yes/no) or
    NaN (numbers) where the cell is empty. Text keeps one string object per
    distinct value, shared by its rows, rather than one per row."""
    if isinstance(column.dtype, pd.CategoricalDtype):
        labels = np.append(np.asarray(column.cat.categories, dtype=object), None)
        return labels[column.cat.codes.to_numpy()]  # code -1 (empty cell) picks None
    if column.dtype == "boolean":
        return column.to_numpy(dtype=object, na_value=None)
    return column.to_numpy()


def _read_only(values: np.ndarray) -> np.ndarray:
    """A read-only view, so a table's columns cannot be changed in place."""
    view = values.view()
    view.flags.writeable = False
    return view
