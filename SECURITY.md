# Security policy

Part of release-gate-pipeline by CustodyIQ (https://custodyiq.net/). MIT License.

## Reporting a weakness

If you find a way past one of the gates (a release that deploys without a passing verification, an approval that
does not bind to what runs, a skipped test suite on changed code, a missing run that is not noticed), please report it
privately through this repository's **Security** tab, **Report a vulnerability**. Do not open a public issue for it.

Please include the gate, the steps, and what you expected the gate to refuse.

## Scope

This repository is a pattern you copy into your own repository. A report about how a copy is configured (its
environment reviewers, rulesets or code owners) is outside its scope; a report that the code as published lets
something through that its README says is refused is in scope.

## Maintained versions

Only the default branch is maintained.
