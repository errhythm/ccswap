"""Smaller parameter tables for tests whose inputs don't interact."""
from itertools import cycle, islice


def each_value(*axes):
    """Rows that use every value of every axis at least once, instead of every
    combination: 13 keys and 4 spellings are 13 cases, not 52.

    Only for axes the code treats independently. Where a combination matters,
    list it, or pass the combinations that do as one axis of tuples.
    """
    axes = [list(axis) for axis in axes]
    return list(zip(*(islice(cycle(axis), max(map(len, axes))) for axis in axes)))
