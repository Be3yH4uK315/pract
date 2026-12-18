import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
FIX = HERE / "fixtures"

# Ключ — имя проверки в адаптере CI. Статус job не меняется.
RULES = {
    "schema": (
        "schema",
        "data",
        "Сверить столбцы и типы с контрактом, повторить проверку входа.",
    ),
    "coverage": (
        "coverage",
        "data",
        "Сопоставить отсутствующие и лишние ID после объединения таблиц.",
    ),
    "quality": (
        "quality",
        "ml",
        "Разобрать изменившиеся ответы на фиксированных примерах до обновления эталона.",
    ),
    "budget": (
        "budget",
        "ml",
        "Сопоставить длину запроса и повторы с эталоном. Не повышать лимит автоматически.",
    ),
    "usage": (
        "usage",
        "ml",
        "Проверить поля расхода по всем попыткам. Не заменять пропуски нулями.",
    ),
    "unit": (
        "tests",
        "developer",
        "Локально повторить упавший тест, сравнить результат с ожидаемым.",
    ),
    "compile": (
        "build",
        "developer",
        "Исправить первую синтаксическую ошибку и повторить сборку.",
    ),
    "setup": (
        "environment",
        "devops",
        "Проверить доступность раннера, интерпретатор и зависимости.",
    ),
}


def load(path):
    rows = [
        json.loads(x)
        for x in path.read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    ids = [row["case_id"] for row in rows]
    if len(set(ids)) != len(rows):
        raise ValueError(f"{path.name}: повтор case_id")
    return rows


def dump(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
        encoding="utf-8",
    )
    tmp.replace(path)


def validate(case):
    for field in ("case_id", "project", "branch", "revision"):
        if not isinstance(case.get(field), str) or not case[field].strip():
            raise ValueError(f"Нет или пусто: {field}")
    if not isinstance(case.get("checks"), list):
        raise ValueError("checks не является списком")
    refs = set()
    for c in case["checks"]:
        if not all(
            isinstance(c.get(k), str) for k in ("ref", "name", "status", "detail")
        ):
            raise ValueError("Нет полей проверки")
        if not c["ref"].strip() or c["ref"] in refs or not c["name"].strip():
            raise ValueError("Пустая/повторная ссылка или пустое имя проверки")
        refs.add(c["ref"])
        if c["status"] not in ("pass", "fail", "skip", "error"):
            raise ValueError("Неизвестный статус проверки")


def classify(case, naive=False):
    validate(case)
    checks = case["checks"]
    failed = [c for c in checks if c["status"] in ("fail", "error")]
    refs = [c["ref"] for c in failed]
    if checks and all(c["status"] == "pass" for c in checks):
        reason, severity, role, action = (
            "green",
            "none",
            "none",
            "Вмешательство не требуется.",
        )
    elif naive and failed:
        reason, role, action = RULES["unit"]
        severity = "blocking"
    elif (
        failed and len({c["name"] for c in failed}) == 1 and failed[0]["name"] in RULES
    ):
        reason, role, action = RULES[failed[0]["name"]]
        severity = "review" if reason == "usage" else "blocking"
    else:
        reason, severity, role = "unknown", "review", "reviewer"
        action = (
            "Не назначать исполнителя. Проверить полный журнал и порядок сбоев вручную."
        )
        refs = refs or [c["ref"] for c in checks if c["status"] == "skip"]
    return dict(
        case_id=case["case_id"],
        reason=reason,
        role=role,
        severity=severity,
        abstain=reason == "unknown",
        refs=refs,
        next_action=action,
    )


def signature(case, recommendation):
    """Не связывать зелёные и неразрешённые случаи. Не хранить исходный текст журнала."""
    if recommendation["reason"] in ("green", "unknown"):
        return None

    def clean(detail):
        text = re.sub(r"\b(?:line|строка)\s+\d+\b", "<line>", detail.casefold())
        text = re.sub(r"\b[0-9a-f]{8,40}\b", "<revision>", text)
        return " ".join(text.split())

    evidence = sorted(
        (c["name"], clean(c["detail"]))
        for c in case["checks"]
        if c["ref"] in recommendation["refs"]
    )
    data = [case["project"], recommendation["reason"], evidence]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()


def batch(cases, history=()):
    first, seen, out = {}, {}, []
    for r in history:
        seen[r["case_id"]] = r
        if r["signature"]:
            first.setdefault(r["signature"], r["case_id"])
    for case in cases:
        row = classify(case)
        identity = case["case_id"]
        fingerprint = hashlib.sha256(
            json.dumps(case, sort_keys=True).encode()
        ).hexdigest()
        if identity in seen:
            if seen[identity]["input_hash"] != fingerprint:
                raise ValueError(f"{identity}: повтор ID с другим содержимым")
            continue
        key = signature(case, row)
        row.update(
            project=case["project"],
            branch=case["branch"],
            revision=case["revision"],
            input_hash=fingerprint,
            signature=key,
            duplicate_of=first.get(key),
        )
        if key:
            first.setdefault(key, identity)
        seen[identity] = row
        out.append(row)
    return out


def queue(history):
    roots = {}
    for row in history:
        if row["reason"] == "green":
            continue
        key = row["duplicate_of"] or row["case_id"]
        if key not in roots:
            roots[key] = {
                k: row[k]
                for k in (
                    "case_id",
                    "project",
                    "role",
                    "severity",
                    "reason",
                    "next_action",
                )
            }
            roots[key]["events"] = []
        roots[key]["events"].append({"case_id": row["case_id"], "refs": row["refs"]})
    return list(roots.values())


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("input", type=Path)
    p.add_argument("--out", type=Path, default=HERE / "reports" / "inbox")
    a = p.parse_args()
    path = a.out / "history.jsonl"
    past = load(path) if path.exists() else []
    new = batch(load(a.input), past)
    history = past + new
    tasks = queue(history)
    dump(path, history)
    dump(a.out / "queue.jsonl", tasks)
    print(
        f"Новых: {len(new)}. В истории: {len(history)}. Карточек для разбора: {len(tasks)}."
    )
    print("Только рекомендации: статус сборки не менялся, ничего не отправлено.")


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, TypeError, ValueError) as e:
        sys.exit(f"Вход отклонён: {e}")
