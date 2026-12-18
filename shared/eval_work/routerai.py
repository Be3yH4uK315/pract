import argparse
from datetime import datetime, timezone
import fcntl
import getpass
import http.client
import os
import re
import sys
import time
import warnings
from metrics import (
    HERE,
    ANTON,
    FIXTURES,
    DATA,
    FLAGS,
    LOG,
    USAGE,
    baseline,
    catalog,
    consensus,
    csvout,
    digest,
    encode,
    index,
    jsonl,
    lines,
    require,
    rows,
    save,
    score_programs,
    score_triage,
    summarize,
    write,
)
from protocol import (
    ENDPOINTS,
    TASKS,
    MODEL,
    decode,
    prediction,
    request,
    sample,
    usage,
    validate_prediction,
)

RUNS = HERE / "runs"
EXTRA = ("api", "total_source", "started_at", "generation_id")
HOST = "routerai.ru"
TIMEOUT = 90
VERSION = 1
MAX_BYTES = 2 * 1024 * 1024
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def plan(task, api, model, cap):
    require(MODEL.fullmatch(model) and "/" in model, "Укажите ID вида vendor/model.")
    require(
        not ("typesafe/jev" in model.lower() and api != "decisions"),
        "Для Jev нужен --api decisions.",
    )
    require(
        (api == "decisions" and cap is None)
        or (api == "chat" and type(cap) is int and 1 <= cap <= 4096),
        "Для chat нужен --max-tokens 1…4096. Для decisions не задавайте --max-tokens.",
    )
    entries = sample(task)
    key, n = TASKS[task]
    if task == "programs":
        entries = {i: r for i, r in entries.items() if r["name"].strip()}
        require(len(entries) == n, "Число непустых названий должно быть равно 47.")
    groups = catalog() if task == "programs" else {}
    previews = []
    for i, row in entries.items():
        body = request(task, api, model, cap, row, groups)
        sha = digest(encode(body).encode())
        previews.append(
            {
                key: i,
                "endpoint": "https://" + HOST + ENDPOINTS[api],
                "request_sha256": sha,
                "body": body,
            }
        )
    settings = {"api": api, "timeout_seconds": TIMEOUT}
    if cap is not None:
        settings.update(max_tokens=cap, stream=False)
    metadata = {
        "task": task,
        "api": api,
        "model": model,
        "max_tokens": cap,
        "settings": encode(settings),
        "prompt_version": f"{task}-{api}-v{VERSION}",
        "sample_plan_sha256": digest(lines(previews).encode()),
    }
    return metadata, previews, entries, groups


def preview(folder, meta, selected, execute=False):
    """The preview is the consent boundary. A larger call budget first requires a new dry run."""
    manifest, target = folder / "manifest.json", folder / "preview.jsonl"
    content = lines(selected)
    if manifest.exists():
        frozen = decode(manifest.read_text())
        old_n = frozen.pop("max_calls")
        require(
            frozen == meta,
            "Изменились данные, параметры или модель. Нужен другой run-id.",
        )
        if execute:
            require(
                old_n == len(selected)
                and target.read_text(encoding="utf-8") == content,
                "Сначала создайте и проверьте сухой прогон с тем же лимитом и параметрами.",
            )
            return
        require(old_n <= len(selected), "Нельзя уменьшить лимит существующего прогона.")
    else:
        require(
            not execute,
            "Сначала запустите без --execute и --approve-sanitized и изучите preview.jsonl.",
        )
        require(
            not any(folder.iterdir()),
            "Папка непуста, но нет manifest.json. Используйте другой run-id.",
        )
    if meta["task"] == "programs":
        skipped = [
            {
                "program_id": i,
                "status": "skipped",
                "reason": "empty_name",
                "attempts": 0,
            }
            for i, r in sample("programs").items()
            if not r["name"].strip()
        ]
        csvout(
            folder / "skipped.csv",
            skipped,
            ["program_id", "status", "reason", "attempts", *USAGE],
        )
    write(target, content)
    save(manifest, {**meta, "max_calls": len(selected)})


