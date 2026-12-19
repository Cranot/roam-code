"""Tests for roam._signature_utils -- signature-string param parsing.

Covers parse_param_names across the behaviors documented in its docstring:
empty/None/unparseable handling, comma-splitting with bracket-depth
tracking, annotation/default stripping, ``*``/``**`` markers, and the
``_IGNORED_PARAM_NAMES`` receiver/placeholder filter, bare ``*``/``/``
separator dropping, string-aware defaults, Python lambda-header
shielding (without mistaking a JavaScript parameter named ``lambda``
for one), and Rust lifetime apostrophes.
"""

from __future__ import annotations

import pytest

from roam._signature_utils import _IGNORED_PARAM_NAMES, parse_param_names

# ---------------------------------------------------------------------------
# Empty / falsy / unparseable inputs -> []
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sig",
    [
        None,
        "",
        "no parentheses at all",
        "def foo()",  # empty arg list
        "foo(   )",  # whitespace-only arg list
    ],
)
def test_returns_empty_list_for_no_params(sig):
    assert parse_param_names(sig) == []


# ---------------------------------------------------------------------------
# Basic comma splitting
# ---------------------------------------------------------------------------


def test_simple_params():
    assert parse_param_names("def foo(a, b, c)") == ["a", "b", "c"]


def test_single_param():
    assert parse_param_names("foo(x)") == ["x"]


def test_default_values_are_stripped():
    assert parse_param_names("foo(a, b=1, c='x')") == ["a", "b", "c"]


def test_type_annotations_are_stripped():
    assert parse_param_names("foo(a: int, b: str)") == ["a", "b"]


def test_annotation_and_default_together():
    assert parse_param_names("foo(a: int = 5, b: str = 'z')") == ["a", "b"]


# ---------------------------------------------------------------------------
# Star markers: leading * / ** are removed, names preserved
# ---------------------------------------------------------------------------


def test_args_and_kwargs():
    assert parse_param_names("foo(*args, **kwargs)") == ["args", "kwargs"]


def test_double_star_only():
    assert parse_param_names("foo(**kwargs)") == ["kwargs"]


def test_mixed_positional_and_star():
    assert parse_param_names("foo(a, b, *rest, **opts)") == ["a", "b", "rest", "opts"]


def test_bare_star_keyword_only_marker_is_dropped():
    # ``*`` alone (PEP 3102 keyword-only separator) reduces to "" and is skipped.
    assert parse_param_names("foo(a, *, b)") == ["a", "b"]


# ---------------------------------------------------------------------------
# Bracket-depth tracking: commas inside [] {} () <> do not split params
# ---------------------------------------------------------------------------


def test_nested_generic_with_inner_commas_is_one_param():
    assert parse_param_names("foo(cb: Callable[[int, str], None])") == ["cb"]


def test_nested_generic_among_other_params():
    sig = "foo(a, cb: Callable[[int, str], None], b)"
    assert parse_param_names(sig) == ["a", "cb", "b"]


def test_dict_annotation_inner_comma():
    assert parse_param_names("foo(a: Dict[str, int], b: int)") == ["a", "b"]


def test_angle_bracket_generic():
    # ``<`` / ``>`` are tracked too (e.g. Java/C++-style generics).
    assert parse_param_names("foo(a: Map<int, str>, b)") == ["a", "b"]


def test_brace_default_inner_comma():
    assert parse_param_names("foo(a={'x': 1, 'y': 2}, b)") == ["a", "b"]


# ---------------------------------------------------------------------------
# _IGNORED_PARAM_NAMES filtering
# ---------------------------------------------------------------------------


def test_ignored_receiver_and_placeholder_names_filtered():
    assert parse_param_names("def m(self, cls, this, _, a)") == ["a"]


def test_all_ignored_yields_empty_list():
    assert parse_param_names("def m(self, _)") == []


def test_ignore_set_membership():
    assert _IGNORED_PARAM_NAMES == frozenset({"_", "self", "cls", "this"})


def test_ignore_filter_is_case_sensitive():
    # Only the exact lowercase tokens are ignored; ``Self`` is a real name.
    assert parse_param_names("foo(Self, Cls, a)") == ["Self", "Cls", "a"]


# ---------------------------------------------------------------------------
# Empty fragments between commas are skipped
# ---------------------------------------------------------------------------


def test_empty_fragment_between_commas_skipped():
    assert parse_param_names("foo(a, , b)") == ["a", "b"]


def test_trailing_comma():
    assert parse_param_names("foo(a, b,)") == ["a", "b"]


# ---------------------------------------------------------------------------
# Defaults / separators that used to corrupt the parameter list
# ---------------------------------------------------------------------------


def test_positional_only_slash_marker_is_dropped():
    # ``/`` (PEP 570) separates positional-only params; it is not itself
    # a parameter and must not leak through as a phantom name, exactly
    # like the bare ``*`` keyword-only marker above.
    assert parse_param_names("foo(a, /, b)") == ["a", "b"]
    assert parse_param_names("def fetch(url, /, timeout=30)") == ["url", "timeout"]


