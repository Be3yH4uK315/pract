import csv
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from time import perf_counter

from ci_check import DATA, SHARED, HERE, panel
import contracts as c
from triage import batch, dump, queue

OUT = HERE / "reports" / "local_ci"
RESULTS = SHARED / "results"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prep_mutations(tmp):
    # Изменения вносятся только в одноразовые копии, ни одна метка не подменяется.
    malformed = tmp / "missing_header.csv"
    with (DATA / "records.csv").open(encoding="utf-8-sig", newline="") as src:
        head = next(csv.reader(src))
        head.remove("IS_OVZ")
        with malformed.open("w", encoding="utf-8", newline="") as target:
            csv.writer(target).writerow(head)
    _, labels = panel(c.read_catalog(DATA / "ugs.csv"))
    for name in ("ugs", "flag", "coverage"):
        folder = tmp / name
        folder.mkdir()
        target = "flag_checks.csv" if name == "flag" else "programs.csv"
        for file in ("flag_checks.csv", "programs.csv"):
            if file != target:
                shutil.copyfile(RESULTS / file, folder / file)
        changed = False
        with (
            (RESULTS / target).open(encoding="utf-8-sig", newline="") as source,
            (folder / target).open("w", encoding="utf-8", newline="") as dest,
        ):
            reader = csv.DictReader(source)
            writer = csv.DictWriter(dest, fieldnames=reader.fieldnames)
            writer.writeheader()
            for row in reader:
                if not changed:
                    label = labels.get(row["program_id"], {})
                    if name == "coverage":
                        changed = True
                        continue
                    if name == "ugs" and label.get("ugs_code") == row["ugs_code"]:
                        row.update(
                            ugs_code="",
                            ugs_name="",
                            evidence="Тестовый отказ",
                            status="review",
                        )
                        changed = True
                    if name == "flag" and label.get(row["flag"]) == row["expected"]:
                        row.update(
                            expected="",
                            evidence="Тестовый отказ",
                            status="недостаточно данных",
                        )
                        changed = True
                writer.writerow(row)
        if not changed:
            raise RuntimeError(f"Контрольный сбой {name} не был внесён")
    return malformed


def tokens(path, totals):
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=c.USAGE)
        writer.writeheader()
        for i, t in enumerate(totals, 1):
            writer.writerow(
                dict(
                    program_id=f"demo-{i:02}",
                    model="fixture-only",
                    settings="v1",
                    prompt_version="synthetic",
                    mode="synthetic",
                    status="ok",
                    attempts=1,
                    retries=0,
                    input_tokens=300,
                    output_tokens=t - 300,
                    total_tokens=t,
                    usage_source="fixture",
                )
            )


