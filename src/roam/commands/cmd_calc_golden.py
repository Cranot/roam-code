"""``roam calc-golden`` — golden-master value oracle for calculations (L4).

Extract real historical ``(inputs -> expected outputs)`` cases from data that
co-stores both (legacy DBF tables, CSV, JSONL), audit which rounding rule best
explains each bucket (reverse-engineering the legacy calc from its own data,
including the residual cases NO rule explains — the multi-path tell), and check
a candidate implementation against the corpus **cent-exact** — via a named
rounding rule or any external runner (one process, JSONL on stdio).

This is characterization testing for money math: the corpus is the exogenous
deterministic oracle (no model calls, no judges). ``check`` exits 5 for a
mismatch, incomplete comparison, empty corpus or failed runner. An explicit
sample only checks the selected rows.

SARIF is deliberately NOT emitted: corpus extraction/audit/replay is an oracle
pipeline, not a per-violation static finding stream; results ride the JSON
envelope.

Usage::

    roam calc-golden extract INVO.DBF --inputs "net=NETVALUE,rate=VATCATEGOR" \\
        --expect "vat=VATAMOUNT" --bucket-by rate --out .roam/calc-golden/vat.jsonl
    roam calc-golden audit .roam/calc-golden/vat.jsonl --base net --rate rate \\
        --target vat --rate-map "1=24,2=13,3=6,4=17,5=9,7=0,8=0,0=0"
    roam calc-golden check .roam/calc-golden/vat.jsonl --rule half_up --base net \\
        --rate rate --target vat --rate-map "1=24,..."
    roam calc-golden check corpus.jsonl --runner "php artisan calc:replay"
"""

from __future__ import annotations

import re
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path

import click

from roam.capability import roam_capability
from roam.index.golden_calc import (
    RULE_SEMANTICS,
    RULES,
    GoldenCase,
    audit_corpus,
    check_with_rule,
    check_with_runner,
    extract_cases,
    iter_records,
    parse_derivations,
    parse_mapping,
    predict,
    read_corpus,
    resolve_rate,
    write_corpus,
)
from roam.output.formatter import json_envelope, to_json

_EXIT_GATE = 5


def _parse_rate_map(spec: str) -> dict[str, str] | None:
    if not spec.strip():
        return None
    out: dict[str, str] = {}
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise click.UsageError(f"--rate-map entry {part!r} must be CODE=PERCENT")
        code, pct = part.split("=", 1)
        out[code.strip()] = pct.strip()
    return out


def _parse_where(entries: tuple[str, ...]) -> dict[str, str] | None:
    if not entries:
        return None
    out: dict[str, str] = {}
    for e in entries:
        if "=" not in e:
            raise click.UsageError(f"--where entry {e!r} must be COLUMN=VALUE")
        col, val = e.split("=", 1)
        out[col.strip()] = val.strip()
    return out


@roam_capability(
    name="calc-golden",
    category="health",
    summary="Golden-master value oracle: extract (inputs->outputs) cases from historical data; audit rules; check cent-exact",
    inputs=("extract|audit|check", "source/corpus", "--inputs", "--expect", "--rule", "--runner"),
    outputs=("findings_envelope",),
    side_effect=True,
)
@click.group(name="calc-golden")
def calc_golden() -> None:
    """Golden-master calculation oracle: extract / audit / check."""


