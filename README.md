# devops-nix

The shared Nix base behind Avunu's product flakes: [frappe-nix](https://github.com/Avunu/frappe-nix), [odoo-nix](https://github.com/Avunu/odoo-nix), [wordpress-nix](https://github.com/Avunu/wordpress-nix), [rakazo-nix](https://github.com/Avunu/rakazo-nix) and [samba-nix](https://github.com/Avunu/samba-nix). Each job they share is kept here as one tested copy, so the products stay consistent.

**Documentation:** [docs.avunu.net/python-devops-nix/](https://docs.avunu.net/python-devops-nix/). The same pages are in [`docs/`](docs/README.md), so they also read on GitHub.

This is for the maintainers of those products. If you deploy or develop with one of them, start with that product's documentation.

## What it provides

-   **Secrets and backups**: the age secrets toolkit, recipient-drift checks and backup access over S3.
-   **devguard**: the core of the guard rails that stop a dev shell restored from production from reaching production.
-   **Python environments**: uv2nix overrides for native packages, grafts and lock audits.
-   **Development-shell helpers**: ports, banners and the TUI.
-   **NixOS and container pieces**: unit hardening, migrate-on-deploy, sockets, nginx, journald logging and the shared image labels, user and healthcheck.
-   **Repository standards and checks**: the Nix lint, convention checks (CI pins, Dependabot, check names) and standards-core.

## Quick start

Take the `release` branch as a flake input. It moves only when a release is tagged, so a lock update never picks up an unreleased commit:

```nix
devops-nix = {
  url = "github:Avunu/devops-nix/release";
  inputs.nixpkgs.follows = "nixpkgs";
};
```

Then use its exports as `inputs.devops-nix.lib.<name>`, as listed in the [library reference](docs/library.md).

## Where to read more

| I want to… | Read |
| --- | --- |
| see what the flake exports | [Library reference](docs/library.md) |
| add an option, flag, variable or command a sibling product also has | [Conventions](docs/conventions.md) |
| follow or cut a release | [Releases](docs/releases.md) |

## Development

```sh
direnv allow              # or: nix develop
nix fmt                   # format the Nix files
nix flake check           # the flake checks CI runs
prek run --all-files      # the hooks CI's lint job runs
```

CI also builds frappe-nix's and odoo-nix's checks against each pull request. Commits follow [Conventional Commits](https://www.conventionalcommits.org/), as `committed.toml` defines them.

## License

MIT, Copyright (c) 2026 Avunu LLC. See [LICENSE](LICENSE).