def execute(tmp, short, command, expected_code, expected_reason, *, stage=None):
    cmd = [sys.executable, "-B", *map(str, command)]
    start = perf_counter()
    proc = subprocess.run(
        cmd,
        cwd=HERE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        timeout=120,
    )
    seconds = round(perf_counter() - start, 4)
    log = OUT / (short + ".log")
    replace = lambda s: (
        s.replace(str(tmp), "<TMP>")
        .replace(str(HERE), "<CI>")
        .replace(str(SHARED), "<SHARED>")
    )
    safe_cmd = " ".join(["python3", *cmd[1:]])
    header = f"command: {replace(safe_cmd)}\nexit: {proc.returncode}\n"
    body = replace(proc.stdout)
    log.write_text(header + body, encoding="utf-8")
    checks = []
    if stage is None:
        for i, line in enumerate(body.splitlines(), 3):
            parsed = json.loads(line)
            # У gate без --usage нет настроенной проверки бюджета. Оставляем пометку в логе.
            if parsed["check"] == "budget" and parsed["status"] == "skip":
                continue
            checks.append(
                dict(
                    name=parsed["check"],
                    status=parsed["status"],
                    detail=parsed["detail"],
                    ref=f"{log.name}:{i}",
                )
            )
    else:
        errors = [
            (i, s)
            for i, s in enumerate(body.splitlines(), 3)
            if s.startswith(("AssertionError:", "SyntaxError:", "FAIL:", "ERROR:"))
        ]
        lines = body.rstrip().splitlines()
        i, detail = errors[0] if errors else (2 + len(lines), lines[-1])
        checks.append(
            dict(
                name=stage,
                status="fail" if proc.returncode else "pass",
                detail=detail,
                ref=f"{log.name}:{i}",
            )
        )
    raw_log = log.read_text(encoding="utf-8").splitlines()
    for check in checks:
        line = raw_log[int(check["ref"].rsplit(":", 1)[1]) - 1]
        detail = line if stage else json.loads(line)["detail"]
        if detail != check["detail"]:
            raise ValueError(f"{short}: неверная ссылка на доказательство")
    project = "tiny-cart" if stage else "team-courses"
    event = dict(
        case_id=short,
        project=project,
        branch="offline",
        revision="demo-" + short,
        checks=checks,
    )
    result = batch([event])[0]
    ok = proc.returncode == expected_code and result["reason"] == expected_reason
    report = dict(
        case=short,
        expected_exit=expected_code,
        actual_exit=proc.returncode,
        expected_reason=expected_reason,
        reason=result["reason"],
        role=result["role"],
        matched=ok,
        elapsed_s=seconds,
        log=log.name,
    )
    print(
        short,
        "exit",
        proc.returncode,
        result["reason"],
        "OK" if ok else "UNEXPECTED",
        flush=True,
    )
    return event, report


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    events, runs = [], []

    def add(*args, **kwargs):
        case, result = execute(tmp, *args, **kwargs)
        events.append(case)
        runs.append(result)

    with tempfile.TemporaryDirectory(prefix="cases-", dir=OUT) as scratch:
        tmp = Path(scratch)
        gate = ["ci_check.py"]
        add("01_data", gate, 0, "green")
        if not runs[-1]["matched"]:
            sys.exit(
                "Базовый вход отклонён. См. свежий 01_data.log. Остальные прогоны не обновлены."
            )
        malformed = prep_mutations(tmp)
        add("02_schema", gate + ["--records", malformed], 2, "schema")
        for key, sub, code, reason in [
            ("03_missing_id", "coverage", 2, "coverage"),
            ("04_ugs", "ugs", 3, "quality"),
            ("05_flag", "flag", 3, "quality"),
        ]:
            add(key, gate + ["--results", tmp / sub], code, reason)
        base, cand = tmp / "base.csv", tmp / "candidate.csv"
        tokens(base, [400] * 20)
        cost = gate + ["--synthetic-budget", base, cand]
        # Искусственные значения. Отдельно проверяем сумму, хвост и равенство пределам.
        # Ровно 8800 и 480 против 8000 и 400.
        tokens(cand, [420] * 4 + [440] * 14 + [480] * 2)
        add("06_mock_limits", cost, 0, "green")
        tokens(cand, [444] * 20)
        add("07_mock_total", cost, 4, "budget")
        tokens(cand, [400] * 18 + [700] * 2)
        add("08_mock_p95", cost, 4, "budget")
        pending = SHARED / "eval_work" / "results" / "token_usage.csv"
        add("09_unmeasured", gate + ["--usage", pending, pending], 4, "usage")
        cart = tmp / "tiny-cart"
        cart.mkdir()
        source = (HERE / "demo_repo" / "cart.py").read_text(encoding="utf-8")
        calculator = cart / "cart.py"
        calculator.write_text(source, encoding="utf-8")
        shutil.copyfile(HERE / "demo_repo" / "test_cart.py", cart / "test_cart.py")
        tests = ["-m", "unittest", "discover", "-s", cart, "-v"]
        add("10_cart_ok", tests, 0, "green", stage="unit")
        calculator.write_text(
            source.replace("100 - discount", "100 + discount"), encoding="utf-8"
        )
        add("11_cart_bad", tests, 1, "tests", stage="unit")
        calculator.write_text(
            source.replace("discount):", "discount)"), encoding="utf-8"
        )
        add(
            "12_cart_syntax",
            [
                "-c",
                "import pathlib,sys; p=pathlib.Path(sys.argv[1]); compile(p.read_bytes(),p.name,'exec')",
                calculator,
            ],
            1,
            "build",
            stage="compile",
        )
    history = batch(events)
    dump(OUT / "events.jsonl", events)
    dump(OUT / "history.jsonl", history)
    dump(OUT / "queue.jsonl", queue(history))
    ok = sum(r["matched"] for r in runs)
    summary = {
        "kind": "local_controlled_cases",
        "python": sys.version.split()[0],
        "provider_calls": 0,
        "cases": len(runs),
        "matched": ok,
        "results": runs,
        "queue_cards": len(queue(history)),
        "checksums": {
            p.name: digest(p)
            for p in (
                HERE / "ci_check.py",
                HERE / "contracts.py",
                HERE / "triage.py",
                HERE / "run_demo.py",
                HERE / "reference" / "baseline.json",
                HERE / "score_triage.py",
                HERE / "compare_gates.py",
                RESULTS / "programs.csv",
                RESULTS / "flag_checks.csv",
            )
        },
    }
    (OUT / "summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    if ok != len(runs):
        sys.exit(
            "Не все сценарии дали ожидаемые статусы. См. reports/local_ci/summary.json."
        )
    for name, args in [
        ("comparison", ["compare_gates.py"]),
        ("unit", ["-m", "unittest", "discover", "-s", "tests", "-v"]),
        ("scoring", ["score_triage.py"]),
    ]:
        cmd = [sys.executable, "-B", *args]
        proc = subprocess.run(
            cmd,
            cwd=HERE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=120,
            encoding="utf-8",
        )
        (OUT / (name + ".log")).write_text(
            f"exit: {proc.returncode}\n" + proc.stdout, encoding="utf-8"
        )
        if proc.returncode:
            sys.exit(f"Проверка {name} не пройдена: см. {name}.log")
    print(
        f"Ожидаемые результаты: {ok}/{len(runs)}. Тесты и оценка триажа выполнены. "
        "Расход модели не измерялся."
    )


if __name__ == "__main__":
    main()