@calc_golden.command("extract")
@click.argument("source", type=click.Path(exists=True, dir_okay=False))
@click.option("--inputs", "inputs_spec", required=True, help="Input mapping: case_key=SOURCE_COLUMN,...")
@click.option("--expect", "expect_spec", required=True, help="Expected-output mapping: case_key=SOURCE_COLUMN,...")
@click.option(
    "--bucket-by",
    default="",
    help="Comma-list of input case_keys to bucket by. The pseudo-key @index:N buckets by "
    "record ordinal // N — an ERA proxy that reveals regime changes without a date column.",
)
@click.option(
    "--derive",
    "derive_spec",
    default="",
    help="Compute extra inputs, e.g. 'gross=net+vat' (two operands, +/- only, Decimal-exact). "
    "Derived-from-expect inputs are stripped from --runner payloads (they embed the answer).",
)
@click.option("--where", "where_entries", multiple=True, help="COLUMN=VALUE equality filter (repeatable).")
@click.option("--limit", type=int, default=0, help="Stop after N kept cases (0 = all).")
@click.option("--encoding", default="", help="Source text encoding (default: cp1253 for DBF, utf-8 otherwise).")
@click.option("--out", "out_path", required=True, type=click.Path(dir_okay=False), help="Corpus JSONL output path.")
@click.pass_context
def extract(ctx, source, inputs_spec, expect_spec, bucket_by, derive_spec, where_entries, limit, encoding, out_path):
    """Extract golden cases from SOURCE (.dbf / .csv / .jsonl) into a corpus."""
    json_mode = ctx.obj.get("json") if ctx.obj else False
    token_budget = ctx.obj.get("budget", 0) if ctx.obj else 0
    try:
        case_map = parse_mapping(inputs_spec)
        expect_map = parse_mapping(expect_spec)
        derivations = parse_derivations(derive_spec) if derive_spec.strip() else None
        needed = sorted(set(case_map.values()) | set(expect_map.values()) | set((_parse_where(where_entries) or {})))
        records = iter_records(source, encoding=encoding or None)
        # DBF: narrow decoding to the needed columns (2 GB tables) — the reader
        # validates the column names loudly.
        if Path(source).suffix.lower() == ".dbf":
            from roam.index.golden_calc import iter_dbf_records

            records = iter_dbf_records(source, columns=needed, encoding=encoding or "cp1253")
        cases, stats = extract_cases(
            records,
            case_map,
            expect_map,
            bucket_by=[b.strip() for b in bucket_by.split(",") if b.strip()],
            where=_parse_where(where_entries),
            limit=limit,
            derivations=derivations,
        )
    except (KeyError, ValueError) as exc:
        verdict = f"extract failed: {exc}"
        if json_mode:
            click.echo(to_json(json_envelope("calc-golden", summary={"verdict": verdict}, error="extract_failed")))
        else:
            click.echo(f"VERDICT: {verdict}")
        ctx.exit(2)
        return
    if stats.kept == 0 and stats.read > 0:
        # the suite's own liveness principle applied to its first stage: an
        # empty corpus from a non-empty source is a mapping/filter defect
        # (wrong column spelling, over-tight --where), never a silent success.
        verdict = (
            f"extract produced 0 cases from {stats.read} records "
            f"({stats.skipped_missing} skipped for missing mapped values) — check --inputs/--expect/--where spellings"
        )
        if json_mode:
            click.echo(to_json(json_envelope("calc-golden", summary={"verdict": verdict}, error="empty_corpus")))
        else:
            click.echo(f"VERDICT: {verdict}")
        ctx.exit(2)
        return
    try:
        write_corpus(cases, out_path)
    except OSError as exc:
        verdict = f"cannot write corpus to {out_path}: {exc}"
        if json_mode:
            click.echo(to_json(json_envelope("calc-golden", summary={"verdict": verdict}, error="write_failed")))
        else:
            click.echo(f"VERDICT: {verdict}")
        ctx.exit(2)
        return
    verdict = f"{stats.kept} cases extracted from {stats.read} records into {out_path} ({len(stats.buckets)} buckets)"
    facts = [
        f"Corpus contains {stats.kept} extracted records",
        f"{stats.read} records scanned",
        f"{stats.skipped_missing} records skipped (missing mapped values)",
        f"{len(stats.buckets)} distinct bucket keys",
    ]
    summary = {
        "verdict": verdict,
        "cases": stats.kept,
        "records_read": stats.read,
        "skipped_missing": stats.skipped_missing,
        "buckets": stats.buckets,
        "corpus": str(out_path),
    }
    if json_mode:
        click.echo(
            to_json(json_envelope("calc-golden", budget=token_budget, summary=summary, agent_contract={"facts": facts}))
        )
        return
    click.echo(f"VERDICT: {verdict}")
    for bucket, n in sorted(stats.buckets.items(), key=lambda kv: -kv[1])[:12]:
        click.echo(f"  {bucket}: {n}")


