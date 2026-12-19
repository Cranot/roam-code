"""Guard known comparison/category and atlas identity regressions, not copy quality."""

from __future__ import annotations

import re

import pytest

from tests._helpers.replay_tiers import OPEN, rendered
from tests._helpers.repo_root import repo_root

SITE = repo_root() / "templates/distribution/landing-page"


def _page(name: str) -> str:
    return (SITE / name).read_text(encoding="utf-8")


def test_comparison_does_not_require_exclusive_review_layers():
    html = _page("compare.html")
    assert "Roam covers two" not in html
    assert "A healthy setup runs all four" not in html
    assert "the bottom two" not in html
    assert "<code>2. Static</code>" not in html
    assert re.search(r"overlap", html, re.I)


def test_comparison_keeps_agent_access_and_category_clear():
    html = _page("compare.html")
    assert "cloud-ide" not in html.lower()
    assert "CLI fallback" not in html
    assert 'id="ide-agents"' in html  # Preserve inbound links.
    assert 'id="three-layers"' in html


def test_compare_opening_offers_free_setup_before_reference_material():
    from tests.test_homepage_contract import HomepageParser, normalized

    header = next(HomepageParser(_page("compare.html")).root.find("header"))
    actions = next(node for node in header.find("p") if "hero-ctas" in node.attrs.get("class", "").split())
    links = list(actions.find("a"))
    assert links[0].attrs["href"] == "/setup"
    assert "btn-primary" in links[0].attrs["class"].split()
    assert "free" in normalized(links[0].text()).lower()
    assert any(link.attrs.get("href") == "/setup#first-result" for link in links)
    assert 'id="first-result"' in _page("setup.html")
    assert "definition and references" in _page("setup.html")


def test_saved_field_exercise_distinguishes_the_public_test_from_the_counterexample():
    from tests.test_homepage_contract import HomepageParser, normalized

    page = HomepageParser(_page("compare.html"))
    exercise = next(node for node in page.root.find("section") if node.attrs.get("id") == "saved-field")
    public, proposed = exercise.find("article")
    pinned = "https://github.com/django-crm/django-crm/blob/f63fe8cf22bd818cea45427b48ef59da24206ff1/"
    assert pinned + "backend/leads/tests/test_custom_fields.py#L131-L149" in {
        link.attrs["href"] for link in public.find("a")
    }
    assert "did not run" in normalized(public.text())
    assert "our variation" in normalized(proposed.text()).lower()
    for card, initial, verdict in [(public, "S1", "Yes"), (proposed, "S2", "No")]:
        assert initial in next(card.find("h3")).text()
        assert "4 hours" in normalized(card.text()) and "S1" in normalized(card.text())
        answer = next(card.find("details"))
        assert "open" not in answer.attrs and normalized(next(answer.find("summary")).text())
        assert normalized(next(answer.find("p")).text()).startswith(verdict)
    for name in ("index.html", "pricing.html", "llms.txt"):
        assert "/compare#saved-field" in _page(name)


def test_stock_exercise_compares_both_requests_and_checks_the_actual_value():
    from tests.test_homepage_contract import HomepageParser, normalized

    page = HomepageParser(_page("compare.html"))
    assert any(a.attrs.get("href") == "#stock-check" for a in page.root.find("a"))
    assert "compare#stock-check" in _page("llms.txt")
    section = next(n for n in page.root.find("section") if n.attrs.get("id") == "stock-check")
    options = list(section.find("input"))
    assert [n.attrs["value"] for n in options] == ["3", "1", "0"]
    assert [n.attrs["value"] for n in options if "checked" in n.attrs] == ["3"]
    panels = [n for n in section.find("div") if "data-stock" in n.attrs]
    assert [n.attrs["data-stock"] for n in panels] == ["3", "1", "0"]
    for panel in panels:
        current = int(panel.attrs["data-stock"])
        assert [normalized(n.text()) for n in panel.find("dd")] == [
            "Writes 7" if current == sent else f"Keeps {current}" for sent in (0, 1)
        ]
    example = next(next(section.find("pre")).find("code")).text()
    scope = {}
    exec(compile(example, "stock-check", "exec"), scope)
    check = scope["check_request"]
    check({"expected": 3, "location": "B"}, 3, "B")
    for bad in (1, False, None, "0", 0.0):
        with pytest.raises(AssertionError):
            check({"expected": bad, "location": "A"}, 0, "A")
    with pytest.raises(AssertionError):
        check({"location": "A"}, 0, "A")
    with pytest.raises(AssertionError):
        check({"expected": 0, "location": "B"}, 0, "A")


def test_supplier_exercise_checks_both_locations_and_repeats_the_readback():
    from tests.test_homepage_contract import HomepageParser

    page = HomepageParser(_page("compare.html"))
    brief = next(n for n in page.root.find("details") if n.attrs.get("id") == "supplier-check")
    body = next(next(brief.find("pre")).find("code")).text()
    data = [line for line in body.splitlines() if "|" in line]
    assert len(data) == 7
    seen = set()
    for line in data[1:]:
        before, target, last, desired, decision, after = map(str.strip, line.split("|"))
        bins = dict(zip("AB", map(int, before.split(",")), strict=True))
        match = bins[target] == int(last)
        assert decision == ("Accept" if match else "Refuse")
        seen.add((target, int(last), bins[target], int(desired)))
        if match:
            bins[target] = int(desired)
        assert after == f"{bins['A']},{bins['B']}"
    assert len(seen) == 6
    assert {("A", 0, 1, 7), ("B", 5, 5, 9), ("B", 5, 6, 9), ("B", 0, 0, 0)} <= seen
    assert "next export" in body and "unknown" in body


def test_atlas_opening_identifies_custom_website_view():
    header = re.search(r'<header class="atlas-heading">(.*?)</header>', _page("explore.html"), re.S).group(1)
    assert "custom website view" in header
    assert "Roam’s own Python" in header
    assert "roam map" in header


def test_dated_comparison_and_existing_terms_remain_explicit():
    html = rendered("compare.html", OPEN)  # the paid tiers' terms, as served while they are open
    assert 'datetime="2026-06-12"' in html
    assert "not a current buying guide" in html
    assert 'id="methodology"' in html
    assert "https://www.coderabbit.ai/pricing" in html
    assert "$2,500" in html and "$6,000" in html
    assert "proposed $99-$1,499/mo" in html
    assert "within 60 days" in html
    assert "not available to subscribe to" in html


def test_historical_matrices_are_native_closed_disclosures_with_sources():
    html = _page("compare.html")
    disclosures = re.findall(r'<details class="historical-comparison">(.*?)</details>', html, re.S)
    assert len(disclosures) == 3
    for block in disclosures:
        assert re.search(r"<summary>Historical.*June 12, 2026</summary>", block)
    assert sum("<table" in block for block in disclosures) == 2
    assert "https://aider.chat/" in disclosures[-1]
    assert "v3.0 ships internal debugger" not in html
