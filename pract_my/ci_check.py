import argparse
import csv
import json
from pathlib import Path
import sys
import contracts as c

HERE = Path(__file__).resolve().parent
SHARED = HERE.parent / "shared"
DATA = SHARED / "data_work"
REFERENCE = HERE / "reference" / "baseline.json"
LABEL = ["program_id", "ugs_code", *c.FLAGS]


def emit(check, status, detail, **data):
    print(
        json.dumps(
            dict(check=check, status=status, detail=detail, **data), ensure_ascii=False
        )
    )


def panel(catalog):
    sample = c.read(DATA / "blind48.csv", ["program_id", "name", "place"])
    first = c.read(DATA / "blind48_a.csv", LABEL)
    second = c.read(SHARED / "qa_work" / "annotations_b.csv", LABEL)
    c.same_keys(sample, first, "Выборка / разметка")
    labels = c.consensus(first, second, catalog)
    c.require(len(sample) == 48, "Нужны все 48 контрольных программ", "setup")
    return sample, labels


def run_check(records, results, reference=REFERENCE, freeze=False):
    source = c.read_input(records)
    catalog = c.read_catalog(DATA / "ugs.csv")
    programs, flags = c.read_outputs(results)
    stats = c.validate(source, programs, flags, catalog)
    emit("schema", "pass", "Вход, справочник и результаты согласованы.", **stats)
    sample, labels = panel(catalog)
    c.require(
        all(
            key in source
            and all(row[name] == source[key][name] for name in ("name", "place"))
            for key, row in sample.items()
        ),
        "Контрольные входы изменились",
        "setup",
    )
    version = {
        "sample": c.digest(sample),
        "consensus": c.digest(labels),
        "catalog": c.digest(catalog),
        "source": c.digest({k: [r[col] for col in c.INPUT] for k, r in source.items()}),
    }
    quality = c.scores(labels, programs, flags)
    if freeze:
        with reference.open("x", encoding="utf-8") as out:
            json.dump(
                dict(version=version, stats=stats, quality=quality),
                out,
                ensure_ascii=False,
                indent=2,
            )
            out.write("\n")
        emit("setup", "pass", "Новый отдельный эталон записан.")
    else:
        baseline = json.loads(reference.read_text(encoding="utf-8"))
        c.require(
            version == baseline["version"],
            "Вход, справочник или выборка изменились; "
            "сравнение с прежним эталоном остановлено",
            "setup",
        )
        emit(
            "coverage", "pass", "Полные наборы PK и пар PK × флаг. Входы зафиксированы."
        )
        c.check_quality(baseline["quality"], quality)
    emit("quality", "pass", "Совпадения и число ответов не снизились.", metrics=quality)


def live_panel():
    sample = c.read(DATA / "blind48.csv", ["program_id", "name"])
    ids = {k for k, row in sample.items() if row["name"].strip()}
    c.require(len(sample) == 48 and len(ids) == 47, "Изменился план измерений", "setup")
    return ids


def live_metadata(data):
    c.require(
        all(
            r["mode"] == "live"
            and r["status"] == "ok"
            and r["usage_source"] == "provider"
            for r in data.values()
        ),
        "Нет полных измерений провайдера по всем записям. Пропуски не равны нулю.",
        "usage",
    )
    c.require(
        all(
            r.get("run_id", "").strip() and r.get("api") in {"chat", "decisions"}
            for r in data.values()
        ),
        "Нет ID прогона или протокола API",
        "usage",
    )
    c.require(
        all(
            r["prompt_version"].startswith(f"programs-{r['api']}-")
            for r in data.values()
        ),
        "Нужна версия запроса программ для указанного протокола",
        "usage",
    )
    for field in ("run_id", "response_model", "api"):
        c.require(
            len({r.get(field) for r in data.values()}) == 1,
            f"Неоднородный журнал: {field}",
            "usage",
        )


def check_tokens(paths, *, fixture=False):
    rows = [c.read(p, c.USAGE) for p in paths]
    ids = {f"demo-{i:02}" for i in range(1, 21)} if fixture else live_panel()
    if not fixture:
        for data in rows:
            live_metadata(data)
    base, now = [c.usage_metrics(data, ids, fixture=fixture) for data in rows]
    emit(
        "usage",
        "pass",
        "Синтетический тест, не измерение API."
        if fixture
        else "Загружены локальные журналы расходов. Вызовов API нет.",
        baseline=base,
        candidate=now,
    )
    c.check_cost(base, now)
    emit("budget", "pass", "Сумма и p95 в допустимом диапазоне.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records", type=Path, default=DATA / "records.csv")
    parser.add_argument("--results", type=Path, default=SHARED / "results")
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--freeze",
        action="store_true",
        help="Явно создать новый эталон, без перезаписи",
    )
    mode.add_argument(
        "--usage",
        nargs=2,
        type=Path,
        metavar=("BASELINE", "CANDIDATE"),
        help="Только офлайн-сравнение двух полных журналов программ (47 непустых названий)",
    )
    mode.add_argument(
        "--synthetic-budget",
        nargs=2,
        type=Path,
        metavar=("BASELINE", "CANDIDATE"),
        help="Отдельный тест на искусственных данных; не измерение API",
    )
    args = parser.parse_args()
    try:
        if args.usage or args.synthetic_budget:
            check_tokens(
                args.usage or args.synthetic_budget, fixture=bool(args.synthetic_budget)
            )
        else:
            run_check(args.records, args.results, args.reference, args.freeze)
            emit(
                "budget",
                "skip",
                "Реальные токены не проверялись. Для них требуется --usage.",
            )
        return 0
    except c.Rejected as err:
        emit(err.check, "fail", str(err))
        return err.code
    except (OSError, KeyError, TypeError, csv.Error, ValueError) as err:
        emit("setup", "error", f"Невозможно прочитать вход: {err}")
        return 5


if __name__ == "__main__":
    sys.exit(main())
