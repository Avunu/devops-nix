---
title: Branching across versions
description: How a Frappe app or Odoo addon repository supports several framework versions, how a merged change reaches each of them, and how to open and retire one.
nav_title: Branching
order: 4
tags: [branching, ports, releases, frappe-nix, odoo-nix]
updated: 2026-12-24
---

# Branching across versions

An app or addon repository often supports more than one version of its framework. This page says which branch a change starts on, how it reaches the other versions, and when a deployment gets it.

## The model

Each supported version is a **line**: an **integration branch**, which takes pull requests, and a **release branch**, which only a release moves. Deployments follow the release branch.

| | Integration branches | Release branches | A change starts on | It is ported to |
| --- | --- | --- | --- | --- |
| Frappe app | `develop` (the next major), `version-16-hotfix` | `version-16` | `develop` | `version-16-hotfix` |
| Odoo addons | `18.0`, `19.0`, `20.0` | `18.0-release`, `19.0-release`, … | `18.0`, the oldest | `19.0`, then `20.0` from there |

-   **Frappe goes from newest to oldest**, as the framework does. Its `version-*-hotfix` branches hold what is approved for the next release of a stable version.
-   **Odoo goes from oldest to newest, one step at a time**, as Odoo does with its own fixes. What 19.0 needed changed is then already in the port to 20.0.
-   **release-please releases each line.** It does not move changes between lines. It does keep them easy to move, because versions and changelogs change only in release pull requests.

## Ports

When a pull request merges, a robot cherry-picks it onto the next line as a pull request of its own, on the branch `port/<target>/<number>`. Its checks say whether the change works there.

| The port | What happens |
| --- | --- |
| applies, and its checks pass | it merges by itself, and moves on to the line after |
| applies, but a check fails | it stays open, labelled `port-needs-work` |
| has a conflict | it opens as a draft with the conflict in it, labelled `port-needs-work` |

An agent or a person finishes a labelled port with the `port` skill, which every repository with the module has in `.claude/skills/port/`. Once its checks pass, it merges by itself too. A port that an agent could not finish is labelled `port-needs-human`.

What is ported:

-   `feat`, `fix`, `perf`, `refactor`, `revert`, `docs` and `test`. Not `chore`, `ci` or `build`, nor anything from Dependabot, release-please or a rollout: each line has its own locks and managed files.
-   A breaking change, except to a line that must not break (`breaking = false`): a Frappe stable version.
-   Never back to a branch the change came from.
-   Not an addon the target does not have. An issue labelled `port-migrate` asks for it to be migrated instead.

Labels on the original pull request, before or after it merges:

| Label | Effect |
| --- | --- |
| `port <branch>` | ports it there too, whatever its type. For a fix made on 19.0 that 18.0 needs: `port 18.0` |
| `no-port` | ports it nowhere, except where a `port <branch>` label says so |

A pull request from a fork is not ported by itself, because its workflow gets no secrets. Start the port workflow by hand with its number. Do the same, with `again`, to repeat a port that was closed.

## Configuration

Each line's own checkout says where its changes go next:

```toml
# Odoo addons, on the branch 18.0
[tool.odoo-nix.ports]
enable = true
to = ["19.0"]
```

```toml
# A Frappe app, on develop
[tool.frappe-nix.ports]
enable = true
to = ["version-16-hotfix"]
breaking = false
```

The newest Odoo line has `to = []`. A Frappe hotfix line has `to = ["develop"]`, for a fix that had to be made there first.

A port merges by itself only where the target branch requires its checks. Turn `repo-policy` on for every line, or the port is labelled `needs-review` instead.

## Opening a line

1.  Open it when a deployment needs it and its dependencies exist there, not when the framework releases.
2.  Create the integration branch from the line it follows. For Odoo, migrate the addons with OCA's `oca-port`. For Frappe, branch `version-<n>-hotfix` from `develop`.
3.  On the new branch, set the framework version and `ports.to`. On the line before it, add the new branch to `ports.to`.
4.  Add the branch to the repository's `branches` in the profile's `fleet.json`, and apply `repo-policy`.
5.  Merge its first release pull request, which creates its release branch.

## Retiring a line

1.  Check that no deployment follows its release branch.
2.  Remove the branch from every `ports.to`, and from `fleet.json`.
3.  Close its open ports and its release pull request. Keep the branches: tags and old locks point at them.
