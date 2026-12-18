from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import contracts as c
from ci_check import live_panel, live_metadata
from score_triage import evaluate, score_duplicates
from triage import FIX, HERE, batch, classify, load, queue


class DataTests(unittest.TestCase):
    def setUp(self):
        self.cat = {"01.00.00": "Группа"}
        self.raw = {"A": dict(name="Курс", **{f: "0" for f in c.FLAGS})}
        self.prog = {
            "A": dict(
                name="Курс",
                ugs_code="",
                ugs_name="",
                alternatives="",
                evidence="нет данных",
                status="review",
            )
        }
        self.flags = {
            ("A", f): dict(
                original="0",
                expected="",
                evidence="нет данных",
                status="недостаточно данных",
            )
            for f in c.FLAGS
        }

    def validate(self):
        return c.validate(self.raw, self.prog, self.flags, self.cat)

    def test_unknown_is_not_false(self):
        self.assertEqual(self.validate()["flag_statuses"], {"недостаточно данных": 6})
        self.assertEqual(c.flag_status("0", "0"), "совпадает")
        self.assertEqual(c.flag_status("1", "0"), "не совпадает")
        self.assertEqual(c.flag_status("", "1"), "недостаточно данных")

    def test_all_pairs_required(self):
        self.flags.pop(("A", "IS_PED"))
        with self.assertRaises(c.Rejected) as e:
            self.validate()
        self.assertEqual(e.exception.check, "coverage")

    def test_original_preserved(self):
        self.flags["A", "IS_PED"]["original"] = "1"
        with self.assertRaises(c.Rejected):
            self.validate()

    def test_catalog_match(self):
        self.prog["A"].update(ugs_code="01.00.00", ugs_name="Нет", status="classified")
        with self.assertRaises(c.Rejected):
            self.validate()

    def test_duplicated_key(self):
        with tempfile.TemporaryDirectory(dir=HERE / "reports") as tmp:
            p = Path(tmp) / "table.csv"
            p.write_text("program_id\n1\n1\n", encoding="utf-8")
            with self.assertRaises(c.Rejected):
                c.read(p, ["program_id"])

    def test_blind_denominator(self):
        a = dict.fromkeys(["ugs_code", *c.FLAGS], "?")
        b = dict(a)
        a.update(ugs_code="01.00.00", IS_PED="1", IS_OVZ="1")
        b.update(ugs_code="01.00.00", IS_PED="0", IS_OVZ="1")
        labels = c.consensus({"A": a}, {"A": b}, self.cat)
        counts = c.scores(labels, self.prog, self.flags)
        self.assertEqual(counts["ugs"]["n"], 1)
        self.assertEqual(counts["ugs"]["answered"], 0)
        self.assertEqual(counts["flags"]["n"], 1)
        self.assertEqual(counts["IS_PED"]["accuracy_all"], None)

    def test_single_flag_can_reject(self):
        base = c.scores({"A": {"IS_PED": "1"}}, self.prog, self.flags)
        now = deepcopy(base)
        base["IS_PED"].update(hits=1, answered=1)
        with self.assertRaises(c.Rejected) as e:
            c.check_quality(base, now)
        self.assertEqual(e.exception.code, 3)


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(
            program_id="synthetic",
            model="fixture-only",
            settings="constant",
            prompt_version="synthetic",
            mode="synthetic",
            status="ok",
            attempts="2",
            retries="1",
            usage_source="fixture",
            input_tokens="83",
            output_tokens="17",
            total_tokens="100",
            cached_tokens="12",
            reasoning_tokens="8",
        )

    def measure(self, fixture=True):
        return c.usage_metrics({"synthetic": self.row}, ["synthetic"], fixture=fixture)

    def test_live_panel_excludes_blank(self):
        self.assertEqual(len(live_panel()), 47)
        self.assertNotIn("186165", live_panel())
        # Проверяем только служебные поля, без имитации измерений и файлов провайдера.
        stub = dict(
            mode="live",
            status="ok",
            usage_source="provider",
            run_id="metadata-test",
            api="decisions",
            prompt_version="programs-decisions-v1",
        )
        live_metadata({"i": stub})
        for kw in [
            dict(run_id=""),
            dict(api=""),
            dict(api="chat"),
            dict(prompt_version="triage-v1"),
        ]:
            with self.subTest(kw=kw), self.assertRaises(c.Rejected):
                live_metadata({"i": dict(stub, **kw)})

    def test_no_double_count(self):
        self.assertEqual(self.measure()["sum"], 100)

    def test_fixture_cannot_be_live(self):
        with self.assertRaises(c.Rejected):
            self.measure(False)

    def test_no_zero_imputation(self):
        self.row.update(total_tokens="")
        with self.assertRaises(c.Rejected):
            self.measure()

    def test_history_required(self):
        self.row.update(retries="2")
        with self.assertRaises(c.Rejected):
            self.measure()

    def test_invalid_breakdown(self):
        self.row.update(reasoning_tokens="18")
        with self.assertRaises(c.Rejected):
            self.measure()

    def test_equal_limit_and_over(self):
        b = self.measure()
        c.check_cost(b, dict(b, sum=110, p95=120))
        for kw in [dict(sum=111), dict(p95=121), dict(id_hash="another")]:
            with self.subTest(kw=kw), self.assertRaises(c.Rejected):
                c.check_cost(b, dict(b, **kw))


class TriageTests(unittest.TestCase):
    def setUp(self):
        self.cases = load(FIX / "triage.jsonl")
        self.labels = load(FIX / "triage_labels.jsonl")

    def test_specification(self):
        predictions = batch(self.cases)
        self.assertEqual(evaluate(self.labels, predictions)["exact"], 15)
        self.assertEqual(
            evaluate(self.labels, [classify(c, True) for c in self.cases])["exact"], 3
        )
        self.assertEqual(sum(r["abstain"] for r in predictions), 3)
        self.assertEqual(
            score_duplicates(self.labels, predictions),
            dict(true_pairs=1, spurious_pairs=0, missed_pairs=0),
        )
        self.assertEqual(len(queue(predictions)), 13)

    def test_idempotent(self):
        self.assertEqual(batch(self.cases, batch(self.cases)), [])

    def test_changed_id(self):
        previous = batch(self.cases)
        self.cases[0]["revision"] += "-new"
        with self.assertRaises(ValueError):
            batch(self.cases, previous)

    def test_dedup_project_and_cause(self):
        self.cases[2]["project"] = "other"
        self.assertTrue(all(not r["duplicate_of"] for r in batch(self.cases)))

    def test_ref_set_not_order(self):
        answer = dict(self.labels[12])
        answer["refs"] = list(reversed(answer["refs"]))
        self.assertEqual(evaluate(self.labels, [answer])["exact"], 1)

    def test_partial_predictions(self):
        pred = [{k: v for k, v in self.labels[0].items() if k != "duplicate_of"}]
        out = evaluate(self.labels, pred)
        self.assertEqual((out["n"], out["emitted"], out["exact"]), (15, 1, 1))
        with self.assertRaises(ValueError):
            evaluate(self.labels, pred + pred)

    def test_abstain_cannot_flip_gate(self):
        before = deepcopy(self.cases)
        row = classify(self.cases[12])
        self.assertTrue(row["abstain"])
        self.assertEqual(self.cases, before)
        self.assertIn("fail", [x["status"] for x in self.cases[12]["checks"]])

    def test_untyped_input(self):
        self.cases[0]["checks"][0]["status"] = "cancelled"
        with self.assertRaises(ValueError):
            batch(self.cases)
