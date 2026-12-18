import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "reports" / "local_ci"


def tally(expectations, rejected):
    positive = {k for k, v in expectations.items() if v}
    if not rejected <= expectations.keys():
        raise ValueError("Лишний сценарий")
    return {
        "detected": len(rejected & positive),
        "injected": len(positive),
        "missed": sorted(positive - rejected),
        "false_alarms": sorted(rejected - positive),
        "controls": len(expectations) - len(positive),
    }


def main():
    report = json.loads((OUT / "summary.json").read_text(encoding="utf-8"))
    rows = {r["case"]: r for r in report["results"]}
    if not all(r["matched"] for r in rows.values()):
        raise ValueError("Сначала исправьте невоспроизводимые сценарии")
    tables = ["01_data", "02_schema", "03_missing_id", "04_ugs", "05_flag"]
    costs = ["06_mock_limits", "07_mock_total", "08_mock_p95"]

    def details(key):
        lines = (OUT / rows[key]["log"]).read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines[2:]]

    def alarm(key, stages):
        return any(
            s["check"] in stages and s["status"] in ("error", "fail")
            for s in details(key)
        )

    def expected(keys):
        return {k: bool(rows[k]["expected_exit"]) for k in keys}

    observed = {}
    for name, stages in [
        ("structure", {"schema", "coverage"}),
        ("structure_and_quality", {"schema", "coverage", "quality"}),
    ]:
        observed[name] = tally(
            expected(tables), {k for k in tables if alarm(k, stages)}
        )
    over_sum = set()
    for k in costs:
        usage = next(x for x in details(k) if x["check"] == "usage")
        if usage["candidate"]["mode"] != "synthetic":
            raise ValueError("Недопустимый источник для контрольного примера")
        if usage["candidate"]["sum"] * 100 > usage["baseline"]["sum"] * 110:
            over_sum.add(k)
    observed["mock_sum_only"] = tally(expected(costs), over_sum)
    observed["mock_sum_and_p95"] = tally(
        expected(costs), {k for k in costs if alarm(k, {"budget"})}
    )
    result = {
        "scope": "local controlled faults; mock budgets only; no external validation",
        "signals": observed,
    }
    text = json.dumps(result, ensure_ascii=False, indent=2)
    (OUT / "gate_comparison.json").write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
