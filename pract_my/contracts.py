import csv
import hashlib
import json
import re
from collections import Counter
from math import ceil
from statistics import median

FLAGS = "IS_CORRUPT IS_FIRST_AID IS_HIGH_SCHOOL IS_IKT IS_OVZ IS_PED".split()
INPUT = ["program_id", "name", "place", *FLAGS]
PROGRAM = "program_id name ugs_code ugs_name alternatives evidence status".split()
CHECK = "program_id flag original expected evidence status".split()
USAGE = (
    "program_id model prompt_version settings mode status attempts retries "
    "input_tokens output_tokens total_tokens reasoning_tokens cached_tokens "
    "usage_source error"
).split()


class Rejected(Exception):
    def __init__(self, check, message):
        super().__init__(message)
        self.check = check
        self.code = {
            "schema": 2,
            "coverage": 2,
            "quality": 3,
            "budget": 4,
            "usage": 4,
            "setup": 5,
        }[check]


def require(ok, message, check="schema"):
    if not ok:
        raise Rejected(check, message)


def digest(value):
    canonical = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def read(path, columns, key=("program_id",)):
    """Отклоняет даже одинаковые дубликаты. Порядок и лишние поля допустимы."""
    result = {}
    with path.open(encoding="utf-8-sig", newline="") as src:
        reader = csv.DictReader(src, strict=True)
        headers = reader.fieldnames or []
        missing = sorted(set(columns) - set(headers))
        require(not missing, f"{path.name}: отсутствуют столбцы {missing}")
        require(len(headers) == len(set(headers)), f"{path.name}: повтор заголовка")
        for line, row in enumerate(reader, 2):
            require(
                None not in row and None not in row.values(),
                f"{path.name}:{line}: не совпадает число полей",
            )
            identity = tuple(row[k] for k in key)
            require(
                all(k.strip() and k.strip() == k for k in identity),
                f"{path.name}:{line}: пустой ключ или пробелы по краям",
            )
            k = identity[0] if len(identity) == 1 else identity
            require(
                k not in result, f"{path.name}:{line}: повтор ключа {k}", "coverage"
            )
            result[k] = row
    require(result, f"{path.name}: нет записей")
    return result


def same_keys(expected, observed, name):
    missing = set(expected) - set(observed)
    extra = set(observed) - set(expected)
    require(
        not (extra or missing),
        f"{name}: пропущено {len(missing)} {sorted(missing)[:3]}, "
        f"лишних {len(extra)} {sorted(extra)[:3]}",
        "coverage",
    )


def read_input(path):
    source = read(path, INPUT)
    for key, row in source.items():
        for flag in FLAGS:
            require(
                row[flag] in {"", "0", "1"},
                f"Вход: {key}/{flag} вне множества 0, 1, пусто",
            )
    return source


def read_catalog(path):
    rows = read(path, ["ugs_code", "ugs_name"], ("ugs_code",))
    for k, row in rows.items():
        require(
            re.fullmatch(r"[0-9]{2}\.00\.00", k) and row["ugs_name"].strip(),
            f"Справочник: некорректная запись {k}",
        )
    return {k: v["ugs_name"] for k, v in rows.items()}


def flag_status(original, expected):
    if not original or not expected:
        return "недостаточно данных"
    return "совпадает" if original == expected else "не совпадает"


def read_outputs(folder):
    return (
        read(folder / "programs.csv", PROGRAM),
        read(folder / "flag_checks.csv", CHECK, ("program_id", "flag")),
    )


def validate(source, programs, flags, catalog):
    same_keys(source, programs, "programs.csv")
    same_keys({(k, f) for k in source for f in FLAGS}, flags, "flag_checks.csv")
    for key, row in programs.items():
        require(source[key]["name"] == row["name"], f"{key}: изменено название")
        require(row["evidence"].strip(), f"{key}: нет обоснования УГС")
        code = row["ugs_code"]
        if code:
            require(
                code in catalog and row["ugs_name"] == catalog[code],
                f"{key}: нет пары код/название в справочнике ({code})",
            )
            require(row["status"] == "classified", f"{key}: код без classified")
        else:
            require(
                not row["ugs_name"] and row["status"] == "review",
                f"{key}: при отказе нужен пустой код, пустое название и review",
            )
        if row["alternatives"]:
            require(
                all(c.strip() in catalog for c in row["alternatives"].split(";")),
                f"{key}: неизвестный код среди альтернатив",
            )
    counts = Counter()
    for (key, flag), row in flags.items():
        before, after = row["original"], row["expected"]
        require(before == source[key][flag], f"{key}/{flag}: искажён исходный флаг")
        require(after in {"", "0", "1"}, f"{key}/{flag}: прогноз не 0, 1 или пусто")
        require(row["evidence"].strip(), f"{key}/{flag}: нет обоснования")
        require(
            row["status"] == flag_status(before, after),
            f"{key}/{flag}: статус не согласуется со значениями",
        )
        counts[row["status"]] += 1
    return {
        "programs": len(programs),
        "flag_checks": len(flags),
        "classified": sum(bool(r["ugs_code"]) for r in programs.values()),
        "flag_statuses": dict(sorted(counts.items())),
    }