def read_key():
    key = os.environ.get("ROUTERAI_API_KEY")
    if not key:
        require(
            sys.stdin.isatty(), "Нужен интерактивный терминал либо ROUTERAI_API_KEY."
        )
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key = getpass.getpass("Ключ RouterAI (ввод скрыт): ")
    require(
        bool(key) and key.isascii() and all(32 < ord(c) < 127 for c in key),
        "Пустой или недопустимый ключ.",
    )
    return key


def post(api, body, key):
    """A single TLS request to a fixed host. No forwarding, redirects, tools or retries."""
    connection = http.client.HTTPSConnection(HOST, timeout=TIMEOUT)
    try:
        connection.request(
            "POST",
            ENDPOINTS[api],
            body=encode(body).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + key,
            },
        )
        response = connection.getresponse()
        payload = response.read(MAX_BYTES + 1)
        require(len(payload) <= MAX_BYTES, "Ответ слишком велик.")
        return response.status, payload
    finally:
        connection.close()


def entries_for(folder):
    path = folder / "attempts.jsonl"
    return jsonl(path) if path.exists() else []


def event(run, meta, item):
    field = TASKS[meta["task"]][0]
    return {
        field: item[field],
        "model": meta["model"],
        "api": meta["api"],
        "prompt_version": meta["prompt_version"],
        "settings": meta["settings"],
        "request_sha256": item["request_sha256"],
        "run_id": run,
        "mode": "live",
        "status": "uncertain",
        "attempts": 1,
        "retries": 0,
        "error": "interrupted_or_unknown",
        "started_at": now(),
        "duration_ms": None,
        "response_model": "",
        "generation_id": "",
        **usage(None),
    }


def extract(e, task, row, raw, groups):
    e.update(usage(raw.get("usage")))
    for target, source in [("response_model", "model"), ("generation_id", "id")]:
        value = raw.get(source)
        if isinstance(value, str) and MODEL.fullmatch(value):
            e[target] = value
    e["prediction"] = prediction(task, e["api"], row, raw, groups)
    e.update(
        status="ok",
        error="" if e["usage_source"] == "provider" else "usage_" + e["usage_source"],
    )


def collect(folder, meta, selected, data, groups, transport):
    """Only invoked after explicit consent. Persist before sending, so interruptions never trigger a retry."""
    key = TASKS[meta["task"]][0]
    path = folder / "attempts.jsonl"
    events = entries_for(folder)
    seen = index(events, key)
    require(
        set(seen) <= {x[key] for x in selected},
        "Журнал не соответствует разрешённой выборке.",
    )
    hashes = {
        (x[key], x["request_sha256"])
        for p in folder.parent.glob("*/attempts.jsonl")
        for x in jsonl(p)
        if key in x and p.parent != folder
    }
    for item in selected:
        i = item[key]
        if i in seen:
            require(
                seen[i]["request_sha256"] == item["request_sha256"],
                "Изменился хеш запроса.",
            )
            continue
        require(
            (i, item["request_sha256"]) not in hashes,
            f"Запрос для {i} уже отмечен в другом прогоне. Продолжите исходный run-id.",
        )
        e = event(folder.name, meta, item)
        events.append(e)
        write(path, lines(events))
        start = time.monotonic()
        try:
            code, payload = transport(meta["api"], item["body"])
        except (OSError, http.client.HTTPException, ValueError):
            e.update(error="transport_or_unreadable_response")
        else:
            if code != 200:
                e.update(status="http_error", error=f"http_{int(code)}")
                try:
                    e.update(usage(decode(payload).get("usage")))
                except (ValueError, AttributeError, TypeError, RecursionError):
                    pass
            else:
                try:
                    extract(e, meta["task"], data[i], decode(payload), groups)
                except (
                    KeyError,
                    TypeError,
                    ValueError,
                    IndexError,
                    AttributeError,
                    RecursionError,
                ):
                    e.update(status="invalid", error="response_schema")
        finally:
            e["duration_ms"] = round((time.monotonic() - start) * 1000)
            write(path, lines(events))
        print(i, e["status"], e["usage_source"], flush=True)
        if e["status"] != "ok" or e["usage_source"] != "provider":
            print(
                "Остановлено после ошибки или неполного usage. Проверьте историю RouterAI."
            )
            break
    return events


