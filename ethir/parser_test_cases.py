from utils import field_name
import json
import os
import re
import sys

import sympy

# Operators ordered so that multi-character operators are matched before
# their single-character prefixes (">=" before "=", etc). clpq uses "="
# for equality, not "==", and "=<" (not "<=") for less-or-equal.
_OPERATORS = [">=", "<=", "=<", "=", ">", "<"]

_FLIPPED_OP = {
    "<": ">",
    "<=": ">=",
    "=<": ">=",
    ">": "<",
    ">=": "<=",
    "=": "!=",
    "!=": "="
}

_OP_SACO = {
    "<": "lt",
    "<=": "leq",
    "=<": "leq",
    ">": "gt",
    ">=": "geq",
    "=": "eq",
    "!=": "neq"
    }

# Ordered so "!=" is matched before the bare "=" it contains, and multi
# character operators before their single-character prefixes.
_COMPARE_OPERATORS = ["!=", ">=", "<=", "=<", "=", ">", "<"]

_COMPARE_FUNCS = {
    "=": sympy.Eq,
    "!=": sympy.Ne,
    ">": sympy.Gt,
    ">=": sympy.Ge,
    "<": sympy.Lt,
    "<=": sympy.Le,
    "=<": sympy.Le,
}

def load_file(path):
    with open(path, "r") as f:
        return json.load(f)


def _normalize_int_types(signature):
    """Expand the bare 'uint'/'int' type aliases to their explicit 256-bit
    form ('uint256'/'int256'), leaving sized variants (uint8, int128, ...)
    untouched."""
    signature = re.sub(r"\buint\b", "uint256", signature)
    signature = re.sub(r"\bint\b", "int256", signature)
    return signature


def get_function_identifiers(data):
    """Return the identifier (signature) of every function in the file."""
    return [_normalize_int_types(function["signature"]) for function in data.get("functions", [])]


def get_state_variables_fields(data, st_vars=None):
    """Map each state variable to its field in the RBR: field(name) if the RBR
    names the state variables (st_vars, see utils.field_name) and the variable
    is one of them, field(gconst_name) for the other variables (constants) in
    that case, and field(gN) if the RBR does not name the state variables,
    where N is its position (0-indexed) in the stateVariables list."""
    state_variables = data.get("stateVariables", [])
    st_vars = st_vars or []
    fields = {}
    for i, variable in enumerate(state_variables):
        name = str(field_name(variable))
        if name in st_vars:
            fields[variable] = "field({})".format(name)
        elif st_vars:
            # Not a storage variable of the RBR (e.g. a constant): own field,
            # so that it never takes the place of a storage slot.
            fields[variable] = "field(gconst_{})".format(variable)
        else:
            fields[variable] = "field(g{})".format(i)
    return fields


def get_params_fields(params):
    """Map each function param to l(calldataloadN), where N is its position
    (0-indexed) in the params list."""
    return {param: "l(calldataload{})".format(i) for i, param in enumerate(params)}


def _split_operator(constraint):
    for op in _OPERATORS:
        idx = constraint.find(op)
        if idx != -1:
            return constraint[:idx].strip(), op, constraint[idx + len(op):].strip()
    return None


def _to_sympy_expr(expr_str):
    # Force every identifier found to be treated as a plain symbol, so
    # variable names that collide with sympy builtins (I, E, S, N, ...)
    # are not misinterpreted.
    names = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", expr_str))
    local_dict = {name: sympy.Symbol(name) for name in names}
    return sympy.sympify(expr_str, locals=local_dict)


# SWI-Prolog rational literal (e.g. "1r4" for 1/4), as printed by clpq.
# The lookbehind avoids matching inside identifiers such as "a1r2".
_RATIONAL_RE = re.compile(r"(?<![\w.])(\d+)r(\d+)\b")


