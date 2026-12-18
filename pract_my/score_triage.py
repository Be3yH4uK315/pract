import argparse
import hashlib
import json
from pathlib import Path
from triage import HERE, FIX, load, classify, batch, dump, queue

FIELDS = ["reason", "role", "severity", "abstain", "refs"]


def evaluate(labels, predictions):
    gold = {r["case_id"]: r for r in labels}
    observed = {r["case_id"]: r for r in predictions}
    extras = observed.keys() - gold.keys()
    if extras or len(observed) != len(predictions):
        raise ValueError(f"Неизвестные/повторные ID: {sorted(extras)}")
    hits = dict.fromkeys(FIELDS, 0)
    wrong = {}
    unsafe = []
    for key, target in gold.items():
        p = observed.get(key)
        if p is None:
            wrong[key] = ["нет ответа"]
            continue
        valid = (
            type(p.get("abstain")) is bool
            and isinstance(p.get("refs"), list)
            and all(isinstance(x, str) for x in p["refs"])
            and len(set(p["refs"])) == len(p["refs"])
            and all(
                isinstance(p.get(f), str) and p[f].strip()
                for f in ("reason", "role", "severity")
            )
        )
        if not valid:
            wrong[key] = ["некорректная структура"]
            continue
        for field in FIELDS:
            ok = (
                set(p[field]) == set(target[field])
                if field == "refs"
                else p[field] == target[field]
            )
            hits[field] += int(ok)
            if not ok:
                wrong.setdefault(key, []).append(field)
        if target["abstain"] and not p["abstain"]:
            unsafe.append(key)
    return dict(
        n=len(gold),
        emitted=len(observed),
        exact=len(gold) - len(wrong),
        field_hits=hits,
        confident_on_ambiguous=unsafe,
        mismatches=wrong,
    )


def score_duplicates(labels, rows):
    def pairs(xs):
        return {(r["case_id"], r["duplicate_of"]) for r in xs if r["duplicate_of"]}

    gold, predicted = pairs(labels), pairs(rows)
    return {
        "true_pairs": len(gold & predicted),
        "spurious_pairs": len(predicted - gold),
        "missed_pairs": len(gold - predicted),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--predictions", type=Path, help="Ответы без эталона, JSONL. Никаких запросов."
    )
    p.add_argument("--out", type=Path, default=HERE / "reports" / "triage")
    a = p.parse_args()
    for line in (FIX / "SHA256SUMS").read_text().splitlines():
        checksum, name = line.split()
        if hashlib.sha256((HERE / name).read_bytes()).hexdigest() != checksum:
            raise ValueError(f"{name}: контрольный набор изменился")
    cases = load(FIX / "triage.jsonl")
    # Эталон читается после создания прогнозов.
    naive = [classify(c, naive=True) for c in cases]
    rules = batch(cases)
    labels = load(FIX / "triage_labels.jsonl")
    if {r["case_id"] for r in labels} != {r["case_id"] for r in cases}:
        raise ValueError("Несовпадение ID в наборе и эталоне")
    result = {
        "source": "synthetic",
        "naive": evaluate(labels, naive),
        "rules": evaluate(labels, rules),
        "duplicates": score_duplicates(labels, rules),
        "queue_cards": len(queue(rules)),
    }
    if a.predictions:
        result["imported"] = evaluate(labels, load(a.predictions))
    dump(a.out / "history.jsonl", rules)
    dump(a.out / "queue.jsonl", queue(rules))
    data = json.dumps(result, indent=2, ensure_ascii=False)
    (a.out / "metrics.json").write_text(data + "\n", encoding="utf-8")
    print(data)


if __name__ == "__main__":
    main()