def _net_probe(
    domain: tuple[str, str, str],
    cases: list[GoldenCase],
    report: dict,
    base_key: str,
    rate_key: str,
    target_key: str,
    rate_map: dict[str, str] | None,
) -> dict:
    """Split exact-fit net rules in ascending cent order within the declared domain."""
    low, high, rate_input = domain
    rate_text = rate_map.get(rate_input.strip(), "") if rate_map is not None else rate_input
    # Bound coefficients so Decimal multiplication is exact at default precision.
    if not all(re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,2})?", s) for s in (low, high)) or not re.fullmatch(
        r"[0-9]{1,5}(?:\.[0-9]{1,8})?", rate_text
    ):
        raise click.UsageError(
            "probe domain needs nonnegative amounts (12 integer digits, 2 decimals max) "
            "and a rate or mapped percent (5 integer digits, 8 decimals max)"
        )
    first, last = int(Decimal(low) * 100), int(Decimal(high) * 100)
    if not first <= last < first + 10_000:
        raise click.UsageError("probe domain requires MIN <= MAX with at most 10,000 inclusive cent values")
    pct = Decimal(rate_text)
    probe = {
        "state": "unavailable",
        "min": low,
        "max": high,
        "rate_input": rate_input,
        "rate_pct": str(pct),
        "order": "ascending_inclusive_cents",
        "cases_supplied": len(cases),
        "tested": 0,
    }
    if len(report["buckets"]) != 1 or report["cases_evaluated"] != len(cases):
        return {**probe, "reason": "provide one nonempty bucket with all cases evaluated"}
    probe["bucket"] = report["buckets"][0]["bucket"]
    if base_key == rate_key or any(base_key in c.derived or rate_key in c.derived for c in cases):
        return {**probe, "reason": "provide distinct, independent base and rate inputs"}
    # Percentages are rounded for display. One missed case can still display 100%.
    rules = list(RULES)
    for case in cases:
        rate = resolve_rate(case, rate_key, rate_map)
        base = Decimal(str(case.inputs[base_key]))
        observed = Decimal(str(case.expect[target_key]))
        if rate is None or not all(v.is_finite() for v in (base, rate, observed)):
            return {**probe, "reason": "provide finite values for every observation"}
        rules = [r for r in rules if predict(r, base, rate) == observed]
        if not rules:
            break
    probe["rules"] = rules
    if len(rules) < 2:
        return {**probe, "state": "no_tie"}
    for cents in range(first, last + 1):
        net = Decimal(cents).scaleb(-2)
        predictions = {r: str(predict(r, net, pct)) for r in rules}
        probe["tested"] += 1
        if len(set(predictions.values())) > 1:
            return {
                **probe,
                "state": "proposed",
                "inputs": {base_key: str(net), rate_key: rate_input},
                "target": target_key,
                "predictions": predictions,
            }
    return {**probe, "state": "no_split"}


@calc_golden.command("audit")
@click.argument("corpus", type=click.Path(exists=True, dir_okay=False))
@click.option("--base", "base_key", required=True, help="Input case_key holding the net base (e.g. net).")
@click.option("--rate", "rate_key", required=True, help="Input case_key holding the rate (percent or code).")
@click.option("--target", "target_key", required=True, help="Expect case_key the rules must reproduce (e.g. vat).")
@click.option("--rate-map", "rate_map_spec", default="", help="CODE=PERCENT,... map when --rate is a code field.")
@click.option(
    "--gross",
    "gross_key",
    default="",
    help="Input case_key holding a tax-inclusive gross (e.g. from --derive gross=net+vat); "
    "enables the gross-inclusive second-path families (vat_from_gross / net_from_gross).",
)
@click.option(
    "--probe-net",
    nargs=3,
    metavar="MIN MAX RATE",
    help="For one net-only bucket, try valid nonnegative amounts in ascending cents, inclusive "
    "(10,000 maximum), at one fixed percentage or mapped code. Suggest the first disagreement among "
    "rules matching every observation. Supply only inputs valid for this bucket.",
)
@click.pass_context
def audit(ctx, corpus, base_key, rate_key, target_key, rate_map_spec, gross_key, probe_net):
    """Which calculation shape + rounding rule best explains each bucket? (+ residuals)."""
    json_mode = ctx.obj.get("json") if ctx.obj else False
    token_budget = ctx.obj.get("budget", 0) if ctx.obj else 0
    try:
        cases = read_corpus(corpus)
    except (ValueError, KeyError, TypeError) as exc:
        raise click.UsageError(f"malformed corpus {corpus}: {exc}") from exc
    role_keys = {"net": base_key}
    if gross_key:
        role_keys["gross"] = gross_key
    if probe_net and gross_key:
        raise click.UsageError("--probe-net supports net-only audits. Omit --gross for a net-only comparison.")
    rate_map = _parse_rate_map(rate_map_spec)
    report = audit_corpus(cases, base_key, rate_key, target_key, rate_map=rate_map, role_keys=role_keys)
    ev = report["cases_evaluated"]
    unex_net = report["unexplained_by_best_rule"]
    unex_best_fam = report["unexplained_by_best_family"]
    unex_union = report["unexplained_by_family_union"]
    # Two honest residual counters: best-single is the conservative headline
    # (one (family, mode) rule per bucket); the union is the loose bound the
    # residual examples are gated on (no rule at all matches).
    verdict = (
        f"{ev} cases across {len(report['buckets'])} buckets; "
        f"{unex_net} unexplained by the best net rule, {unex_best_fam} by the best family rule, "
        f"{unex_union} by NO family rule at all [{', '.join(report['families_fitted'])}]"
    )
    facts = [
        f"{ev} cases scanned",
        f"{unex_union} cases unmatched by any fitted rules",
        f"{len(report['buckets'])} distinct bucket keys",
    ]
    if probe_net:
        probe = _net_probe(probe_net, cases, report, base_key, rate_key, target_key, rate_map)
        report["net_probe"] = probe
        if probe["state"] == "unavailable":
            report["partial_success"] = True
            message = f"Net probe unavailable, {probe['reason']}"
        elif probe["state"] == "no_tie":
            message = f"{len(probe['rules'])} net rules fit every case. No tie to test"
        elif probe["state"] == "no_split":
            message = f"Tied net rules agree on all {probe['tested']} tested inputs in the probe domain"
        else:
            message = (
                f"Try {base_key}={probe['inputs'][base_key]} at {probe['rate_pct']}%. "
                f"Obtain an independent {target_key} value"
            )
        verdict += f". {message}"
        facts.insert(0, message)
    if json_mode:
        click.echo(
            to_json(
                json_envelope(
                    "calc-golden",
                    budget=token_budget,
                    summary={"verdict": verdict, "rule_semantics": RULE_SEMANTICS, **report},
                    agent_contract={"facts": facts},
                )
            )
        )
        return
    click.echo(f"VERDICT: {verdict}")
    if probe_net and probe["state"] == "proposed":
        click.echo("  Predictions only. " + ", ".join(f"{r}={v}" for r, v in probe["predictions"].items()))
    elif probe_net and probe["state"] == "no_split":
        click.echo("  Tied rules " + ", ".join(probe["rules"]))
    for b in report["buckets"]:
        click.echo(
            f"\n  bucket {b['bucket']}: {b['cases']} cases — best {b['best_family']} "
            f"({b['best_family_match_pct']}%), union of all rules {b['family_union_match_pct']}%"
        )
        for rule, pct in sorted(b["family_match_pct"].items(), key=lambda kv: -kv[1])[:6]:
            click.echo(f"    {rule:26s} {pct}%")
        for r in b["residual_examples"]:
            click.echo(
                f"    residual: base={r.get(base_key)} rate={r['rate_pct']}% expected={r['expected']} (net half_up gives {r['half_up_prediction']})"
            )


