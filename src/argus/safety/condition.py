"""Reads a rule's condition, the text in must_hold, into a small tree of lists. It never runs the text.

    read_condition("ready_during >= minimum or ready_during >= ready_before", facts)
        -> ["or", [">=", "ready_during", "minimum"], [">=", "ready_during", "ready_before"]]

Python's own parser (ast) splits the text up. This file then accepts only fact names, whole numbers,
comparisons, and, or, not and brackets. Anything else is an error that says what is wrong.
solver/compiler.py turns the tree into a Z3 formula.
"""

import ast

from argus.safety.solver.facts import YES_NO

COMPARISONS = {ast.GtE: ">=", ast.Gt: ">", ast.LtE: "<=", ast.Lt: "<", ast.Eq: "==", ast.NotEq: "!="}


class ConditionError(ValueError):
    """The condition isn't written in the format M3 reads."""


def read_condition(text, facts):
    """The tree of one condition. `facts`: the names it may use. Raises ConditionError."""
    try:
        # The brackets let a condition go over several lines.
        parsed = ast.parse("(\n" + text + "\n)", mode="eval")
    except (SyntaxError, ValueError, MemoryError, RecursionError) as error:
        raise ConditionError("can't read the condition: " + str(error)) from error
    return yes_no_part(parsed.body, facts)


def yes_no_part(node, facts):
    """A part that is true or false: and, or, not, a comparison, or a yes/no fact."""
    if isinstance(node, ast.BoolOp):
        word = "or"
        if isinstance(node.op, ast.And):
            word = "and"
        tree = [word]
        for part in node.values:
            tree.append(yes_no_part(part, facts))
        return tree
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return ["not", yes_no_part(node.operand, facts)]
    if isinstance(node, ast.Compare):
        return comparison(node, facts)
    if isinstance(node, ast.Name):
        name = fact_name(node, facts)
        if name not in YES_NO:
            raise ConditionError(name + " is a number: compare it with something, e.g. " + name + " >= 1")
        return name
    raise ConditionError("not allowed: " + ast.unparse(node))


def comparison(node, facts):
    """a >= b, or a chain: 0 <= a <= 5 means 0 <= a and a <= 5."""
    left = number_part(node.left, facts)
    tree = ["and"]
    for i in range(len(node.ops)):
        if type(node.ops[i]) not in COMPARISONS:
            raise ConditionError("not allowed: " + ast.unparse(node))
        right = number_part(node.comparators[i], facts)
        if isinstance(left, int) and isinstance(right, int):
            raise ConditionError("compares two numbers and no fact: " + ast.unparse(node))
        tree.append([COMPARISONS[type(node.ops[i])], left, right])
        left = right
    if len(tree) == 2:
        return tree[1]
    return tree


def number_part(node, facts):
    """One side of a comparison: a whole number, or a fact that is a number."""
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if isinstance(node, ast.Name):
        name = fact_name(node, facts)
        if name in YES_NO:
            raise ConditionError(name + " is true or false: write " + name + " or not " + name)
        return name
    raise ConditionError("only a fact or a whole number can be compared, not " + ast.unparse(node))


def fact_name(node, facts):
    if node.id not in facts:
        raise ConditionError("unknown fact " + node.id + "; the facts here are " + ", ".join(facts))
    return node.id
