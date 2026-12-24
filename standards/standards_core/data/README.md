# standards_core/data

Files every product shares. A product's own `data/` directory is searched first, so a
product replaces any of these by shipping a file at the same relative path
(`standards_core.common.data.DataRoots`, DESIGN §4.6).

| Path | Content | Stage |
|---|---|---|
| `README.md` | this table | 1 |
| `schema/core.schema.json` | the core `$defs`: `org`, `retire-item`, `extra-file`, `header-kind`, `core-modules`, `optional-modules`, `profile-ref`, `fleet-entry-core` | 2 |
| `schema/github-ruleset.schema.json` | the fields and rule types the core's repo-policy rulesets use | 2 |
| `repo-policy/repo-settings.json` | repository settings `repo apply` writes | 8 |
| `repo-policy/rulesets/*.json` | the integration, provisional integration, release-branch and tags rulesets | 8 |
| `manifest.d/claude-code.json`, `templates/claude-code/prek-pre-commit.sh` | the optional core module `claude-code` (DESIGN §4.2, §16.C) | 16.C |
| `manifest.d/ports.json`, `templates/ports/port/SKILL.md` | the optional core module `ports` (DESIGN §4.2, §8.6) | 8.6 |

The core ships no profiles, and manifest fragments and templates only for the optional core modules: each is
read only for a product that opts into its module (`Modules.core_optional`). Everything else is product data.
