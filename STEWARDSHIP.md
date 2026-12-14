# A 90-day pilot for inactive projects

Start with two or three libraries from one ecosystem. Ask downstream teams to nominate a dependency that prevents an upgrade. A team supplies one small, redistributable test and names a person who can confirm the result in a real application. That test becomes part of a compatibility suite that future stewards can run.

## Intake and decisions

1. Verify the breakage on a pinned version. Record the installation command, supported environments, expected result and failure. Run third-party code in isolated workers. Keep credentials, proprietary tests and personal data out of the case file.
2. Check the project's own statement, recent releases, legitimate quiet periods, activity on other hosts, maintained forks and migration paths. Record the evidence. Inactivity alone establishes neither abandonment nor permission.
3. Pause routine campaign submissions to the inactive upstream project. Respect closed channels and requests for no contact. If contact is welcome, one coordinator can send a single authorized request with a tested example and an offer to help. A maintainer may accept a specific patch, appoint a co-maintainer, discuss a handoff or decline. Silence grants no rights or access. Keep the original project paused until it explicitly welcomes work.
4. Choose the least costly outcome that downstream teams can maintain. Help a willing upstream team first. If an existing maintained successor passes the test, contribute there with permission and publish a migration recipe. If maintenance cannot continue, offer an export, replacement guide or removal patch. Record an unresolved case if no path works.
5. Consider a separate continuation only when users commit to adoption, two qualified stewards can cover releases, and support is funded through the review date. Review the license, notices, attribution, names and dependencies before redistribution. Use distinct project and package names, credit upstream, retain history and publish the relationship, supported versions and support end date. Follow each registry's process for any transfer. Keep upstream access and publication credentials separate. Record operator authorization for each external action.

## Match people to specific work

Ask volunteers which ecosystems, build tools and platforms they know. Ask for weekly availability, a review preference and public examples of prior work. Offer a small reproduction or documentation task first. A coordinator reviews the work and asks both sides before making a match. Recruit a primary steward and a backup with complementary platform experience. Keep personal availability and contact details private. A volunteer can leave at any time.

| Time | Named owner | Evidence for the next decision |
| --- | --- | --- |
| Days 1 to 14 | Downstream contact and coordinator | A failing example, current alternatives, project preferences, two volunteers and funded hours |
| Days 15 to 45 | Primary steward and independent reviewer | One minimal compatibility patch or migration, tested on supported platforms with before and after results |
| Days 46 to 75 | Downstream contact | A real upgrade or migration, the deployed version, regressions and any rollback |
| Days 76 to 90 | Backup steward and coordinator | A release rehearsal from a clean machine, a public support decision and handoff notes |

Use the same independent evidence checks as the [fleet pilot](FLEET.md). Separate contribution, review and release access. Require two people to approve a release. Keep credentials with the authorized publisher. Fund the review rotation and the backup steward's time. If coverage ends, publish a migration or retirement notice and preserve reproducible builds where permitted. Only a project's authorized administrators can change its official status.

## Case record

Keep one record per dependency across all downstream requests. Link to the test and adoption evidence. Use pseudonymous case IDs for aggregate reports. Obtain consent before sharing identifying details.

```yaml
case_id: pilot-001
project_url: null
base_revision: null
downstream_test: null
alternatives_checked: []
upstream_contact: pending
upstream_submissions: paused
decision: investigate
license_and_name_review: pending
primary_steward: null
backup_steward: null
downstream_validator: null
funded_hours: 0
review_date: null
upgrade_evidence: []
backup_rehearsal: pending
support_decision: pending
```

## Evaluation

Count distinct downstream applications that kept the verified upgrade or migration for 30 days. Report all nominations, holds, failed trials, reversions and missing confirmations. Report total steward hours across all cases per confirmed adoption. If there are no confirmations, report hours and a zero count separately. Report the fraction of continuations with two active stewards and an independent release rehearsal at day 90. Recheck at six months.

For active projects, report voluntary maintainer minutes per accepted fix, including time spent on rejected proposals where available. Report the response rate and the distribution of review times. Silence from an inactive maintainer is missing data.

## Relevant programs

[Django Commons](https://django-commons.org/governance/project-maintenance/) describes temporary stewardship and compatibility releases. [OSS Revival](https://ossrevival.org/) accepts project revival requests. [Jazzband's retrospective](https://jazzband.co/news/2026/03/14/sunsetting-jazzband) explains the workload of shared project administration. [PEP 541](https://peps.python.org/pep-0541/) documents PyPI's package name policy.
