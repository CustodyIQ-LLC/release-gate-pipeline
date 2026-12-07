# Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.
"""The credit: every workflow, script and test file starts with it; the README opens with it; the licence, the
security policy, the configuration files and the published site carry it."""

import json
import unittest

from support import CREDIT, ROOT

CODE = sorted([*ROOT.glob(".github/workflows/*.yml"), *ROOT.glob("gate/*.py"), *ROOT.glob("gate/*.sh"),
               *ROOT.glob("practice/*.py"), *ROOT.glob("tests/*.py")])


class Credit(unittest.TestCase):
    def test_every_workflow_script_and_test_file_starts_with_the_credit(self):
        self.assertGreater(len(CODE), 20)
        missing = []
        for p in CODE:
            lines = p.read_text().split("\n")
            first = lines[1] if lines[0].startswith("#!") else lines[0]   # an executable's shebang must stay line 1
            if first != "# " + CREDIT:
                missing.append(str(p.relative_to(ROOT)))
        self.assertEqual(missing, [])

    def test_the_readme_opens_with_the_credit_and_links_the_companion_repository(self):
        text = (ROOT / "README.md").read_text()
        first = [ln for ln in text.split("\n") if ln.strip()][:2]
        self.assertEqual(first[0], "# release-gate-pipeline")
        self.assertTrue(first[1].startswith("Built and maintained by [CustodyIQ](https://custodyiq.net/)."), first[1])
        self.assertIn("https://github.com/CustodyIQ-LLC/release-gate-evidence", text)
        self.assertIn("runs in our pipeline", text)

    def test_the_licence_security_policy_configuration_and_site_carry_it(self):
        self.assertIn("Copyright (c) 2026 CustodyIQ LLC", (ROOT / "LICENSE").read_text())
        self.assertIn(CREDIT, (ROOT / "SECURITY.md").read_text())
        for name in ("gate/release_config.json", "gate/run_watch.json", "release-state.json"):
            self.assertEqual(json.loads((ROOT / name).read_text())["about"], CREDIT, name)
        html = (ROOT / "site" / "index.html").read_text()
        body = html.split("<body>", 1)[1]
        site = 'Part of release-gate-pipeline by <a href="https://custodyiq.net/">CustodyIQ</a> (https://custodyiq.net/). MIT License.'
        self.assertIn(site, body)


if __name__ == "__main__":
    unittest.main()