def validated(folder, meta, selected, data, groups, events):
    key, _ = TASKS[meta["task"]]
    known = index(events, key)
    ids = [r[key] for r in selected]
    require(set(known) <= set(ids), "Посторонняя запись в журнале.")
    ledger, predicted = [], {}
    for item in selected:
        i = item[key]
        if i not in known:
            row = event(folder.name, meta, item)
            row.update(
                status="not_run",
                mode="not_run",
                attempts=0,
                started_at="",
                error="",
                usage_source="",
            )
        else:
            row = known[i].copy()
            require(
                set(row) - {"prediction"} == {key, *LOG, *EXTRA},
                "Отличается схема журнала.",
            )
            require(
                row["run_id"] == folder.name
                and row["request_sha256"] == item["request_sha256"]
                and all(
                    row[k] == meta[k]
                    for k in ("model", "api", "prompt_version", "settings")
                )
                and row["mode"] == "live"
                and row["attempts"] == 1
                and row["retries"] == 0
                and row["status"] in {"ok", "uncertain", "invalid", "http_error"},
                "Несовместимый журнал или параметры запуска.",
            )
            require(
                all(
                    row[k] is None or (type(row[k]) is int and row[k] >= 0)
                    for k in (*USAGE, "duration_ms")
                ),
                "Некорректные счётчики.",
            )
            require(
                row["usage_source"]
                in {"provider", "partial", "missing", "inconsistent"},
                "Неизвестный источник usage.",
            )
            if row["usage_source"] == "provider":
                require(
                    None not in [row[k] for k in USAGE[:3]]
                    and usage(row)["usage_source"] == "provider"
                    and row["total_source"] in {"provider", "sum_input_output"},
                    "Неполный usage.",
                )
            if row["status"] == "ok":
                v = row.pop("prediction")
                validate_prediction(meta["task"], data[i], v, groups)
                predicted[i] = v
            else:
                require("prediction" not in row, "Прогноз без успешного запроса.")
        ledger.append(row)
    return ids, ledger, predicted