@calc_golden.command("check")
@click.argument("corpus", type=click.Path(exists=True, dir_okay=False))
@click.option(
    "--rule",
    type=click.Choice(sorted(RULES)),
    default=None,
    help="Oracle = this rounding rule. NOTE: half_up = ties AWAY FROM ZERO "
    "(calc-inventory label half_away_from_zero) — not JS Math.round's half-toward-+inf.",
)
@click.option("--base", "base_key", default="", help="(rule mode) input case_key for the base.")
@click.option("--rate", "rate_key", default="", help="(rule mode) input case_key for the rate.")
@click.option("--target", "target_key", default="", help="(rule mode) expect case_key to reproduce.")
@click.option("--rate-map", "rate_map_spec", default="", help="(rule mode) CODE=PERCENT,... map.")
@click.option("--runner", default="", help="Oracle = external command; JSONL cases on stdin, JSONL results on stdout.")
@click.option(
    "--tolerance",
    default="0.001",
    show_default=True,
    help="Max |delta| treated as equal. >=0.005 disables tie discrimination "
    "(an unrounded product is always within half a cent of the rounded value).",
)
@click.option(
    "--timeout",
    "runner_timeout",
    type=click.IntRange(min=1),
    default=600,
    show_default=True,
    help="(runner mode) seconds before the runner is killed.",
)
@click.option(
    "--sample", type=click.IntRange(min=0), default=0, help="Check at most N rows by stride (0 = full corpus)."
)
@click.pass_context
def check(ctx, corpus, rule, base_key, rate_key, target_key, rate_map_spec, runner, tolerance, runner_timeout, sample):
    """Compare selected rows within tolerance. Exit 5 on mismatch or incomplete evidence.

    Rule mode checks the named target. Runner mode checks every expected
    numeric field and requires a successful runner exit. A sample result
    applies only to the selected rows. Omit --sample to check the full corpus.
    """
    json_mode = ctx.obj.get("json") if ctx.obj else False
    token_budget = ctx.obj.get("budget", 0) if ctx.obj else 0
    if bool(rule) == bool(runner.strip()):
        raise click.UsageError("exactly one oracle required: --rule ... OR --runner ...")
    try:
        tol = Decimal(tolerance)
    except InvalidOperation as exc:
        raise click.UsageError(f"--tolerance {tolerance!r} is not a decimal number") from exc
    if not tol.is_finite() or tol < 0:
        raise click.UsageError("--tolerance must be finite and >= 0")
    try:
        cases = read_corpus(corpus)
    except (ValueError, KeyError, TypeError) as exc:
        raise click.UsageError(f"malformed corpus {corpus}: {exc}") from exc
    if any(
        not isinstance(c.inputs, dict)
        or not isinstance(c.expect, dict)
        or not isinstance(c.bucket, str)
        or type(c.id) is not int
        for c in cases
    ):
        raise click.UsageError("Each case needs an integer id, string bucket and inputs and expect objects.")
    corpus_total = len(cases)
    bucket_totals: Counter[str] = Counter()
    if sample and corpus_total > sample:
        bucket_totals = Counter(c.bucket for c in cases)
        stride = -(-corpus_total // sample)
        cases = cases[::stride]
    if rule:
        if not (base_key and rate_key and target_key):
            raise click.UsageError("--rule mode needs --base, --rate and --target")
        result = check_with_rule(
            cases, rule, base_key, rate_key, target_key, rate_map=_parse_rate_map(rate_map_spec), tolerance=tol
        )
        oracle = f"rule:{rule}"
    else:
        import shlex

        result = check_with_runner(cases, shlex.split(runner), tolerance=tol, timeout=runner_timeout)
        oracle = f"runner:{runner}"
    for name, count in bucket_totals.items():
        bucket = result.bucket(name)
        bucket["omitted"] = count - bucket["total"]
    omitted = corpus_total - result.total
    scope = f"sample {result.total} of {corpus_total}" if omitted else f"{corpus_total} selected"
    runner_failed = bool(result.runner_exit_code)
    incomplete = not result.total or result.replayed != result.total or runner_failed
    gate_failed = incomplete or result.failed > 0
    pass_pct = round(100.0 * result.passed / result.replayed, 2) if result.replayed else 0.0
    limits = []
    if not result.total:
        limits.append("empty corpus")
    if result.invalid:
        limits.append(f"{result.invalid} invalid")
    if result.missing:
        limits.append(f"{result.missing} unanswered")
    if runner_failed:
        limits.append(f"runner exit {result.runner_exit_code}")
    fields = f"target {target_key!r}" if rule else "all expected fields"
    compared = (
        f"{result.passed}/{result.replayed} compared cases within tolerance {tol}"
        if result.replayed
        else "no comparable cases"
    )
    verdict = f"{'GATE FAILED. ' if gate_failed else ''}{scope}, {fields}, {compared} vs {oracle}"
    if incomplete:
        verdict += ". Incomplete comparison (" + ", ".join(limits) + ")"
    facts = [
        verdict,
        f"{result.failed} mismatches found",
        f"Sampling excluded {omitted} corpus records",
    ]
    summary = {
        "verdict": verdict,
        "oracle": oracle,
        "total": result.total,
        "corpus_total": corpus_total,
        "sampled": bool(omitted),
        "omitted": omitted,
        "full_corpus_checked": not omitted and not incomplete,
        "partial_success": incomplete,
        "invalid": result.invalid,
        "tolerance": str(tol),
        **({"target": target_key} if rule else {"runner_exit_code": result.runner_exit_code}),
        "replayed": result.replayed,
        "passed": result.passed,
        "failed": result.failed,
        "missing": result.missing,
        "pass_pct": pass_pct,
        "gate_failed": gate_failed,
        "buckets": result.buckets,
        "rule_semantics": RULE_SEMANTICS,
    }
    if json_mode:
        click.echo(
            to_json(
                json_envelope(
                    "calc-golden",
                    budget=token_budget,
                    summary=summary,
                    failures=result.failures,
                    agent_contract={"facts": facts},
                )
            )
        )
        ctx.exit(_EXIT_GATE if gate_failed else 0)
        return
    click.echo(f"VERDICT: {verdict}")
    for bucket, b in sorted(result.buckets.items()):
        details = ", ".join(f"{n} {field}" for field in ("invalid", "missing", "omitted") if (n := b[field]))
        flag = "  <- FAILURES" if b["failed"] else ""
        click.echo(f"  {bucket}: {b['passed']}/{b['replayed']} compared" + (f", {details}" if details else "") + flag)
    for f in result.failures[:10]:
        click.echo(f"  FAIL id={f['id']} bucket={f['bucket']} {f['deltas']}")
    ctx.exit(_EXIT_GATE if gate_failed else 0)
