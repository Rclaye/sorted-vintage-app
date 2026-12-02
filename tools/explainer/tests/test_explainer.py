import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from explainer import cli, collect
from explainer.facts import build_prompt, down_intervals, facts
from explainer.redact import assert_clean, redact
from explainer.sources import Http, Lab, NotAllowedError
from tests.fake_lab import ORDER, OTHER, PLANTED, SECRET_VALUES, T0, FakeLab

S = 10**9
AS_OF = T0 + 900 * S


def gathered(fake: FakeLab):
    lab = Lab(Http(fake), "http://127.0.0.1:13100", "http://127.0.0.1:13200")
    return collect.gather(lab, ORDER, AS_OF)


def run_cli(fake: FakeLab, *args: str) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with (
        mock.patch("explainer.cli.Http", lambda: Http(fake)),
        redirect_stdout(out),
        redirect_stderr(err),
    ):
        code = cli.main(list(args))
    return code, out.getvalue(), err.getvalue()


class Redaction(unittest.TestCase):
    def test_each_planted_value_is_replaced(self):
        for kind, value in PLANTED.items():
            with self.subTest(kind):
                cleaned = redact(f"before {value} after")
                self.assertTrue(all(v not in cleaned for v in SECRET_VALUES), cleaned)
                self.assertIn("REDACTED", cleaned)

    def test_assert_clean_refuses_raw_secrets(self):
        with self.assertRaises(ValueError):
            assert_clean(f"x {PLANTED['webhook secret']} y")
        assert_clean(redact(f"x {PLANTED['webhook secret']} y"))

    def test_no_planted_secret_reaches_the_prompt(self):
        evidence, base = gathered(FakeLab())
        _, prompt = build_prompt(ORDER, evidence, base)
        for value in SECRET_VALUES:
            self.assertNotIn(value, prompt)
        self.assertNotIn(value, json.dumps(evidence))

    def test_no_planted_secret_reaches_saved_output(self):
        # The fake model even echoes a secret back; the saved file must still be clean.
        fake = FakeLab()
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(
                fake, "explain", ORDER, "--as-of", "2026-05-28T20:41:40", "--save", tmp
            )
            self.assertEqual(code, 0)
            saved = "".join(p.read_text() for p in Path(tmp).glob("*.json"))
        self.assertTrue(saved)
        for value in SECRET_VALUES:
            self.assertNotIn(value, saved)
            self.assertNotIn(value, fake.prompts[0])


class ReadOnly(unittest.TestCase):
    def test_only_loopback_reads_and_the_model_call(self):
        fake = FakeLab()
        code, _, _ = run_cli(fake, "explain", ORDER, "--as-of", "2026-05-28T20:41:40")
        self.assertEqual(code, 0)
        methods = {(m, url.split("?")[0]) for m, url, _ in fake.requests}
        writes = {(m, u) for m, u in methods if m != "GET"}
        self.assertEqual(writes, {("POST", "http://127.0.0.1:11434/api/chat")})
        self.assertTrue(all(u.startswith("http://127.0.0.1:") for _, u in methods))

    def test_anything_else_is_refused_before_a_connection(self):
        http = Http(lambda *a: self.fail("opened a connection"))
        refused = [
            ("POST", "http://127.0.0.1:13100/loki/api/v1/push"),
            ("DELETE", "http://127.0.0.1:13100/loki/api/v1/delete"),
            ("PUT", "http://127.0.0.1:11434/api/pull"),
            ("POST", "http://127.0.0.1:11434/api/pull"),
            ("GET", "https://api.example.com/v1/chat"),
            ("GET", "http://10.0.0.5:3100/loki/api/v1/query_range"),
        ]
        for method, url in refused:
            with self.subTest(f"{method} {url}"), self.assertRaises(NotAllowedError):
                Http.check(method, url)
        with self.assertRaises(NotAllowedError):
            http.post_json("http://127.0.0.1:13100/loki/api/v1/push", {}, timeout=1)

    def test_order_id_must_be_a_uuid(self):
        lab = Lab(Http(FakeLab()), "http://127.0.0.1:13100", "http://127.0.0.1:13200")
        with self.assertRaises(ValueError):
            collect.gather(lab, 'x"} |= "', AS_OF)


