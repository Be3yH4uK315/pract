import csv
import hashlib
import json
import math
import os
import statistics
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DATA = ROOT / "shared/data_work"
QA = ROOT / "shared/qa_work"
ANTON = ROOT / "shared/results"
FIXTURES = ROOT / "pract_my/fixtures"
FLAGS = ("IS_CORRUPT", "IS_FIRST_AID", "IS_HIGH_SCHOOL", "IS_IKT", "IS_OVZ", "IS_PED")
FIELDS = ("ugs_code", *FLAGS)
USAGE = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "reasoning_tokens",
    "cached_tokens",
)
LOG = (
    "model",
    "prompt_version",
    "settings",
    "mode",
    "status",
    "attempts",
    "retries",
    *USAGE,
    "usage_source",
    "error",
    "duration_ms",
    "response_model",
    "run_id",
    "request_sha256",
)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def encode(x):
    return json.dumps(
        x, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def digest(x):
    return hashlib.sha256(x).hexdigest()


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8", newline="") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    temp.replace(path)


def save(path, x):
    write(path, json.dumps(x, indent=2, ensure_ascii=False, allow_nan=False) + "\n")


def jsonl(path):
    return [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines() if s]


def lines(records):
    return "".join(encode(x) + "\n" for x in records)


def csvout(path, items, fields):
    import io

    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(items)
    write(path, buf.getvalue())


def rows(path):
    with path.open(encoding="utf-8-sig", newline="") as inp:
        yield from csv.DictReader(inp)


def index(records, key="program_id"):
    result = {}
    for r in records:
        i = r[key]
        require(i and i not in result, "Пустой или повторный ID.")
        result[i] = r
    return result


def ratio(a, b):
    return round(a / b, 6) if b else None


def catalog():
    return {
        i: row["ugs_name"]
        for i, row in index(rows(DATA / "ugs.csv"), "ugs_code").items()
    }


def consensus():
    sample = index(rows(DATA / "blind48.csv"))
    a = index(rows(DATA / "blind48_a.csv"))
    b = index(rows(QA / "annotations_b.csv"))
    require(
        sample.keys() == a.keys() == b.keys(), "У контрольной выборки и A/B разные ID."
    )
    allowed = set(catalog())
    ref = {}
    for i in sample:
        ref[i] = {}
        for k in FIELDS:
            pair = a[i][k], b[i][k]
            valid = allowed if k == "ugs_code" else {"0", "1"}
            require(
                all(v in valid | {"?", ""} for v in pair), f"Недопустимая метка: {k}"
            )
            ref[i][k] = pair[0] if pair[0] == pair[1] and pair[0] in valid else ""
    return ref


def baseline(directory=ANTON):
    programs = index(rows(directory / "programs.csv"))
    allowed = set(catalog()) | {""}
    expected = {}
    for i, entry in programs.items():
        require(entry["ugs_code"] in allowed, "Некорректный УГС в базовом методе.")
        expected[i] = {"ugs_code": entry["ugs_code"]}
    for row in rows(directory / "flag_checks.csv"):
        i, flag, value = row["program_id"], row["flag"], row["expected"]
        require(
            i in expected
            and flag in FLAGS
            and flag not in expected[i]
            and value in {"0", "1", ""},
            "Неизвестный ID, повторная пара или недопустимое значение в flag_checks.",
        )
        expected[i][flag] = value
    require(
        all(set(v) == set(FIELDS) for v in expected.values()),
        "Пропущенные пары программа × флаг.",
    )
    return expected


def score_programs(ids, pred, ref):
    """Unknown labels never count as negatives. Missing replies != deliberate abstentions."""
    require(set(ids) <= set(ref), "Нет разметки выбранных ID.")
    answered = [i for i in ids if i in pred]
    known = [i for i in ids if ref[i]["ugs_code"]]
    assigned = [i for i in answered if pred[i]["ugs_code"]]
    covered = [i for i in known if i in pred and pred[i]["ugs_code"]]
    hits = sum(pred[i]["ugs_code"] == ref[i]["ugs_code"] for i in covered)
    result = {
        "n": len(ids),
        "valid_responses": len(answered),
        "missing_responses": len(ids) - len(answered),
        "ugs_assigned": len(assigned),
        "ugs_abstentions": len(answered) - len(assigned),
        "ugs_coverage_all": ratio(len(assigned), len(ids)),
        "ugs_abstention_valid": ratio(len(answered) - len(assigned), len(answered)),
        "ugs_known": len(known),
        "ugs_known_assigned": len(covered),
        "ugs_matches": hits,
        "ugs_match_all_known": ratio(hits, len(known)),
        "ugs_match_assigned_known": ratio(hits, len(covered)),
        "flags": [],
    }
    for k in FLAGS:
        agreed = [i for i in ids if ref[i][k]]
        pairs = [(ref[i][k], pred[i][k]) for i in agreed if i in pred and pred[i][k]]
        tp, fp, tn, fn = (
            pairs.count(pair)
            for pair in [("1", "1"), ("0", "1"), ("0", "0"), ("1", "0")]
        )
        pos = sum(ref[i][k] == "1" for i in agreed)
        abstain = [i for i in agreed if i in pred and not pred[i][k]]
        result["flags"].append(
            {
                "flag": k,
                "known": len(agreed),
                "positive": pos,
                "negative": len(agreed) - pos,
                "assigned_known": len(pairs),
                "coverage": ratio(len(pairs), len(agreed)),
                "abstained_known": len(abstain),
                "abstained_positive": sum(ref[i][k] == "1" for i in abstain),
                "missing_known": sum(i not in pred for i in agreed),
                "tp": tp,
                "fp": fp,
                "tn": tn,
                "fn": fn,
                "precision_assigned": ratio(tp, tp + fp) if tn + fp else None,
                "recall_assigned": ratio(tp, tp + fn),
                "f1_assigned": ratio(2 * tp, 2 * tp + fp + fn) if tn + fp else None,
                "recall_all_positives": ratio(tp, pos),
                "f1_all_known": ratio(2 * tp, tp + fp + pos)
                if len(agreed) > pos
                else None,
                "specificity_assigned": ratio(tn, tn + fp),
            }
        )
    return result


def score_triage(ids, pred, ref):
    require(set(ids) <= set(ref), "Нет эталона для части сценариев.")
    answered = [i for i in ids if i in pred]
    keys = ("reason", "severity", "role", "abstain", "refs")

    def match(i, k):
        a, b = pred[i][k], ref[i][k]
        return set(a) == set(b) if k == "refs" else a == b

    hits = sum(all(match(i, k) for k in keys) for i in answered)
    return {
        "n": len(ids),
        "valid_responses": len(answered),
        "missing_responses": len(ids) - len(answered),
        "triage_exact": hits,
        "triage_exact_rate": ratio(hits, len(ids)),
        "triage_field_hits": {k: sum(match(i, k) for i in answered) for k in keys},
        "unjustified_decisions": sum(
            ref[i]["abstain"] and not pred[i]["abstain"] for i in answered
        ),
        "triage_abstention_valid": ratio(
            sum(pred[i]["abstain"] for i in answered), len(answered)
        ),
    }


def statistics_for(values):
    if not values:
        return None, None, None
    return (
        round(statistics.mean(values), 3),
        statistics.median(values),
        sorted(values)[math.ceil(0.95 * len(values)) - 1],
    )


def summarize(model, mode, n, ledger, quality=None):
    """Primary token statistics = fully metered, valid responses; all billed calls separate."""
    attempted = [e for e in ledger if e["attempts"]]
    ok = [e for e in attempted if e["status"] == "ok"]
    complete = [e for e in ok if e["usage_source"] == "provider"]
    metered = [e for e in attempted if e["usage_source"] == "provider"]
    result = {
        "model": model,
        "mode": mode,
        "n": n,
        "attempted": len(attempted),
        "successful": len(ok),
        "errors": len(attempted) - len(ok),
        "retries": sum(e["retries"] for e in ledger),
        "successful_measured": len(complete),
        "metered_attempts": len(metered),
        "sum_known_tokens_including_errors": sum(e["total_tokens"] for e in metered)
        if metered
        else None,
    }
    for metric in (*USAGE, "duration_ms"):
        values = [e[metric] for e in complete if e.get(metric) is not None]
        if metric == "duration_ms":
            values = [e[metric] for e in ok if e.get(metric) is not None]
        result[metric + "_n"] = len(values)
        for label, number in zip(("mean", "median", "p95"), statistics_for(values)):
            result[metric + "_" + label] = number
    for field in (
        "valid_responses",
        "missing_responses",
        "ugs_known",
        "ugs_assigned",
        "ugs_matches",
        "ugs_match_all_known",
        "ugs_match_assigned_known",
        "ugs_abstention_valid",
        "triage_exact",
        "triage_exact_rate",
        "triage_abstention_valid",
    ):
        result[field] = (quality or {}).get(field)
    return result
