import contextlib
import io
import json
import os
import tempfile
import unittest
import urllib.error
from datetime import date
from pathlib import Path
from unittest import mock

from _load import BUILD, load, real_run_body, run_main

bp = load(BUILD / "build-profile.py", "build_profile")
es = load(BUILD / "extract-samples.py", "extract_samples")

FEATURES = {"avg_sentence_length": 10.0, "contractions": 0.5}

# The whole profile a default build writes, pinned on main (5ab48c9) before
# --source-type existed, with the generation date frozen at 2024-05-01.
# A default build must keep writing exactly this, plus the new
# meta.source_type field added with --source-type (the only allowed change).
GOLDEN_DEFAULT_PROFILE = {
    "meta": {
        "author": "Alex Rivera",
        "generated": "2024-05-01",
        "source_type": "email",
        "source": "email export, attachments ignored, reviewed samples",
        "sender_addresses": ["alex@example.com"],
        "api": {"url": "https://api.test", "version": "9.9.9"},
        "samples": {
            "voice_profile": ["c.md", "a.md", "d.md"],
            "fingerprint_and_baseline": 3,
        },
        "reference": {
            "description": "emails by other senders in the same mailbox",
            "count": 0,
        },
    },
    "voice_profile": {"feature_vector": dict(FEATURES), "summary": "s"},
    "comparison": {
        "usage": "POST /analyze/compare-profiles with profiles [author, candidate] and "
                 "options.baseline; set the author's feature_vector to author_feature_vector_mean",
        "baseline": {
            "mean": dict(FEATURES),
            "std": {k: 0.0 for k in FEATURES},
        },
        "author_feature_vector_mean": dict(FEATURES),
    },
    "fingerprint": {
        "distinctive_phrases": ["the hill route"],
        "first_person_patterns": [],
        "informality": 0.2,
        "corpus_document_count": 3,
    },
}


METERED = ("/analyze/voice-profile", "/analyze/fingerprint")


class FakeReply(io.BytesIO):
    """A urlopen reply: a body plus response headers."""

    def __init__(self, data: bytes, headers: dict):
        super().__init__(data)
        self.headers = headers