def test_tuple_default_does_not_hide_following_params():
    # Regression: the parameter list used to end at the first ``)``, so
    # ``opts=(1, 2)`` truncated the list and ``payload`` vanished.
    assert parse_param_names("def handler(user_input, opts=(1, 2), payload=None)") == [
        "user_input",
        "opts",
        "payload",
    ]


def test_call_default_does_not_hide_following_params():
    assert parse_param_names("def f(a=make(1, 2), b)") == ["a", "b"]


def test_comma_inside_string_default_invents_no_phantom_param():
    # Regression: ``name="a,b"`` used to yield a phantom parameter ``b"``.
    assert parse_param_names('def greet(name="a,b", greeting=None)') == ["name", "greeting"]
    assert parse_param_names("def f(a='x,y', b)") == ["a", "b"]


def test_paren_inside_string_default_does_not_truncate():
    assert parse_param_names('def f(a=")", b)') == ["a", "b"]


def test_comparison_and_shift_defaults_do_not_swallow_params():
    # ``<`` / ``>`` in a default expression are operators, not generics;
    # they must not unbalance the angle-depth tracking.
    assert parse_param_names("def f(a=1>0, b)") == ["a", "b"]
    assert parse_param_names("def f(a=1<2, b)") == ["a", "b"]
    assert parse_param_names("def f(a=x>>1, b)") == ["a", "b"]
    assert parse_param_names("def f(a=x<<1, b)") == ["a", "b"]


def test_rest_and_optional_markers_are_stripped():
    # TS/JS signatures as stored by the extractor: ``...rest`` and
    # ``a?: string`` name the parameters ``rest`` and ``a``.
    assert parse_param_names("function f(a?: string, ...rest: number[])") == ["a", "rest"]


def test_paren_in_default_is_depth_tracked_not_split():
    # The trailing ``)`` of the default lands inside depth>0, so the inner
    # comma does not split and only the name survives.
    assert parse_param_names("foo(a: Tuple[int, ...] = (1, 2))") == ["a"]


def test_only_first_paren_group_is_parsed():
    # The regex captures the first (...) group; later groups are ignored.
    assert parse_param_names("foo(a, b) -> Dict[str, int]") == ["a", "b"]


# ---------------------------------------------------------------------------
# Return-type / ordering contract
# ---------------------------------------------------------------------------


def test_order_is_preserved():
    assert parse_param_names("foo(z, m, a)") == ["z", "m", "a"]


def test_returns_plain_list():
    result = parse_param_names("foo(a, b)")
    assert isinstance(result, list)
    assert all(isinstance(n, str) for n in result)


def test_escaped_and_triple_quoted_string_defaults():
    assert parse_param_names(r'def f(a="x\"y,z", b)') == ["a", "b"]
    assert parse_param_names(r"def f(a='x\'y,z', b)") == ["a", "b"]
    assert parse_param_names('def f(a="""x,y""", b)') == ["a", "b"]
    assert parse_param_names("def f(a='''x,y''', b)") == ["a", "b"]


def test_nested_brackets_and_generic_annotations():
    assert parse_param_names("def f(a=(1, (2, 3)), b=[{1: 2}, (3,)], c)") == [
        "a",
        "b",
        "c",
    ]
    assert parse_param_names("def f(a: dict[str, int], b: dict[str, list[int]])") == [
        "a",
        "b",
    ]


def test_args_kwargs_and_lambda_default():
    assert parse_param_names("def f(a, *args, **kwargs)") == ["a", "args", "kwargs"]
    # Commas in the lambda's own parameter list are not outer separators.
    assert parse_param_names("def f(cb=lambda x, y=1: x + y, b=2)") == ["cb", "b"]
    assert parse_param_names("def f(cb=lambda: 1, b=2)") == ["cb", "b"]


def test_unterminated_string_default_does_not_hang_or_invent_params():
    assert parse_param_names('def f(a="unterminated, b)') == ["a"]
    assert parse_param_names("def f(a='unterminated, b)") == ["a"]


def test_lambda_as_plain_identifier_is_not_a_lambda_header():
    # JavaScript allows `lambda` as a parameter name / default value; it
    # must not open a Python lambda header and swallow the outer comma.
    assert parse_param_names("function f(lambda, payload)") == ["lambda", "payload"]
    assert parse_param_names("function f(x = lambda, payload = 2)") == ["x", "payload"]


def test_python_lambda_defaults_still_shield_their_commas():
    assert parse_param_names("def f(cb=lambda x, y: x + y, z=0)") == ["cb", "z"]
    assert parse_param_names("def f(cb=lambda *args, **kwargs: args, z=0)") == ["cb", "z"]


def test_rust_lifetime_apostrophe_is_not_a_string():
    assert parse_param_names("fn f(label: &'a str, count: usize)") == ["label", "count"]
    assert parse_param_names("fn f(label: &'static str, count: usize)") == [
        "label",
        "count",
    ]
    assert parse_param_names("fn f(label: &'_ str, count: usize)") == ["label", "count"]


def test_char_and_string_literals_stay_string_aware():
    assert parse_param_names("def f(sep=',', count=1)") == ["sep", "count"]
    assert parse_param_names("def f(ch='a', count=1)") == ["ch", "count"]
    assert parse_param_names("def f(text='a,b', count=1)") == ["text", "count"]