def consensus(a, b, catalog):
    """Неразрешённые поля не входят в знаменатель. Непредсказанные входят."""
    same_keys(a, b, "Разметка A/B")
    labels = {}
    for key in sorted(a):
        stable = {}
        for field in ["ugs_code", *FLAGS]:
            x, y = a[key][field], b[key][field]
            allowed = catalog if field == "ugs_code" else {"1", "0"}
            require(
                all(v in ("?", "") or v in allowed for v in (x, y)),
                f"{key}/{field}: неизвестная метка",
                "setup",
            )
            if x == y and x in allowed:
                stable[field] = x
        labels[key] = stable
    return labels


def scores(labels, programs, flags):
    counts = {
        name: {"hits": 0, "n": 0, "answered": 0} for name in ["ugs", "flags", *FLAGS]
    }
    for key, expected in labels.items():
        for field, gold in expected.items():
            if field == "ugs_code":
                pred = programs[key]["ugs_code"]
                groups = ["ugs"]
            else:
                pred = flags[key, field]["expected"]
                groups = ["flags", field]
            for group in groups:
                metric = counts[group]
                metric["n"] += 1
                metric["hits"] += int(pred == gold)
                metric["answered"] += int(bool(pred))
    for metric in counts.values():
        n = metric["n"]
        metric["accuracy_all"] = round(metric["hits"] / n, 6) if n else None
        metric["coverage"] = round(metric["answered"] / n, 6) if n else None
    return counts


def check_quality(baseline, candidate):
    failures = []
    for group in ["ugs", "flags", *FLAGS]:
        base, now = baseline[group], candidate[group]
        require(base["n"] == now["n"], f"{group}: изменился знаменатель", "setup")
        for metric in ("hits", "answered"):
            if now[metric] < base[metric]:
                failures.append(
                    f"{group}/{metric}: {now[metric]}/{now['n']} "
                    f"вместо {base[metric]}/{base['n']}"
                )
    require(not failures, "Падение качества: " + "; ".join(failures), "quality")


def number(row, field):
    value = row[field]
    require(
        re.fullmatch("[0-9]+", value),
        f"{row['program_id']}: нет целого неотрицательного {field}",
        "usage",
    )
    return int(value)


def usage_metrics(rows, expected_ids, *, fixture=False):
    """Один агрегат на программу, без повторного сложения retries, cache, reasoning."""
    same_keys(expected_ids, rows, "token_usage.csv")
    mode, origin = ("synthetic", "fixture") if fixture else ("live", "provider")
    versions = {(r["model"], r["prompt_version"], r["settings"]) for r in rows.values()}
    require(
        len(versions) == 1 and all(next(iter(versions))),
        "В usage нужна одна версия модели, промпта и настроек",
        "usage",
    )
    totals = []
    for key, row in rows.items():
        require(
            row["mode"] == mode
            and row["usage_source"] == origin
            and row["status"] == "ok",
            f"{key}: нет подтверждённого usage ({mode})",
            "usage",
        )
        inp, out, total = [
            number(row, f) for f in ("input_tokens", "output_tokens", "total_tokens")
        ]
        require(
            number(row, "attempts") == 1 + number(row, "retries"),
            f"{key}: неполное число попыток",
            "usage",
        )
        require(inp + out == total, f"{key}: неверная сумма токенов", "usage")
        for field, limit in [("cached_tokens", inp), ("reasoning_tokens", out)]:
            if row[field] != "":
                require(
                    number(row, field) <= limit, f"{key}: недопустимое {field}", "usage"
                )
        totals.append(total)
    n = len(totals)
    model, prompt, settings = next(iter(versions))
    return {
        "mode": mode,
        "model": model,
        "prompt": prompt,
        "settings_hash": digest(settings),
        "id_hash": digest(sorted(rows)),
        "n": n,
        "sum": sum(totals),
        "mean": round(sum(totals) / n, 5),
        "median": median(totals),
        "p95": sorted(totals)[ceil(0.95 * n) - 1],
    }


def check_cost(baseline, candidate):
    for field in ("mode", "n", "id_hash"):
        require(
            baseline[field] == candidate[field],
            f"Несопоставимый usage: {field}",
            "usage",
        )
    failures = []
    for field, percent in [("sum", 10), ("p95", 20)]:
        if candidate[field] * 100 > baseline[field] * (100 + percent):
            failures.append(
                f"{field}={candidate[field]}, эталон {baseline[field]}, допуск +{percent}%"
            )
    require(
        not failures, "Превышение бюджета токенов: " + "; ".join(failures), "budget"
    )