class Facts(unittest.TestCase):
    def test_gathered_evidence_and_facts(self):
        evidence, base = gathered(FakeLab())
        kinds = {e["id"][0] for e in evidence}
        self.assertEqual(kinds, {"L", "W", "D", "S", "T"})
        self.assertEqual(base["checkout_to_paid"]["median_s"], 2.0)
        self.assertEqual(base["paid_to_email"]["median_s"], 1.0)
        text = "\n".join(f["text"] for f in facts(evidence, base))
        self.assertIn("took 6 min 41 s", text)
        self.assertIn("from reconciliation", text)
        self.assertIn("app payments-dev (service payments) revision 1234567", text)
        self.assertIn("service payments had no running pod", text)
        warning = next(e for e in evidence if e["id"][0] == "W" and "settings" in e["text"])
        self.assertIn("seen_24h_before", warning)

    def _s(self, i, svc, pod, ts, text):
        return {
            "id": f"S{i}",
            "service": svc,
            "pod": pod,
            "ts": ts,
            "time": str(ts),
            "text": text,
        }

    def test_a_rolling_restart_is_not_an_outage(self):
        ev = [
            self._s(1, "orders", "new", 1, "message=Application startup complete."),
            self._s(2, "orders", "old", 2, "message=Shutting down"),
        ]
        self.assertEqual(down_intervals(ev), [])

    def test_a_stop_before_any_start_is_an_outage(self):
        ev = [
            self._s(1, "notifications", "old", 1, "message=Shutting down"),
            self._s(2, "notifications", "new", 5, "message=Application startup complete."),
        ]
        ((a, b, svc),) = down_intervals(ev)
        self.assertEqual((a["id"], b["id"], svc), ("S1", "S2", "notifications"))

    def test_a_webhook_payment_is_not_called_reconciliation(self):
        ev = [
            {
                "id": "L1",
                "service": "payments",
                "ts": 1,
                "time": "t",
                "text": "message=payment event applied event_id=evt_1 "
                "type=payment_intent.succeeded",
            }
        ]
        text = facts(ev, {})[1]["text"]
        self.assertIn("from a Stripe webhook", text)

    def test_unknown_order_is_a_clear_error(self):
        code, _, err = run_cli(FakeLab(), "explain", OTHER, "--as-of", "2026-05-28T20:41:40")
        self.assertEqual(code, 2)
        self.assertIn("no log lines", err)


class Cli(unittest.TestCase):
    def test_report_cites_evidence_and_records_the_run(self):
        code, out, _ = run_cli(FakeLab(), "explain", ORDER, "--as-of", "2026-05-28T20:41:40")
        self.assertEqual(code, 0)
        self.assertIn("Likely cause: webhook signature failure", out)
        self.assertIn("Evidence cited:", out)
        self.assertIn("qwen3.5:4b", out)
        self.assertIn("model memory 4.3 GB", out)

    def test_replay_from_a_saved_snapshot_needs_no_lab(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_cli(
                FakeLab(),
                "explain",
                ORDER,
                "--as-of",
                "2026-05-28T20:41:40",
                "--save",
                tmp,
            )
            snapshot = next(Path(tmp).glob("*.json"))
            fake = FakeLab()
            code, out, _ = run_cli(fake, "replay", str(snapshot), "--json")
        self.assertEqual(code, 0)
        self.assertEqual(
            {u.split("?")[0].rsplit("/", 2)[-1] for _, u, _ in fake.requests},
            {"chat", "ps"},
        )
        self.assertIn('"likely_cause"', out)

    def test_prompt_only_asks_nothing(self):
        fake = FakeLab()
        code, out, _ = run_cli(
            fake, "explain", ORDER, "--as-of", "2026-05-28T20:41:40", "--prompt-only"
        )
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith(f"Order {ORDER}."))
        self.assertFalse(fake.prompts)


if __name__ == "__main__":
    unittest.main()