def clear_rationals(constraint):
    """Rewrite a clpq constraint with rational coefficients ('chunk=1r4*amount')
    as an equivalent one with integer coefficients ('-amount+4*chunk=0'), by
    multiplying it by the (positive) lcm of the denominators, since SACO does
    not accept the SWI-Prolog rational syntax. Constraints without rationals
    are returned unchanged."""
    constraint = constraint.strip()
    if not _RATIONAL_RE.search(constraint):
        return constraint
    split = _split_comparison(constraint)
    if split is None:
        return constraint
    lhs, op, rhs = split
    lhs = _RATIONAL_RE.sub(r"(\1/\2)", lhs)
    rhs = _RATIONAL_RE.sub(r"(\1/\2)", rhs)
    expr = sympy.expand(_to_sympy_expr(lhs) - _to_sympy_expr(rhs))
    # The content is a positive rational, so dividing by it keeps op.
    _, primitive = expr.as_content_primitive()
    return "{}{}0".format(str(primitive).replace(" ", ""), op)


def unify_constraint(constraint):
    """Rewrite a clpq constraint that expresses 'a - b > 0' (or the
    equivalent addition form '-a + b > 0') as 'a > b', unifying both
    representations into "one element is greater/lesser/equal than the
    other". Constraints that don't reduce to a two-term difference
    against zero are returned unchanged."""
    constraint = constraint.strip()
    split = _split_operator(constraint)
    if split is None:
        return constraint

    lhs, op, rhs = split

    if rhs == "0":
        expr_str = lhs
    elif lhs == "0":
        expr_str = rhs
        op = _FLIPPED_OP[op]
    else:
        return constraint

    try:
        expr = _to_sympy_expr(expr_str)
    except (sympy.SympifyError, TypeError):
        return constraint

    terms = expr.as_ordered_terms()
    if len(terms) != 2:
        return constraint

    positive, negative = None, None
    for term in terms:
        if term.could_extract_minus_sign():
            negative = -term
        else:
            positive = term

    if positive is None or negative is None:
        return constraint

    return "{}{}{}".format(positive, op, negative)


def replace_identifiers(constraint, identifiers_mapping):
    """Replace every occurrence of a name in constraint with its mapped
    representation, longest names first so that no name is replaced as a
    substring of another."""
    for name in sorted(identifiers_mapping, key=len, reverse=True):
        pattern = r"\b{}\b".format(re.escape(name))
        constraint = re.sub(pattern, identifiers_mapping[name], constraint)
    return constraint


def _split_comparison(constraint):
    """Split 'left OP right' into (left, op, right), matching operators in
    _COMPARE_OPERATORS order so "!=" isn't mistaken for "=" followed by a
    stray "!"."""
    for op in _COMPARE_OPERATORS:
        idx = constraint.find(op)
        if idx != -1:
            return constraint[:idx].strip(), op, constraint[idx + len(op):].strip()
    return None


def to_saco_constraint(constraint):
    """Rewrite 'left OP right' as the SACO predicate 'opname(left,right)',
    using _OP_SACO for the operator name."""
    constraint = constraint.strip()
    split = _split_comparison(constraint)
    if split is None:
        return constraint
    left, op, right = split
    return "{}({},{})".format(_OP_SACO[op], left, right)


def _parse_concrete_assignments(test_case):
    """Parse concrete_values ('name == value') into {name: sympy value}."""
    assignments = {}
    for value in test_case.get("concrete_values", []):
        name, val = value.split("==")
        assignments[name.strip()] = _to_sympy_expr(val.strip())
    return assignments


def _evaluate_against_concrete_values(constraint, assignments):
    """Substitute every variable constraint references with its
    concrete_values assignment and evaluate the resulting comparison.
    Returns True/False when it reduces to a definite numeric truth value, or
    None when it can't be evaluated (e.g. it references a variable with no
    concrete value)."""
    split = _split_comparison(constraint)
    if split is None:
        return None

    lhs, op, rhs = split
    names = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", constraint))
    if not names <= assignments.keys():
        return None

    try:
        lhs_val = _to_sympy_expr(lhs).subs(assignments)
        rhs_val = _to_sympy_expr(rhs).subs(assignments)
        return bool(_COMPARE_FUNCS[op](lhs_val, rhs_val))
    except (sympy.SympifyError, TypeError):
        return None


