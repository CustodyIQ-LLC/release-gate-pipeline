# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""Verify: a release passes only when the build, its seal, the intent in the merge commit, the change flags and the
run watcher all agree; every difference is a refusal with no approval name."""

import json
import unittest

from release_fixture import Release, scratch, vr


class Verify(unittest.TestCase):
    def setUp(self):
        self.t, self.dir = scratch()

    def tearDown(self):
        self.t.cleanup()

    def release(self, sub="r", **kw):
        rel = Release(self.dir / sub, **kw)
        r = rel.build()
        self.assertEqual(r.returncode, 0, r.stdout)
        return rel

    def passes(self, rel, **over):
        r, out, rec = rel.verify(**over)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(out["verdict"], "PASS")
        return out, rec

    def refused(self, rel, reason, **over):
        r, out, rec = rel.verify(**over)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertEqual(out, {"verdict": "FAIL"})
        self.assertTrue(any(reason in x for x in rec["reasons"]), rec["reasons"])
        return rec

    def test_a_release_that_agrees_everywhere_passes_with_the_phone_first_name(self):
        rel = self.release()
        out, rec = self.passes(rel)
        d = rel.built["manifest_sha256"]
        self.assertEqual(out["approval_name"],
                         f"PAGES DEPLOY r1 PASS | pages-deploy r1 @{rel.head[:8]} | PUBLIC SITE CHANGES, ROLLS BACK IF "
                         f"THE LIVE CHECK FAILS | manifest {d[:8]}")
        self.assertEqual((out["environment"], out["operation"], out["target_label"], out["manifest_sha256"]),
                         ("github-pages", "pages-deploy", "r1", d))
        self.assertEqual(out["intent_sha256"], vr.intent_sha256(rel.intent))
        self.assertEqual(rec["run_watch"], {"state": "CONFIRMED", "base": rel.base, "head": rel.head})

    def test_the_wrong_ref_is_refused(self):
        self.refused(self.release(), "ref is the release branch", GITHUB_REF="refs/heads/main")

    def test_a_changed_build_is_refused(self):
        rel = self.release()
        self.refused(rel, "manifest digest = the build job's output", RGP_BUILD_MANIFEST_SHA256="0" * 64)
        self.refused(rel, "manifest operation = the build job's output", RGP_BUILD_OPERATION="noop-probe")
        (rel.rel / "site" / "extra.html").write_text("x")
        self.refused(rel, "release files = the manifest's files")
        (rel.rel / "site" / "extra.html").unlink()
        (rel.rel / "site" / "index.html").write_text("changed")
        self.refused(rel, "release files = the manifest's files")

    def test_a_changed_manifest_is_refused_against_its_seal(self):
        rel = self.release()
        m = rel.rel / "MANIFEST.json"
        m.write_text(m.read_text().replace('"operation": "pages-deploy"', '"operation": "noop-probe"'))
        self.refused(rel, "manifest digest = MANIFEST.sha256")

    def test_a_missing_duplicated_or_non_canonical_intent_is_refused(self):
        good = None
        for n, (msg, why) in enumerate([
                ("just a merge\n", "intent: missing"),
                (None, "intent: missing, duplicated"),
                (None, "canonical form"),
                (None, "first line is not the canonical title")]):
            with self.subTest(why=why):
                rel0 = Release(self.dir / f"probe{n}")
                good = vr.message(rel0.intent)
                if n == 1:
                    msg = good + "\n" + vr.render(rel0.intent)[1] + "\n"
                elif n == 2:
                    msg = good.replace("schema: rgp-release-intent/1\nenvironment: github-pages",
                                       "environment: github-pages\nschema: rgp-release-intent/1")
                elif n == 3:
                    msg = "Merge branch main\n\n" + vr.render(rel0.intent)[1] + "\n"
                rel = Release(self.dir / f"m{n}", message=msg)
                self.assertEqual(rel.build().returncode, 0)
                self.refused(rel, why.split(":")[0] if n != 2 else why)

    def test_intent_fields_that_disagree_are_refused(self):
        cases = [({"operation": "noop-probe"}, "intent operation = the build's operation"),
                 ({"environment": "elsewhere"}, "intent environment = the configured environment"),
                 ({"running_label": "r0"}, "intent running_label = the state record's"),
                 ({"target_label": "none"}, "target_label must differ from running_label"),
                 ({"exceptions": "workflows-changed,pipeline-changed"}, "exceptions must be sorted")]
        for n, (intent, why) in enumerate(cases):
            with self.subTest(why=why):
                self.refused(self.release(f"f{n}", intent=intent), why)

    def test_swapped_parents_are_refused(self):
        rel = self.release("s", intent={"base_commit": "<head>", "head_commit": "<base>"})
        self.refused(rel, "intent base_commit = the first parent")
        self.refused(rel, "intent head_commit = the second parent")

    def test_every_flag_must_be_declared_and_nothing_else(self):
        rel = self.release()
        self.refused(rel, "declared exceptions = observed signals", RGP_FLAGS_WORKFLOWS_CHANGED="yes")
        self.refused(rel, "change-flags pipeline_changed is not yes or no", RGP_FLAGS_PIPELINE_CHANGED="YES")
        self.refused(rel, "intent baseline = the change flags' baseline", RGP_FLAGS_BASELINE="d" * 40)
        self.refused(rel, "baseline is not none or a sha", RGP_FLAGS_BASELINE="")
        over = self.release("o", intent={"exceptions": "pipeline-changed"})
        self.refused(over, "declared exceptions = observed signals")

    def test_declared_flags_pass_and_show_in_the_name(self):
        rel = self.release(intent={"baseline": "none",
                                   "exceptions": "baseline-none,pipeline-changed,workflows-changed"})
        out, _ = self.passes(rel, RGP_FLAGS_BASELINE="none", RGP_FLAGS_WORKFLOWS_CHANGED="yes",
                             RGP_FLAGS_PIPELINE_CHANGED="yes")
        self.assertTrue(out["approval_name"].endswith("| declared: baseline-none, pipeline-changed, workflows-changed"))

    def test_anything_but_a_confirmation_or_a_declared_not_started_is_a_refusal(self):
        rel = self.release()
        for state in ("MISSING", "UNREADABLE", "MALFORMED", "ERROR", "", "confirmed", "CONFIRMED "):
            with self.subTest(state=state):
                self.refused(rel, "run watcher: the parents' runs started in time (CONFIRMED)", RGP_RUN_WATCH_STATE=state)
        self.refused(rel, "run watcher read this release's parents", RGP_RUN_WATCH_BASE="d" * 40)
        self.refused(rel, "run watcher read this release's parents", RGP_RUN_WATCH_HEAD="")

    def test_a_recorded_not_started_must_be_declared_and_then_shows_in_the_name(self):
        self.refused(self.release("a"), "declared exceptions = observed signals", RGP_RUN_WATCH_STATE="NOT_STARTED")
        out, rec = self.passes(self.release("b", intent={"exceptions": "run-not-started"}), RGP_RUN_WATCH_STATE="NOT_STARTED")
        self.assertTrue(out["approval_name"].endswith("| declared: run-not-started"))
        self.assertEqual(rec["run_watch"]["state"], "NOT_STARTED")
        self.refused(self.release("c", intent={"exceptions": "run-not-started"}), "declared exceptions = observed signals")


class Vocabulary(unittest.TestCase):
    def test_the_closed_vocabularies_are_exactly_these(self):
        self.assertEqual(list(vr.OPERATIONS), ["noop-probe", "pages-deploy"])
        self.assertEqual(vr.EXCEPTIONS, ("baseline-mismatch", "baseline-none", "baseline-not-ancestor", "pipeline-changed",
                                         "previous-failed", "run-not-started", "workflows-changed"))
        self.assertEqual(vr.KEYS, ("schema", "environment", "branch", "operation", "base_commit", "head_commit",
                                   "running_label", "target_label", "baseline", "exceptions"))

    def test_render_and_parse_round_trip_and_the_name_refuses_braces(self):
        i = {"schema": vr.SCHEMA, "environment": "github-pages", "branch": "release/pages", "operation": "noop-probe",
             "base_commit": "a" * 40, "head_commit": "b" * 40, "running_label": "r1", "target_label": "r2",
             "baseline": "a" * 40, "exceptions": "none"}
        self.assertEqual(vr.parse(vr.message(i)), i)
        self.assertEqual(vr.approval_name(i, "c" * 64, set()),
                         f"NOOP PROBE r2 PASS | noop-probe r2 @bbbbbbbb | DEPLOYS NOTHING | manifest cccccccc")
        with self.assertRaises(vr.Refuse):
            vr.approval_name({**i, "target_label": "r{0}"}, "c" * 64, set())
        self.assertEqual(json.loads(json.dumps(i)), i)


if __name__ == "__main__":
    unittest.main()