def assess(folder, meta, selected, data, groups, events, imported=False):
    task = meta["task"]
    key, _ = TASKS[task]
    ids, ledger, pred = validated(folder, meta, selected, data, groups, events)
    if task == "programs":
        ref, base = consensus(), baseline(ANTON)
        scoring = score_programs
        reference = (
            "Согласованные непустые метки A/B по каждому полю, не экспертный эталон"
        )
        source = {r[key]: r for r in rows(DATA / "records.csv") if r[key] in pred}
        checks = []
        for i, v in pred.items():
            for flag in FLAGS:
                before, after = source[i][flag], v[flag]
                status = (
                    "unobserved"
                    if before == ""
                    else "abstain"
                    if after == ""
                    else "match"
                    if before == after
                    else "mismatch"
                )
                checks.append(
                    {
                        key: i,
                        "flag": flag,
                        "original": before,
                        "predicted": after,
                        "status": status,
                    }
                )
        csvout(
            folder / "source_check.csv",
            checks,
            [key, "flag", "original", "predicted", "status"],
        )
    else:
        ref = index(jsonl(FIXTURES / "triage_labels.jsonl"), key)
        base = index(jsonl(FIXTURES.parent / "reports/triage/history.jsonl"), key)
        scoring = score_triage
        reference = "Синтетические CI-сценарии: совпадение пяти полей, не оценка реальной команды"
    result = scoring(ids, pred, ref)
    base_result = scoring(ids, base, ref)
    snapshots = sorted({r["response_model"] for r in ledger if r["response_model"]})
    mode = "live" if events else "not_run"
    comparison = [
        summarize("rules", "offline", len(ids), [], base_result),
        summarize(meta["model"], mode, len(ids), ledger, result if events else None),
    ]
    summary = {
        **result,
        "run_id": folder.name,
        "task": task,
        "mode": mode,
        "reference": reference,
        "reference_sha256": digest(encode({i: ref[i] for i in ids}).encode()),
        "response_models": snapshots,
        "mixed_snapshots": len(snapshots) > 1,
        "plan_sha256": meta["sample_plan_sha256"],
        "basis": "import" if imported else "journal",
        "baseline_same_subset": base_result,
    }
    attempted_ids = [r[key] for r in ledger if r["attempts"]]
    summary.update(
        complete_plan=len(attempted_ids) == len(ids),
        attempted_n=len(attempted_ids),
        not_run_n=len(ids) - len(attempted_ids),
        all_measured=comparison[1]["successful_measured"] == len(ids),
        attempted_subset={
            "model": scoring(attempted_ids, pred, ref),
            "rules": scoring(attempted_ids, base, ref),
        }
        if attempted_ids
        else None,
        sample_n=len(sample(task)),
        eligible_n=len(data),
        skipped_empty_name=1 if task == "programs" else 0,
        totals_by_sum=sum(r["total_source"] == "sum_input_output" for r in ledger),
        totals_by_provider=sum(r["total_source"] == "provider" for r in ledger),
    )
    if len(snapshots) > 1:
        summary["by_snapshot"] = {}
        for snapshot in snapshots:
            subset = [r for r in ledger if r["response_model"] == snapshot]
            subset_ids = [r[key] for r in subset]
            q = scoring(subset_ids, pred, ref)
            summary["by_snapshot"][snapshot] = {
                "model": q,
                "rules": scoring(subset_ids, base, ref),
                "statistics": summarize(snapshot, "live", len(subset_ids), subset, q),
            }
    if not events:
        summary = {
            k: v
            for k, v in summary.items()
            if k not in result or k in ("n", "missing_responses", "valid_responses")
        }
    save(folder / "quality.json", summary)
    csvout(folder / "model_comparison.csv", comparison, comparison[0].keys())
    if not imported:
        write(
            folder / "predictions.jsonl",
            lines([{key: i, **v} for i, v in pred.items()]),
        )
        csvout(folder / "token_usage.csv", ledger, [key, *LOG, *EXTRA])
    print(
        folder,
        f"валидных ответов: {len(pred)}/{len(ids)}; полных замеров: "
        f"{comparison[1]['successful_measured']}; режим: {mode}",
    )


def from_files(folder):
    """Offline reconstruction from only the two exported tables. Does not populate a paid run."""
    ledger = list(rows(folder / "token_usage.csv"))
    require(
        ledger and len(ledger[0]) == len(LOG) + len(EXTRA) + 1,
        "Неполный token_usage.csv.",
    )
    key = "program_id" if "program_id" in ledger[0] else "case_id"
    task = "programs" if key == "program_id" else "triage"
    predictions = index(jsonl(folder / "predictions.jsonl"), key)
    first = ledger[0]
    meta, previews, data, groups = plan(
        task, first["api"], first["model"], decode(first["settings"]).get("max_tokens")
    )
    selected = previews[: len(ledger)]
    require(
        [x[key] for x in ledger] == [x[key] for x in selected],
        "Изменены ID или их порядок.",
    )
    events = []
    for r, item in zip(ledger, selected):
        require(r["run_id"] == folder.name, "Имя папки должно совпадать с run-id.")
        require(
            r["request_sha256"] == item["request_sha256"]
            and all(
                r[k] == meta[k] for k in ("model", "settings", "api", "prompt_version")
            ),
            "Изменены хеш запроса или настройки.",
        )
        if r["status"] == "not_run":
            require(
                r["attempts"] == "0"
                and r["retries"] == "0"
                and r["mode"] == "not_run"
                and not any(r[k] for k in USAGE),
                "Ложное отсутствие замера.",
            )
            continue
        for field in ("attempts", "retries", "duration_ms", *USAGE):
            r[field] = int(r[field]) if r[field] else None
        if r[key] in predictions:
            v = predictions.pop(r[key])
            del v[key]
            r["prediction"] = v
        events.append(r)
    require(not predictions, "Прогноз без записи в token_usage.csv.")
    assess(folder, meta, selected, data, groups, events, imported=True)