def _process_constraints(constraints, identifiers_mapping):
    unified = [unify_constraint(constraint) for constraint in constraints]
    substituted = [replace_identifiers(constraint, identifiers_mapping) for constraint in unified]
    return [to_saco_constraint(constraint) for constraint in substituted]


def partition_constraints(test_case, identifiers_mapping):
    """Split constraints_clpq against the test case's concrete_values into:
    - constraints already guaranteed by concrete_values, which are dropped
      (they carry no extra information);
    - constraints contradicted by concrete_values, returned as
      constraints_clpq_unfeasible;
    - everything else, returned as constraints_clpq.
    """
    assignments = _parse_concrete_assignments(test_case)
    feasible, unfeasible = [], []
    for constraint in test_case.get("constraints_clpq", []):
        constraint = clear_rationals(constraint)
        verdict = _evaluate_against_concrete_values(constraint, assignments)
        if verdict is True:
            continue
        elif verdict is False:
            unfeasible.append(constraint)
        else:
            feasible.append(constraint)

    return (
        _process_constraints(feasible, identifiers_mapping),
        _process_constraints(unfeasible, identifiers_mapping),
    )


def get_concrete_values(test_case, identifiers_mapping):
    """Concrete values are assignments ('name == value' in the input), so
    "==" is rewritten to "=" rather than kept as an equality test."""
    values = [replace_identifiers(value, identifiers_mapping) for value in test_case.get("concrete_values", [])]
    return [value.replace("==", "=") for value in values]


def get_nonzero_state_variables(data, test_number):
    """Names of the state variables whose concrete value is not 0 in the
    test case at position test_number of any function. Their storage slots
    are not zero at the beginning of the transaction, which determines the
    cost of the SSTOREs in the storage analysis (see -sto-nonzero)."""
    state_variables = set(data.get("stateVariables", []))
    nonzero = set()
    for function in data.get("functions", []):
        tests = function.get("test_cases", [])
        if not 0 <= test_number < len(tests):
            continue
        for name, value in _parse_concrete_assignments(tests[test_number]).items():
            if name in state_variables and value != 0:
                nonzero.add(name)
    return nonzero


def summarize_test_cases(data, st_vars=None):
    """Build a dict associating each function's identifier with its
    summarized info: params (renamed to l(calldataloadN) by position) and the
    unified clpq constraints for each of its test cases."""
    state_variables_fields = get_state_variables_fields(data, st_vars)
    result = {}
    for function in data.get("functions", []):
        identifier = _normalize_int_types(function["signature"])
        params = function.get("params", [])
        params_fields = get_params_fields(params)
        identifiers_mapping = {**state_variables_fields, **params_fields}
        function_summary = {
            "identifier": identifier,
            "params": [params_fields[param] for param in params],
            "test_cases": [],
        }
        for test_case in function.get("test_cases", []):
            constraints_clpq, constraints_clpq_unfeasible = partition_constraints(test_case, identifiers_mapping)
            function_summary["test_cases"].append({
                "id": test_case.get("id"),
                "kind": test_case.get("kind"),
                "concrete_values": get_concrete_values(test_case, identifiers_mapping),
                "constraints_clpq": constraints_clpq,
                "constraints_clpq_unfeasible": constraints_clpq_unfeasible,
            })
        result[identifier] = function_summary
    return result


if __name__ == "__main__":
    data = load_file(sys.argv[1])

    print("Function identifiers:", get_function_identifiers(data))
    print("State variables fields:", get_state_variables_fields(data))

    for identifier, function_summary in summarize_test_cases(data).items():
        print(identifier, function_summary)
