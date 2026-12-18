#!/usr/bin/env python3
import csv
import hashlib
import json
import math
import statistics
import sys
from collections import Counter
from copy import deepcopy
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import ci_check as ci
import contracts as c
import triage
from score_triage import evaluate

RES = HERE.parent / "shared" / "results"
LOCAL = HERE / "reports" / "local_ci"
PROG = RES / "p1_final_2026-12-13"
CI = RES / "ci1_final_2026-12-13"


def csv_rows(file):
    with file.open(encoding="utf-8-sig", newline="") as src:
        return list(csv.DictReader(src))


def read(file):
    return json.loads(file.read_text(encoding="utf-8"))


def digest(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def verified():
    """Проверка всех файлов по сохранённым контрольным суммам."""
    for folder in (PROG, CI):
        for line in (folder / "SHA256SUMS").read_text().splitlines():
            sha, name = line.split()
            assert digest(folder / name) == sha, name
    for line in (HERE / "fixtures" / "SHA256SUMS").read_text().splitlines():
        sha, name = line.split()
        assert digest(HERE / name) == sha, name
    summary = read(LOCAL / "summary.json")
    for name, sha in summary["checksums"].items():
        folder = RES if name.endswith(".csv") else HERE
        if name == "baseline.json":
            folder = HERE / "reference"
        assert digest(folder / name) == sha, name
    return summary["matched"]


def same_count():
    """Два искусственных изменения на основе зафиксированных ответов."""
    raw = c.read_input(ci.DATA / "records.csv")
    catalog = c.read_catalog(ci.DATA / "ugs.csv")
    sample, labels = ci.panel(catalog)
    programs, flags = c.read_outputs(RES)
    baseline = read(ci.REFERENCE)
    hashes = {
        "sample": c.digest(sample),
        "consensus": c.digest(labels),
        "catalog": c.digest(catalog),
        "source": c.digest({k: [r[col] for col in c.INPUT] for k, r in raw.items()}),
    }
    assert hashes == baseline["version"]
    before = c.scores(labels, programs, flags)
    assert before == baseline["quality"]
    a, b = "172107", "183144"
    assert labels[a]["ugs_code"] == labels[b]["ugs_code"] == "37.00.00"
    assert not programs[a]["ugs_code"] and programs[b]["ugs_code"] == "37.00.00"
    assert programs[a]["name"].replace("интелект", "интеллект") == programs[b]["name"]
    # Меняем решение для каждой программы в памяти, не подменяя её PK или название.
    trial = programs.copy()
    trial[a] = dict(
        programs[a],
        ugs_code="37.00.00",
        ugs_name=catalog["37.00.00"],
        status="classified",
        evidence="Условная поправка орфографии для испытания.",
    )
    trial[b] = dict(
        programs[b],
        ugs_code="",
        ugs_name="",
        status="review",
        evidence="Искусственный пропуск для испытания.",
    )
    stats = c.validate(raw, trial, flags, catalog)
    assert stats == baseline["stats"]
    after = c.scores(labels, trial, flags)
    c.check_quality(before, after)
    assert before == after
    changed = {
        k: [r["ugs_code"], trial[k]["ugs_code"]]
        for k, r in programs.items()
        if r["ugs_code"] != trial[k]["ugs_code"]
    }
    assert set(changed) == {a, b}
    count = {
        f: dict(Counter(r["status"] for (_, flag), r in flags.items() if flag == f))
        for f in c.FLAGS
    }
    return dict(
        flag_counts=count,
        ugs_before=before["ugs"],
        ugs_after=after["ugs"],
        changed_codes=changed,
        aggregate_check="pass",
    )


def budget():
    out = {}
    fixtures = {
        "06_mock_limits": [420] * 4 + [440] * 14 + [480] * 2,
        "07_mock_total": [444] * 20,
        "08_mock_p95": [400] * 18 + [700] * 2,
    }
    for case, values in fixtures.items():
        lines = (LOCAL / (case + ".log")).read_text(encoding="utf-8").splitlines()
        data = json.loads(lines[2])
        assert data["baseline"]["mode"] == "synthetic"
        assert data["candidate"]["sum"] == sum(values)
        assert data["candidate"]["p95"] == sorted(values)[18]
        out[case] = dict(
            tokens=values,
            sum=sum(values),
            p95=sorted(values)[18],
            verdict=json.loads(lines[3])["status"],
        )
    return out


def cases():
    cases = triage.load(triage.FIX / "triage.jsonl")
    labels = triage.load(triage.FIX / "triage_labels.jsonl")
    predicted = triage.load(CI / "predictions.jsonl")
    history = triage.batch(cases)
    assert len(history) == 15
    replay = triage.batch(cases, history)
    assert not replay
    altered = deepcopy(cases[0])
    altered["revision"] += "-new"
    try:
        triage.batch([altered], history)
    except ValueError as err:
        assert "повтор ID" in str(err)
    else:
        raise AssertionError("Тот же ID с другой версией должен быть отклонён")
    metrics = evaluate(labels, predicted)
    rules = evaluate(labels, history)
    simple = evaluate(labels, [triage.classify(r, naive=True) for r in cases])
    assert (simple["exact"], rules["exact"], metrics["exact"]) == (3, 15, 4)
    for r in csv_rows(CI / "case_comparison.csv"):
        key = r["case_id"]
        errors = set(filter(None, r["different_fields"].split(";")))
        assert errors == set(metrics["mismatches"].get(key, []))
    accepted = [
        r["case_id"]
        for r in predicted
        if r["reason"] not in ("unknown", "green") and not r["abstain"]
    ]
    return dict(
        naive=simple["exact"],
        rules=rules["exact"],
        jev=metrics,
        assigned_if_filtered=accepted,
        exact_without_abstain=len(labels)
        - sum(bool(set(e) - {"abstain"}) for e in metrics["mismatches"].values()),
        queue=len(triage.queue(history)),
        replay_new=len(replay),
        changed_revision_rejected=True,
    )


def usage():
    counts = {
        c["case_id"]: len(c["checks"]) for c in triage.load(triage.FIX / "triage.jsonl")
    }

    def stats(rr):
        def dist(key):
            values = sorted(int(r[key]) for r in rr)
            return dict(
                min=min(values),
                max=max(values),
                total=sum(values),
                median=statistics.median(values),
                mean=round(statistics.mean(values), 2),
                p95=values[math.ceil(0.95 * len(values)) - 1],
            )

        return dict(
            n=len(rr),
            **{
                k: dist(k)
                for k in (
                    "input_tokens",
                    "output_tokens",
                    "total_tokens",
                    "duration_ms",
                )
            },
        )

    data = {}
    for key, folder in (("ci1", CI), ("p1", PROG)):
        rr = csv_rows(folder / "token_usage.csv")
        assert len(rr) == (15 if key == "ci1" else 47)
        ok = [r for r in rr if r["usage_source"] == "provider" and r["status"] == "ok"]
        assert all(
            int(x["input_tokens"]) + int(x["output_tokens"]) == int(x["total_tokens"])
            for x in ok
        )
        data[key] = stats(ok)
        if key == "ci1":
            data["points"] = [
                dict(
                    id=r["case_id"],
                    checks=counts[r["case_id"]],
                    tokens=int(r["total_tokens"]),
                    ms=int(r["duration_ms"]),
                )
                for r in ok
            ]
            for i in [1, 2]:
                data["checks_" + str(i)] = stats(
                    [x for x in ok if counts[x["case_id"]] == i]
                )
        else:
            assert len(ok) == 45
            try:
                ci.check_tokens([folder / "token_usage.csv"] * 2)
            except c.Rejected as err:
                assert err.check == "usage" and err.code == 4
                data["p1_usage_exit"] = err.code
            else:
                raise AssertionError(
                    "Две незавершённые попытки нельзя принимать как измеренные"
                )
    return data


def paired():
    ref = [r for r in csv_rows(PROG / "paired_flags.csv") if r["agreed"] == "1"]
    missed = [r for r in ref if r["status"] != "ok"]
    counts = {}
    for f in c.FLAGS:
        rr = [r for r in ref if r["flag"] == f and r["status"] == "ok"]
        counts[f] = dict(
            n=len(rr),
            rules=sum(r["rule_vs_reference"] == "match" for r in rr),
            jev=sum(r["jev_vs_reference"] == "match" for r in rr),
            both=sum(
                r["rule_vs_reference"] == r["jev_vs_reference"] == "match" for r in rr
            ),
        )
    return dict(
        by_flag=counts,
        unavailable=len(missed),
        rules_on_unavailable=sum(r["rule_vs_reference"] == "match" for r in missed),
    )


if __name__ == "__main__":
    if not __debug__:
        sys.exit("Запустите Python без флага -O: для проверки нужны assert.")
    results = dict(
        matched_tests=verified(),
        example=same_count(),
        synthetic=budget(),
        ci=cases(),
        usage=usage(),
        paired=paired(),
    )
    print(json.dumps(results, ensure_ascii=False, indent=2))