def process(args):
    if args.report or args.from_files:
        require(
            not any(
                [
                    args.execute,
                    args.approve_sanitized,
                    args.run_id,
                    args.model,
                    args.task,
                    args.max_tokens is not None,
                    args.max_calls is not None,
                    args.api,
                ]
            ),
            "Отчёт запускается отдельно от замера.",
        )
        run = args.report or args.from_files
        require(ID.fullmatch(run), "Неверный ID.")
        if args.from_files:
            return from_files(HERE / "imports" / run)
        folder = RUNS / run
        m = decode((folder / "manifest.json").read_text())
        meta, previews, data, groups = plan(
            m["task"], m["api"], m["model"], m["max_tokens"]
        )
        selected = previews[: m["max_calls"]]
        preview(folder, meta, selected, execute=True)
        return assess(folder, meta, selected, data, groups, entries_for(folder))

    require(
        args.execute == args.approve_sanitized, "Для отправки нужны оба подтверждения."
    )
    require(
        args.run_id
        and ID.fullmatch(args.run_id)
        and args.task
        and args.model
        and args.max_calls is not None,
        "Укажите --task, --model, --run-id (латиница, цифры, ._-), --max-calls.",
    )
    require(
        1 <= args.max_calls <= TASKS[args.task][1],
        "Лимит вне диапазона выбранного набора.",
    )
    api = args.api or "chat"
    meta, previews, data, groups = plan(args.task, api, args.model, args.max_tokens)
    selected, folder = previews[: args.max_calls], RUNS / args.run_id
    folder.mkdir(exist_ok=True)
    preview(folder, meta, selected, args.execute)
    if not args.execute:
        print(
            f"Сухой прогон: {len(selected)} записей. Сеть и ключ не использованы.\n{folder / 'preview.jsonl'}"
        )
        return
    secret = None

    def send(api, body):
        nonlocal secret
        return post(api, body, secret)

    # Read only after confirming the approved preview; no key needed when the run is exhausted.
    if len(entries_for(folder)) < len(selected):
        secret = read_key()
    events = collect(folder, meta, selected, data, groups, send)
    assess(folder, meta, selected, data, groups, events)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("--task", choices=TASKS)
    p.add_argument(
        "--api", choices=ENDPOINTS, help="chat по умолчанию; для Jev: decisions"
    )
    p.add_argument("--model")
    p.add_argument("--run-id")
    p.add_argument(
        "--max-calls", type=int, help="Всего в этом прогоне, включая предыдущие попытки"
    )
    p.add_argument(
        "--max-tokens", type=int, help="Предел ответа в chat, для decisions не задаётся"
    )
    p.add_argument(
        "--execute", action="store_true", help="Отправить запросы (только вручную)"
    )
    p.add_argument(
        "--approve-sanitized",
        action="store_true",
        help="Подтвердить просмотр preview.jsonl",
    )
    report = p.add_mutually_exclusive_group()
    report.add_argument(
        "--report", metavar="ID", help="Офлайн-пересчёт по журналу runs/ID"
    )
    report.add_argument(
        "--from-files", metavar="ID", help="Офлайн-импорт двух файлов из imports/ID"
    )
    args = p.parse_args(argv)
    try:
        os.umask(0o077)
        RUNS.mkdir(exist_ok=True)
        with (RUNS / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            process(args)
    except BlockingIOError:
        p.error("Уже работает другой экземпляр.")
    except (
        OSError,
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        EOFError,
        getpass.GetPassWarning,
    ) as exc:
        p.error(
            str(exc)
            if type(exc) is ValueError
            else f"{type(exc).__name__}: проверьте файлы и параметры."
        )


if __name__ == "__main__":
    main()
