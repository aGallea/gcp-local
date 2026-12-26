"""Query parameters (`@name` and `?`) → DuckDB named parameters."""

import base64
from typing import Any, cast

import sqlglot
from sqlglot import TokenType, exp

from gcp_local.services.bigquery.errors import InvalidQuery
from gcp_local.services.bigquery.types import scalar_ddl


def name_positional_parameters(
    sql: str, parameters: list[dict[str, Any]]
) -> tuple[str, list[dict[str, Any]]]:
    """Turn each `?` into `@_pN`: translation may repeat or reorder a parameter."""
    if "?" not in sql:
        return sql, parameters
    marks = [
        t for t in sqlglot.tokenize(sql, read="bigquery") if t.token_type == TokenType.PLACEHOLDER
    ]
    if not marks:
        return sql, parameters
    if any(p.get("name") for p in parameters):
        raise InvalidQuery("named and positional parameters can't be mixed in one query")
    if len(marks) > len(parameters):
        raise InvalidQuery(
            f"query has {len(marks)} positional parameter(s) but {len(parameters)} were given"
        )
    for i, mark in reversed(list(enumerate(marks))):
        sql = f"{sql[: mark.start]}@_p{i}{sql[mark.end + 1 :]}"
    return sql, [{**p, "name": f"_p{i}"} for i, p in enumerate(parameters)]


def bind_parameters(
    tree: exp.Expression, parameters: list[dict[str, Any]]
) -> tuple[exp.Expression, dict[str, Any]]:
    """Give each parameter in `tree` its declared type, and return the values to bind."""
    by_name = {str(p.get("name") or "").lower(): p for p in parameters}
    values: dict[str, Any] = {}
    for node in list(tree.find_all(exp.Parameter)):
        name = node.name.lower()
        if name not in by_name:
            raise InvalidQuery(f"Query parameter '{node.name}' not found")
        param_type = by_name[name].get("parameterType") or {}
        values[name] = _value(by_name[name].get("parameterValue") or {}, param_type)
        # The API sends every scalar as a string, so the cast also does the parsing.
        typed = exp.cast(
            exp.Parameter(this=exp.var(name)),
            exp.DataType.build(_ddl(param_type), dialect="duckdb"),
        )
        if node is tree:
            tree = typed
        else:
            node.replace(typed)
    return tree, values


def _ddl(param_type: dict[str, Any]) -> str:
    kind = str(param_type.get("type", "")).upper()
    if kind == "ARRAY":
        return f"{_ddl(param_type.get('arrayType') or {})}[]"
    if kind in {"STRUCT", "RECORD"}:
        fields = param_type.get("structTypes") or []
        members = ", ".join(
            f"{exp.to_identifier(f.get('name') or f'_{i}', quoted=True).sql('duckdb')} "
            f"{_ddl(f.get('type') or {})}"
            for i, f in enumerate(fields)
        )
        return f"STRUCT({members})"
    return scalar_ddl(kind)


def _value(raw: dict[str, Any], param_type: dict[str, Any]) -> Any:
    kind = str(param_type.get("type", "")).upper()
    if kind == "ARRAY":
        element = param_type.get("arrayType") or {}
        return [_value(v, element) for v in raw.get("arrayValues") or []]
    if kind in {"STRUCT", "RECORD"}:
        given = raw.get("structValues")
        if given is None:
            return None
        return {
            f.get("name") or f"_{i}": _value(
                given.get(f.get("name")) or {}, cast(dict[str, Any], f.get("type") or {})
            )
            for i, f in enumerate(param_type.get("structTypes") or [])
        }
    value = raw.get("value")
    return base64.b64decode(value) if kind == "BYTES" and value is not None else value