class FakeAPI:
    """Stands in for urllib.request.urlopen; records every request, no network.

    Like the API, each metered call costs 1 credit per text in "texts" and the
    reply carries the balance left in X-Credits-Remaining. credits=None sends
    no header (the balance is unknown); header= sends that value as is.
    """

    def __init__(self, fail_path=None, fail_code=402, fail_body=None, fail_headers=None,
                 fail_exc=None, credits=1000, header=None):
        self.requests = []
        self.credits = credits
        self.header = header
        self.fail_path = fail_path
        self.fail_code = fail_code
        self.fail_body = fail_body if fail_body is not None else b'{"detail": "out of credits"}'
        self.fail_headers = fail_headers or {}
        self.fail_exc = fail_exc

    def __call__(self, req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        path = url.split("https://api.test", 1)[1]
        body = json.loads(req.data) if not isinstance(req, str) else None
        headers = {} if isinstance(req, str) else dict(req.header_items())
        self.requests.append({"path": path, "body": body, "headers": headers, "timeout": timeout})
        if path == self.fail_path:
            if self.fail_exc:
                raise self.fail_exc
            raise urllib.error.HTTPError(url, self.fail_code, "Error", self.fail_headers,
                                         io.BytesIO(self.fail_body))
        if path == "/analyze/voice-profile":
            n = len(body["texts"])
            reply = {"results": [{"feature_vector": dict(FEATURES), "summary": "s"} for _ in range(n)]}
        elif path == "/analyze/fingerprint":
            reply = {"distinctive_phrases": ["the hill route"], "first_person_patterns": [],
                     "informality": 0.2, "corpus_document_count": len(body["texts"])}
        elif path == "/health":
            reply = {"version": "9.9.9"}
        else:
            raise AssertionError(f"unexpected path {path}")
        headers = {}
        if path in METERED:
            if self.credits is not None:
                self.credits -= len(body["texts"])
                headers["X-Credits-Remaining"] = str(self.credits)
            if self.header is not None:
                headers["X-Credits-Remaining"] = self.header
        return FakeReply(json.dumps(reply).encode(), headers)

    def calls(self, path):
        return [r for r in self.requests if r["path"] == path]

    def metered(self):
        return [r for r in self.requests if r["path"] in METERED]


def write_samples(folder: Path, rows: list[dict]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for r in rows:
        (folder / r["file"]).write_text(f"# {r['file']}\n\n{r['text']}\n", encoding="utf-8")
    cols = [c for c in rows[0] if c != "text"]
    lines = [",".join(cols)] + [",".join(str(r[c]) for c in cols) for r in rows]
    (folder / "index.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")


class BuildProfileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.samples = self.dir / "samples"
        self.out = self.dir / "voice-profile.json"
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TEXT_ANALYSIS_API_KEY", None)

    def build(self, *argv, api=None, key=("--api-key", "test-key"),
              author=("--author", "Alex Rivera"), senders=("--from", "alex@example.com")):
        api = api or FakeAPI()
        args = ["--samples", str(self.samples), *author, *senders,
                "--api", "https://api.test/",
                "--api-key-file", str(self.dir / "no-key-file"), "-o", str(self.out), *key, *argv]
        with mock.patch.object(bp.urllib.request, "urlopen", api):
            _, self.stdout = run_main(bp, *args)
        return api

    def reference_set(self, n):
        ref = self.dir / "reference"
        ref.mkdir()
        for i in range(n):
            (ref / f"{i}.md").write_text(f"# r{i}\n\nReference {i}.\n", encoding="utf-8")
        return ref

    def reviewed_samples(self):
        write_samples(self.samples, [
            {"file": "a.md", "words": 3, "verdict": "KEEP", "score": 2, "text": "Text A one."},
            {"file": "b.md", "words": 9, "verdict": "drop", "score": 9, "text": "Text B dropped."},
            {"file": "c.md", "words": 5, "verdict": " keep ", "score": 7, "text": "Text C best."},
            {"file": "d.md", "words": 4, "verdict": "KEEP", "score": "", "text": "Text D unscored."},
        ])

    def test_request_headers_carry_key_and_json(self):
        self.reviewed_samples()
        api = self.build()
        req = api.calls("/analyze/fingerprint")[0]
        self.assertEqual(req["headers"]["X-api-key"], "test-key")
        self.assertEqual(req["headers"]["Content-type"], "application/json")
        self.assertEqual(req["timeout"], 600)

    def test_voice_profile_body_joins_top_kept_samples_best_score_first(self):
        self.reviewed_samples()
        api = self.build("--top", "2")
        first = api.requests[0]
        self.assertEqual(first["path"], "/analyze/voice-profile")
        self.assertEqual(first["body"], {"texts": ["Text C best.\n\nText A one."]})

    def test_per_sample_profiles_and_fingerprint_use_only_kept_samples(self):
        self.reviewed_samples()
        api = self.build()
        kept = ["Text C best.", "Text A one.", "Text D unscored."]
        self.assertEqual(api.calls("/analyze/voice-profile")[1]["body"], {"texts": kept})
        self.assertEqual(api.calls("/analyze/fingerprint")[0]["body"], {"texts": kept})

    def test_without_verdict_column_uses_every_sample_longest_first(self):
        write_samples(self.samples, [
            {"file": "short.md", "words": 2, "text": "Short one."},
            {"file": "long.md", "words": 8, "text": "The long one."},
        ])
        api = self.build()
        self.assertEqual(api.calls("/analyze/fingerprint")[0]["body"],
                         {"texts": ["The long one.", "Short one."]})

    def test_reference_texts_go_to_fingerprint_options_longest_first(self):
        self.reviewed_samples()
        ref = self.dir / "reference"
        ref.mkdir()
        (ref / "1.md").write_text("# x\n\nShort ref.\n", encoding="utf-8")
        (ref / "2.md").write_text("# y\n\nA much longer reference text.\n", encoding="utf-8")
        api = self.build("--reference", str(ref))
        fp = api.calls("/analyze/fingerprint")[0]["body"]
        self.assertEqual(fp["options"], {"reference_texts": ["A much longer reference text.", "Short ref."]})
        self.assertEqual(api.calls("/analyze/voice-profile")[2]["body"],
                         {"texts": ["Short ref.", "A much longer reference text."]})
        profile = json.loads(self.out.read_text())
        self.assertEqual(profile["meta"]["reference"]["count"], 2)

    def test_batches_per_sample_profiles_at_the_api_limit(self):
        rows = [{"file": f"s{i}.md", "words": 300 - i, "text": f"Sample {i}."} for i in range(bp.MAX_DOCS + 1)]
        write_samples(self.samples, rows)
        api = self.build()
        batches = [len(r["body"]["texts"]) for r in api.calls("/analyze/voice-profile")[1:]]
        self.assertEqual(batches, [bp.MAX_DOCS, 1])
        self.assertEqual(len(api.calls("/analyze/fingerprint")[0]["body"]["texts"]), bp.MAX_DOCS)

    def test_writes_profile(self):
        self.reviewed_samples()
        self.build("--top", "2", "--cutoff", "2022-09-01")
        profile = json.loads(self.out.read_text())
        self.assertEqual(profile["meta"]["author"], "Alex Rivera")
        self.assertEqual(profile["meta"]["sender_addresses"], ["alex@example.com"])
        self.assertEqual(profile["meta"]["api"], {"url": "https://api.test", "version": "9.9.9"})
        self.assertEqual(profile["meta"]["samples"]["voice_profile"], ["c.md", "a.md"])
        self.assertIn("dated before 2022-09-01", profile["meta"]["source"])
        self.assertEqual(profile["comparison"]["baseline"]["std"], {k: 0.0 for k in FEATURES})
        self.assertEqual(profile["comparison"]["author_feature_vector_mean"], FEATURES)
        self.assertEqual(profile["fingerprint"]["distinctive_phrases"], ["the hill route"])

    def test_default_build_writes_the_golden_profile(self):
        self.reviewed_samples()
        frozen = mock.Mock(today=lambda: date(2024, 5, 1))
        with mock.patch.object(bp, "date", frozen):
            self.build()
        self.assertEqual(json.loads(self.out.read_text()), GOLDEN_DEFAULT_PROFILE)

    def test_http_error_exits_with_path_code_and_detail(self):
        self.reviewed_samples()
        with self.assertRaises(SystemExit) as cm:
            self.build(api=FakeAPI(fail_path="/analyze/fingerprint"))
        self.assertEqual(str(cm.exception),
                         'error: /analyze/fingerprint returned HTTP 402: {"detail": "out of credits"}')
        self.assertFalse(self.out.exists())

    def fail_message(self, **kw):
        self.reviewed_samples()
        with self.assertRaises(SystemExit) as cm:
            self.build(api=FakeAPI(fail_path="/analyze/voice-profile", **kw))
        self.assertFalse(self.out.exists())
        return str(cm.exception)

    def test_401_says_key_wrong(self):
        self.assertIn("rejected the key", self.fail_message(fail_code=401))

    def test_402_reports_balance_and_cost(self):
        msg = self.fail_message(
            fail_body=b'{"error":"insufficient_credits","balance":12,"cost":40}')
        self.assertEqual(msg, "error: out of credits: balance 12, this build costs 40. "
                              "Add credits and try again.")

    def test_429_reports_retry_after(self):
        msg = self.fail_message(fail_code=429, fail_headers={"Retry-After": "30"})
        self.assertIn("Wait 30 seconds", msg)

    def test_429_without_retry_after_has_no_none(self):
        msg = self.fail_message(fail_code=429)
        self.assertIn("Wait a little and try again.", msg)
        self.assertNotIn("None", msg)

    def test_timeout_while_reading_reply_is_one_line(self):
        msg = self.fail_message(fail_exc=TimeoutError("timed out"))
        self.assertIn("lost the connection", msg)

    def test_non_json_reply_is_one_line(self):
        msg = self.fail_message(fail_exc=ValueError("bad json"))
        self.assertIn("unexpected reply", msg)

    def test_unreachable_api_says_so(self):
        msg = self.fail_message(fail_exc=urllib.error.URLError("refused"))
        self.assertIn("cannot reach the API at https://api.test", msg)
        self.assertNotIn("Traceback", msg)

    def test_failed_health_still_writes_profile_with_null_version(self):
        self.reviewed_samples()
        api = FakeAPI(fail_path="/health", fail_exc=urllib.error.URLError("down"))
        self.build(api=api)
        profile = json.loads(self.out.read_text())
        self.assertIsNone(profile["meta"]["api"]["version"])

    def test_missing_key_exits_before_any_request(self):
        self.reviewed_samples()
        api = FakeAPI()
        with self.assertRaises(SystemExit) as cm:
            self.build(api=api, key=())
        self.assertIn("no API key", str(cm.exception))
        self.assertEqual(api.requests, [])

    def test_key_file_with_bom_is_read(self):
        self.reviewed_samples()
        key_file = self.dir / "api-key"
        key_file.write_text("﻿file-key\n", encoding="utf-8")
        api = self.build(key=("--api-key-file", str(key_file)))
        self.assertEqual(api.requests[0]["headers"]["X-api-key"], "file-key")

    def test_no_usable_samples_exits(self):
        write_samples(self.samples, [{"file": "a.md", "words": 3, "verdict": "DROP", "score": 1, "text": "x"}])
        api = FakeAPI()
        with self.assertRaises(SystemExit) as cm:
            self.build(api=api)
        self.assertIn("no usable samples", str(cm.exception))
        self.assertEqual(api.requests, [])


    # Cost guard. reviewed_samples() keeps 3 samples, so a build costs
    # 1 (joined profile) + 3 (per sample) + 0 (reference) + 3 (fingerprint) = 7.

    def test_cost_formula(self):
        self.assertEqual(bp.build_cost(3, 0), 7)
        self.assertEqual(bp.build_cost(148, 0), 249)
        self.assertEqual(bp.build_cost(149, 0), 250)
        self.assertEqual(bp.build_cost(200, 200), 501)

    def test_balance_below_cost_stops_after_one_metered_request(self):
        self.reviewed_samples()
        api = FakeAPI(credits=6)  # 5 left after the first call, 6 still needed
        with self.assertRaises(SystemExit) as cm:
            self.build(api=api)
        self.assertEqual(len(api.metered()), 1)
        self.assertEqual(len(api.requests), 1)
        self.assertFalse(self.out.exists())
        msg = str(cm.exception)
        self.assertIn("costs 7 credits", msg)
        self.assertIn("5 credits left", msg)
        self.assertIn("yourvoice.dev", msg)
        self.assertIn("fewer samples", msg)
        self.assertIn("without --reference", msg)

    def test_reference_texts_count_toward_the_cost(self):
        self.reviewed_samples()
        ref = self.reference_set(4)
        api = FakeAPI(credits=10)  # cost 1 + 3 + 4 + 3 = 11
        with self.assertRaises(SystemExit) as cm:
            self.build("--reference", str(ref), api=api)
        self.assertEqual(len(api.metered()), 1)
        self.assertIn("costs 11 credits", str(cm.exception))
        self.assertFalse(self.out.exists())

    def test_balance_exactly_the_cost_builds(self):
        self.reviewed_samples()
        api = FakeAPI(credits=7)
        self.build(api=api)
        self.assertTrue(self.out.exists())
        self.assertEqual(api.credits, 0)

    def test_build_prints_its_cost_before_spending(self):
        self.reviewed_samples()
        self.build()
        self.assertIn("costs 7 credits", self.stdout)

    def test_missing_balance_header_does_not_stop_the_build(self):
        self.reviewed_samples()
        api = FakeAPI(credits=None)
        self.build(api=api)
        self.assertTrue(self.out.exists())

    def test_unreadable_balance_header_does_not_stop_the_build(self):
        self.reviewed_samples()
        api = FakeAPI(credits=None, header="lots")
        self.build(api=api)
        self.assertTrue(self.out.exists())

    # --check

    def test_check_makes_one_metered_request_without_author_or_profile(self):
        self.reviewed_samples()
        api = FakeAPI(credits=250)
        self.build("--check", api=api, author=())
        self.assertEqual(len(api.requests), 1)
        self.assertEqual(len(api.metered()), 1)
        self.assertEqual(len(api.requests[0]["body"]["texts"]), 1)
        self.assertEqual(api.requests[0]["body"], {"texts": [bp.CHECK_TEXT]})
        self.assertFalse(self.out.exists())
        self.assertIn("key: OK", self.stdout)
        self.assertIn("balance: 249 credits", self.stdout)
        self.assertIn("estimated cost: 7 credits", self.stdout)

    def test_check_counts_reference_texts(self):
        self.reviewed_samples()
        ref = self.reference_set(4)
        self.build("--check", "--reference", str(ref), author=())
        self.assertIn("estimated cost: 11 credits", self.stdout)
        self.assertIn("3 samples", self.stdout)
        self.assertIn("4 reference texts", self.stdout)

    def test_check_says_when_balance_is_short(self):
        self.reviewed_samples()
        self.build("--check", api=FakeAPI(credits=5), author=())
        self.assertIn("short by 3 credits", self.stdout)
        self.assertIn("yourvoice.dev", self.stdout)
        self.assertFalse(self.out.exists())

    def test_check_before_extraction_has_no_samples_yet(self):
        api = FakeAPI()
        self.build("--check", api=api, author=())
        self.assertEqual(len(api.requests), 1)
        self.assertIn("key: OK", self.stdout)
        self.assertIn("no samples", self.stdout)

    def test_check_with_unknown_balance(self):
        self.reviewed_samples()
        self.build("--check", api=FakeAPI(credits=None), author=())
        self.assertIn("balance: unknown", self.stdout)
        self.assertIn("estimated cost: 7 credits", self.stdout)

    def test_check_with_rejected_key_is_one_line(self):
        api = FakeAPI(fail_path="/analyze/voice-profile", fail_code=401)
        with self.assertRaises(SystemExit) as cm:
            self.build("--check", api=api, author=())
        self.assertIn("rejected the key", str(cm.exception))
        self.assertEqual(len(api.requests), 1)

    # --estimate

    def test_estimate_makes_no_request_and_needs_no_key_or_author(self):
        self.reviewed_samples()
        api = FakeAPI()
        self.build("--estimate", api=api, key=(), author=())
        self.assertEqual(api.requests, [])
        self.assertIn("estimated cost: 7 credits (3 samples, 0 reference texts)", self.stdout)
        self.assertFalse(self.out.exists())

    def test_estimate_compares_with_a_given_balance(self):
        self.reviewed_samples()
        self.build("--estimate", "--balance", "5", key=(), author=())
        self.assertIn("balance: 5 credits", self.stdout)
        self.assertIn("short by 2 credits", self.stdout)
        self.assertIn("yourvoice.dev", self.stdout)

    def test_estimate_with_enough_balance_is_not_short(self):
        self.reviewed_samples()
        self.build("--estimate", "--balance", "7", key=(), author=())
        self.assertIn("estimated cost: 7 credits", self.stdout)
        self.assertNotIn("short by", self.stdout)

    def test_row_the_user_sets_to_drop_is_not_counted_or_sent(self):
        # build.md stops before phase 5 so the user can set a KEEP row to DROP.
        self.reviewed_samples()
        index = self.samples / "index.csv"
        index.write_text(index.read_text(encoding="utf-8").replace(
            "c.md,5, keep ,7", "c.md,5,DROP,7"), encoding="utf-8")
        self.build("--estimate", key=(), author=())
        self.assertIn("estimated cost: 5 credits (2 samples, 0 reference texts)", self.stdout)
        api = self.build()
        self.assertIn("this build costs 5 credits", self.stdout)
        self.assertEqual(api.credits, 1000 - 5)
        for r in api.metered():
            for text in r["body"]["texts"]:
                self.assertNotIn("Text C best.", text)

    def test_estimate_before_extraction_has_no_samples_yet(self):
        self.build("--estimate", key=(), author=())
        self.assertIn("no samples", self.stdout)

    # The whole default build.md flow on a new key with the 250 free credits:
    # phase 0 --check (1 credit), phase 3 --estimate (free), phase 5 build of
    # extract-samples.py's default cap of samples with no reference set.

    def test_default_build_with_its_key_check_fits_the_free_credits(self):
        n = es.MAX_SAMPLES
        write_samples(self.samples, [
            {"file": f"s{i}.md", "words": 200, "verdict": "KEEP", "score": i, "text": f"Sample {i}."}
            for i in range(n)])
        api = FakeAPI(credits=250)
        self.build("--check", api=api, author=())
        self.assertIn("balance: 249 credits", self.stdout)
        self.build("--estimate", "--balance", "249", api=api, key=(), author=())
        self.assertNotIn("short by", self.stdout)
        self.build(api=api)
        self.assertTrue(self.out.exists())
        self.assertEqual(json.loads(self.out.read_text())["meta"]["samples"]["fingerprint_and_baseline"], n)
        self.assertGreaterEqual(api.credits, 0)

    # --source-type: honest metadata for the document modes.

    def document_samples(self):
        """Three KEEP passages from two documents, one DROP from a third."""
        write_samples(self.samples, [
            {"file": "a_01.md", "words": 300, "verdict": "KEEP", "score": 5,
             "source": "posts/a.md", "text": "Passage A one."},
            {"file": "a_02.md", "words": 280, "verdict": "KEEP", "score": 4,
             "source": "posts/a.md", "text": "Passage A two."},
            {"file": "b_01.md", "words": 320, "verdict": "KEEP", "score": 3,
             "source": "posts/b.md", "text": "Passage B one."},
            {"file": "c_01.md", "words": 310, "verdict": "DROP", "score": 9,
             "source": "posts/c.md", "text": "Passage C dropped."},
        ])

    def test_writing_build_writes_honest_metadata(self):
        self.document_samples()
        self.build("--source-type", "writing", senders=())
        meta = json.loads(self.out.read_text())["meta"]
        self.assertEqual(meta["source_type"], "writing")
        self.assertEqual(meta["source"], "writing samples (2 documents), reviewed passages")
        self.assertEqual(meta["sender_addresses"], [])
        self.assertEqual(meta["reference"], {"description": "none", "count": 0})

    def test_brand_build_writes_honest_metadata(self):
        self.document_samples()
        self.build("--source-type", "brand", senders=(), author=("--author", "Northwind"))
        meta = json.loads(self.out.read_text())["meta"]
        self.assertEqual(meta["source_type"], "brand")
        self.assertEqual(meta["source"],
                         "brand documents (2 documents, several authors), reviewed passages")
        self.assertEqual(meta["sender_addresses"], [])
        self.assertEqual(meta["reference"], {"description": "none", "count": 0})

    def test_document_count_is_zero_without_a_source_column(self):
        self.reviewed_samples()  # no source column
        self.build("--source-type", "writing", senders=())
        meta = json.loads(self.out.read_text())["meta"]
        self.assertEqual(meta["source"], "writing samples (0 documents), reviewed passages")

    def test_document_count_without_verdict_column_counts_every_row(self):
        write_samples(self.samples, [
            {"file": "a.md", "words": 300, "source": "posts/a.md", "text": "Passage A."},
            {"file": "b.md", "words": 280, "source": "posts/b.md", "text": "Passage B."},
            {"file": "c.md", "words": 320, "source": "posts/a.md", "text": "Passage C."},
        ])
        self.build("--source-type", "brand", senders=())
        meta = json.loads(self.out.read_text())["meta"]
        self.assertEqual(meta["source"],
                         "brand documents (2 documents, several authors), reviewed passages")

    def test_cutoff_is_appended_in_document_modes(self):
        self.document_samples()
        self.build("--source-type", "writing", "--cutoff", "2022-09-01", senders=())
        meta = json.loads(self.out.read_text())["meta"]
        self.assertEqual(meta["source"],
                         "writing samples (2 documents), reviewed passages, dated before 2022-09-01")

    def test_from_with_brand_exits_plainly_before_any_request(self):
        self.document_samples()
        api = FakeAPI()
        with self.assertRaises(SystemExit) as cm, mock.patch("sys.stderr", io.StringIO()) as err:
            self.build("--source-type", "brand", api=api)
        self.assertIn("--from", err.getvalue())
        self.assertIn("email", err.getvalue())
        self.assertNotIn("Traceback", str(cm.exception))
        self.assertEqual(api.requests, [])
        self.assertFalse(self.out.exists())

    def test_from_with_writing_exits_plainly_before_any_request(self):
        self.document_samples()
        api = FakeAPI()
        with self.assertRaises(SystemExit), mock.patch("sys.stderr", io.StringIO()) as err:
            self.build("--source-type", "writing", api=api)
        self.assertIn("--from", err.getvalue())
        self.assertEqual(api.requests, [])

    def test_from_with_explicit_email_source_type_still_works(self):
        self.reviewed_samples()
        self.build("--source-type", "email")
        meta = json.loads(self.out.read_text())["meta"]
        self.assertEqual(meta["source_type"], "email")
        self.assertEqual(meta["sender_addresses"], ["alex@example.com"])

    def test_unknown_source_type_is_refused(self):
        self.reviewed_samples()
        api = FakeAPI()
        with self.assertRaises(SystemExit), mock.patch("sys.stderr", io.StringIO()) as err:
            self.build("--source-type", "mbox", api=api)
        self.assertIn("invalid choice", err.getvalue())
        self.assertEqual(api.requests, [])

    def test_document_mode_with_reference_counts_and_describes_it_honestly(self):
        self.document_samples()
        ref = self.reference_set(2)
        api = self.build("--source-type", "writing", "--reference", str(ref), senders=())
        meta = json.loads(self.out.read_text())["meta"]
        self.assertEqual(meta["reference"], {"description": "texts by other writers", "count": 2})
        self.assertEqual(len(api.calls("/analyze/fingerprint")[0]["body"]["options"]["reference_texts"]), 2)

    def test_document_mode_cost_is_the_same_formula(self):
        self.document_samples()  # 3 KEEP passages, no reference: 1 + 3 + 0 + 3 = 7
        api = self.build("--source-type", "writing", senders=())
        self.assertIn("costs 7 credits", self.stdout)
        self.assertEqual(api.credits, 1000 - 7)
        self.assertEqual(sum(len(r["body"]["texts"]) for r in api.metered()), 7)

    # Profile samples taken in turn per document (Epic 19 T6, bug 1).

    PROSE = {  # the real run's articles, two genuine prose passages each
        "https://dev.to/a/comparing-13-llm-providers": ("prose_comparing13_a.md", "prose_comparing13_b.md"),
        "https://dev.to/a/72-faster-ai-workflows": ("prose_72faster_a.md", "prose_72faster_b.md"),
        "https://dev.to/a/stop-juggling-api-keys": ("prose_llmenv_a.md", "prose_llmenv_b.md"),
    }

    def real_run_index(self, per_source: dict[str, int]):
        """KEEP passages, all score 5 as in the real run, n per source; the first
        source's passages are the longest, the way one article took 14 of 15."""
        rows = []
        for d, (source, n) in enumerate(per_source.items()):
            names = self.PROSE[source]
            for i in range(n):
                rows.append({"file": f"d{d}_{i:02d}.md", "words": 900 - 300 * d - i,
                             "verdict": "KEEP", "score": 5, "source": source,
                             "text": real_run_body(names[i % 2]).replace("\n", " ")})
        write_samples(self.samples, rows)
        return rows

    def voice_profile_files(self):
        return json.loads(self.out.read_text())["meta"]["samples"]["voice_profile"]

    def test_document_build_takes_top_samples_in_turn_per_document(self):
        rows = self.real_run_index(dict.fromkeys(self.PROSE, 10))
        for mode in ("writing", "brand"):
            with self.subTest(mode=mode):
                api = self.build("--source-type", mode, "--top", "15", senders=())
                top = self.voice_profile_files()
                self.assertEqual(len(top), 15)
                source = {r["file"]: r["source"] for r in rows}
                counts = {s: sum(source[f] == s for f in top) for s in self.PROSE}
                self.assertEqual(counts, dict.fromkeys(self.PROSE, 5))
                # one from each document in turn, best passage first in each
                # turn (here the longest: d0's, then d1's, then d2's)
                order = list(self.PROSE)
                self.assertEqual([source[f] for f in top], order * 5)
                body = api.calls("/analyze/voice-profile")[0]["body"]["texts"][0]
                self.assertEqual(body, "\n\n".join(bp.body(self.samples / f) for f in top))

    def test_three_documents_of_two_passages_give_all_six(self):
        rows = self.real_run_index(dict.fromkeys(self.PROSE, 2))
        self.build("--source-type", "writing", "--top", "15", senders=())
        top = self.voice_profile_files()
        self.assertEqual(sorted(top), sorted(r["file"] for r in rows))
        self.assertEqual(len({r["source"] for r in rows if r["file"] in top[:3]}), 3)

    def test_within_a_document_the_order_is_score_then_words(self):
        write_samples(self.samples, [
            {"file": "a_long_low.md", "words": 900, "verdict": "KEEP", "score": 3,
             "source": "a.md", "text": "A long low."},
            {"file": "a_short_high.md", "words": 100, "verdict": "KEEP", "score": 5,
             "source": "a.md", "text": "A short high."},
            {"file": "a_long_high.md", "words": 200, "verdict": "KEEP", "score": 5,
             "source": "a.md", "text": "A long high."},
            {"file": "b_one.md", "words": 50, "verdict": "KEEP", "score": 1,
             "source": "b.md", "text": "B one."},
        ])
        self.build("--source-type", "brand", senders=())
        self.assertEqual(self.voice_profile_files(),
                         ["a_long_high.md", "b_one.md", "a_short_high.md", "a_long_low.md"])

    def test_more_documents_than_top_takes_the_best_not_the_first_by_name(self):
        # The real run: 35 stories, source names from four sites; with the
        # documents in name order the 15 came from the two sites first in the
        # alphabet. In each turn the best passage goes first instead.
        rows = [{"file": f"s{i:02d}.md", "words": 100 + 10 * i, "verdict": "KEEP", "score": 5,
                 "source": f"{chr(97 + i)}-story", "text": f"Story {i}."} for i in range(20)]
        write_samples(self.samples, rows)
        self.build("--source-type", "brand", "--top", "15", senders=())
        self.assertEqual(self.voice_profile_files(), [f"s{i:02d}.md" for i in range(19, 4, -1)])

    def test_document_build_without_a_source_column_keeps_todays_order(self):
        self.reviewed_samples()  # no source column
        self.build("--source-type", "writing", senders=())
        self.assertEqual(self.voice_profile_files(), ["c.md", "a.md", "d.md"])

    def test_email_build_with_a_source_column_keeps_todays_order(self):
        self.real_run_index(dict.fromkeys(self.PROSE, 10))
        self.build("--source-type", "email", "--top", "15")
        top = self.voice_profile_files()
        self.assertEqual(top, [f"d0_{i:02d}.md" for i in range(10)]
                         + [f"d1_{i:02d}.md" for i in range(5)])

    # Honest build output (Epic 19 T6, bugs 7 and 8).

    NO_REFERENCE = "no reference set"

    def test_document_build_says_there_is_no_reference_set(self):
        self.document_samples()
        self.build("--source-type", "writing", senders=())
        line = [l for l in self.stdout.splitlines() if self.NO_REFERENCE in l]
        self.assertEqual(len(line), 1)
        self.assertIn("baseline", line[0])
        self.assertIn("Stats reference", line[0])
        # The comparison block cannot score texts without other writers: the
        # API marks every voice-match result valid: false.
        self.assertIn("voice-match", line[0])
        self.assertIn("valid: false", line[0])

    def test_email_build_without_reference_says_so_and_with_one_does_not(self):
        self.reviewed_samples()
        self.build()
        self.assertIn(self.NO_REFERENCE, self.stdout)
        self.out.unlink()
        self.build("--reference", str(self.reference_set(2)))
        self.assertTrue(self.out.exists())
        self.assertNotIn(self.NO_REFERENCE, self.stdout)

    def test_check_and_estimate_do_not_print_the_no_reference_line(self):
        self.reviewed_samples()
        self.build("--check", author=())
        self.assertNotIn(self.NO_REFERENCE, self.stdout)
        self.build("--estimate", key=(), author=())
        self.assertNotIn(self.NO_REFERENCE, self.stdout)

    def test_help_does_not_recommend_reference_for_documents(self):
        out = io.StringIO()
        with self.assertRaises(SystemExit), mock.patch.object(bp.sys, "argv", ["bp", "--help"]), \
                contextlib.redirect_stdout(out):
            bp.main()
        text = " ".join(out.getvalue().split())
        self.assertNotIn("(recommended)", text)
        self.assertIn("documents have no reference set", text)
        self.assertIn("default: none", text)
        self.assertIn("extract-documents.py", text)

    def test_one_document_is_singular_in_the_profile(self):
        write_samples(self.samples, [
            {"file": "a_01.md", "words": 300, "verdict": "KEEP", "score": 5,
             "source": "posts/a.md", "text": "Passage A one."},
        ])
        self.build("--source-type", "writing", senders=())
        self.assertEqual(json.loads(self.out.read_text())["meta"]["source"],
                         "writing samples (1 document), reviewed passages")
        self.build("--source-type", "brand", senders=())
        self.assertEqual(json.loads(self.out.read_text())["meta"]["source"],
                         "brand documents (1 document, several authors), reviewed passages")

    def test_build_without_author_or_check_is_refused_before_any_request(self):
        self.reviewed_samples()
        api = FakeAPI()
        with self.assertRaises(SystemExit), mock.patch("sys.stderr", io.StringIO()) as err:
            self.build(api=api, author=())
        self.assertIn("--author", err.getvalue())
        self.assertEqual(api.requests, [])


if __name__ == "__main__":
    unittest.main()
