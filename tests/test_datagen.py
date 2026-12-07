import random

import pytest

from lockdrill.datagen import make_generator, validate_profile
from lockdrill.errors import ConfigError


def values(spec, n=200, seed=1, keys=None):
    g = make_generator(spec, random.Random(seed), keys or {}, "t")
    return [g(i) for i in range(n)]


def test_deterministic():
    spec = {"gen": "name"}
    assert values(spec) == values(spec)
    assert values(spec) != values(spec, seed=2)


@pytest.mark.parametrize(
    "spec",
    [
        {"gen": "int", "min": 1, "max": 5},
        {"gen": "float", "min": 0, "max": 1},
        {"gen": "choice", "values": ["a", "b"], "weights": [1, 3]},
        {"gen": "bool", "p": 0.3},
        {"gen": "text", "words": [1, 3]},
        {"gen": "email"},
        {"gen": "uuid"},
        {"gen": "timestamp"},
        {"gen": "date"},
        {"gen": "sequence", "start": 10},
        {"gen": "const", "value": 7},
        {"gen": "pattern", "format": "X-{n}", "min": 1, "max": 9},
    ],
)
def test_generators_produce_values(spec):
    vs = values(spec, 50)
    assert len(vs) == 50 and all(v is not None for v in vs)


def test_null_fraction():
    vs = values({"gen": "int", "null_fraction": 0.5}, 2000)
    assert 800 < sum(v is None for v in vs) < 1200


def test_email_unique_and_reserved_domain():
    vs = values({"gen": "email"}, 1000)
    assert len(set(vs)) == 1000 and all(v.endswith("@example.test") for v in vs)
    with pytest.raises(ConfigError):
        values({"gen": "email", "domain": "gmail.com"})


def test_ref_needs_earlier_table():
    with pytest.raises(ConfigError):
        validate_profile({"tables": {"orders": {"rows": 1, "columns": {"c": {"gen": "ref", "table": "customers"}}}}})
    assert values({"gen": "ref", "table": "c"}, 20, keys={"c.id": [1, 2, 3]})


def test_bad_specs():
    for spec in ({"gen": "nope"}, {"gen": "int", "min": 5, "max": 1}, {"gen": "choice"}, {"x": 1}):
        with pytest.raises(ConfigError):
            values(spec)
