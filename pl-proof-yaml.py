"""PrairieLearn controller entry point for :mod:`pl_proof_yaml`."""

from pl_proof_yaml import grade, parse, prepare, render
from pl_proof_yaml import test as _test


def test(element_html, data):
    # PrairieLearn only discovers test hooks defined in the controller itself.
    _test(element_html, data)


__all__ = ["grade", "parse", "prepare", "render", "test"]
