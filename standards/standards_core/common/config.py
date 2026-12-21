"""The resolved configuration of a checkout (DESIGN §4.4): profiles, the merge, defaults and modules.

Every consumer resolves the same way: sync and ``--check``, ``<cli> config``, the CI
steps, ``repo apply`` and ``repo audit``.

1. Read ``[tool.<table>]``. No table means not opted in: ``resolve`` raises
   ``NotOptedIn`` and the caller decides what that means.
2. Load the layers, lowest first: the built-in profile (``profile`` itself when it
   names one, else the org profile's ``extends``; plain ``recommended`` is the newest
   snapshot, and a named snapshot ``recommended@<minor>`` resolves to it with a
   warning listing the defaults that differ), the org profile (from the locked
   ``standards-profile`` input, or ``./<dir>`` in the checkout's own tree), and the
   checkout's table.
3. Apply the deprecation table to the org profile and the checkout's table
   (``migrate``): a renamed key moves to its new name with a warning, a removed key is
   exit 2. Then validate each layer on its own: the profile schema for the first two
   (app-only keys refused), the app schema for the third (profile-only keys refused).
4. Merge: tables key by key, recursively; scalars and arrays replaced whole. The
   ``resolved_from_profile`` lists (``[[retire]]``, ``[[extra-files]]`` and the
   product's) come only from the org profile.
5. Fill the schema defaults; set ``profile``, the ``copyright-holder`` fallback, the
   integration branch, the product's derived defaults and ``repo``; then apply the
   module rules (the required module, ``tool = "none"``, GitHub-only modules off on
   other hosts, needs), computing ``modules``.
6. Check ``requires-<product>`` against the running version (exit 3).
"""

from __future__ import annotations

import copy
import datetime
import re
import sys
import tomllib
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

import tomlkit
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from standards_core.common import flakelock, pyproject, repo, schema
from standards_core.common.data import product_roots
from standards_core.common.pins import pin_path
from standards_core.common.report import ConfigError, EnvError

if TYPE_CHECKING:
    from standards_core.product import Product, Removed, Renamed
    from standards_core.scaffold.context import Checkout

PROFILE_SCHEMA = schema.PROFILE
APP_SCHEMA = schema.APP

# The top-level keys only a profile sets, and only the checkout's table sets (DESIGN
# §4.2); the product adds to both. `schema` is in neither: both have their own.
CORE_PROFILE_ONLY = ("name", "description", "extends", "retire", "extra-files")
CORE_APP_ONLY = ("profile", "repo", "integration-branch", "retire-keep")
# The resolved lists only the org profile sets: in ``cfg``, never in the checkout's table.
CORE_RESOLVED_FROM_PROFILE = ("retire", "extra-files")
ORG_PROFILE_PREFIXES = ("github:", "gitlab:", "git+https://")


def profile_only(product: Product) -> tuple[str, ...]:
    """The top-level keys only a profile may set: the core's, ``requires-<name>``, the product's."""
    core = (*CORE_PROFILE_ONLY, product.identity.requires_key)
    return tuple(dict.fromkeys((*core, *product.modules.profile_only)))


def app_only(product: Product) -> tuple[str, ...]:
    """The top-level keys only the checkout's table may set."""
    return tuple(dict.fromkeys((*CORE_APP_ONLY, *product.modules.app_only)))


def resolved_from_profile(product: Product) -> tuple[str, ...]:
    """The lists only the org profile sets, copied into ``cfg``."""
    extra = product.modules.resolved_from_profile
    return tuple(dict.fromkeys((*CORE_RESOLVED_FROM_PROFILE, *extra)))


class NotOptedIn(ConfigError):
    """Exit 2: the checkout has no ``[tool.<table>]`` table."""

    def __init__(self, product: Product) -> None:
        super().__init__(pyproject.opt_in_hint(product))


@dataclass
class Resolved:
    """The ``cfg``, ``modules`` and ``profile`` of the template context (DESIGN §3.5).

    ``sources`` maps each dotted key that a layer set to that layer's label
    (``builtin:recommended@1.0``, ``org:<source>@<rev>``, ``app``); every other key came
    from the schema's ``default``. ``repo_host`` is the host of ``cfg["repo"]``
    (``github.com`` unless it names another), or ``None`` when the repository is unknown.
    """

    cfg: dict
    modules: dict[str, bool]
    profile: dict
    sources: dict[str, str] = field(default_factory=dict)
    repo_host: str | None = None
    notices: list[str] = field(default_factory=list)
    product: Product | None = field(default=None, repr=False, compare=False)
    # the deprecation warnings resolution printed (or, quiet, would have printed)
    warnings: list[str] = field(default_factory=list)
    # the built-in layer's file stem ("recommended@2.0") and the name it was asked by
    # ("recommended", "recommended@1.0", or "minimal")
    builtin: str = ""
    builtin_ref: str = ""

    def source(self, key: str) -> str:
        """The layer that set ``key`` (or one of its parents), else ``default``."""
        parts = key.split(".")
        for n in range(len(parts), 0, -1):
            found = self.sources.get(".".join(parts[:n]))
            if found:
                return found
        return "default"

    def get(self, key: str) -> Any:
        """The resolved value of a dotted key: a ``cfg`` key, ``modules[.<m>]`` or ``profile[.<k>]``.

        A ``cfg`` key is one of the app schema's, or a ``resolved_from_profile`` list,
        which only the org profile sets.
        """
        if self.product is None:
            raise RuntimeError("Resolved.get needs the product it was resolved for")
        head, _, rest = key.partition(".")
        roots = {"modules": self.modules, "profile": self.profile}
        if head in roots:
            value: Any = roots[head]
            if rest and (not isinstance(value, dict) or rest not in value):
                raise ConfigError(f"no key {key!r}")
            return value[rest] if rest else value
        if head in resolved_from_profile(self.product):
            # Lists the org profile alone sets; not in the checkout's schema.
            if rest:
                raise ConfigError(f"no key {key!r}: {head} is a list")
            return self.cfg.get(head, [])
        if schema.node_at(self.product, APP_SCHEMA, key) is None:
            table = self.product.identity.table
            raise ConfigError(f"[tool.{table}] has no key {key!r}")
        value = self.cfg
        for part in key.split("."):
            if not isinstance(value, dict) or part not in value:
                return None
            value = value[part]
        return value


# --- built-in profiles -------------------------------------------------------------------


# Built-in profile families: `profiles/<family>@<minor>.toml` snapshots, the plain name
# meaning the newest. `recommended` is every product's; `deployment` is the profile of
# a deployment project (a site or other deployed repository: no release flow, so no
# release tool, tags or release branch), which a product ships only when it has such
# targets (DESIGN §4.4).
#
# One rolling channel (DESIGN §16.D): only `minimal` and the plain family names are
# selectable. The snapshot files stay as data: the newest is what the family means, and
# the older ones are what the changed-defaults warning and a named snapshot's warning
# compare against. A named snapshot (`recommended@1.0`) resolves to its family with a
# warning that lists each default that differs; a product retires an old snapshot by
# deleting its file, after which the name still resolves, with the warning alone.
FAMILIES = ("recommended", "deployment")
DEPLOYMENT = "deployment"
_SNAPSHOT = re.compile(r"(?P<family>[a-z]+)@[0-9]+\.[0-9]+")


@cache
def _snapshots(product: Product, family: str = "recommended") -> dict[Version, str]:
    """``<family>@<minor>`` files, by their version."""
    out = {}
    for name in product_roots(product).listdir("profiles"):
        stem = name.removesuffix(".toml")
        if name.endswith(".toml") and stem.startswith(f"{family}@"):
            try:
                out[Version(stem.removeprefix(f"{family}@"))] = stem
            except InvalidVersion:
                continue
    return out


def families(product: Product) -> list[str]:
    """The plain names of the snapshot families: ``recommended`` always, and each other
    family the product ships a snapshot of."""
    return [f for f in FAMILIES if f == "recommended" or _snapshots(product, f)]


def family_of(name: str) -> str | None:
    """The family a profile name (plain or a snapshot) belongs to, or ``None``."""
    for family in FAMILIES:
        if name == family or name.startswith(f"{family}@"):
            return family
    return None


def snapshot_family(name: str) -> str | None:
    """The family of a named snapshot (``recommended@1.0``); ``None`` for any other
    name, a plain family name included."""
    m = _SNAPSHOT.fullmatch(name)
    return m["family"] if m and m["family"] in FAMILIES else None


def builtin_names(product: Product) -> list[str]:
    """``minimal`` and every snapshot file of each family, oldest first within a
    family: the data, not what a checkout names (``listed_names``)."""
    out = ["minimal"]
    for family in FAMILIES:
        snapshots = _snapshots(product, family)
        out += [snapshots[v] for v in sorted(snapshots)]
    return out


def listed_names(product: Product) -> list[str]:
    """The built-in profiles a checkout or an org profile's ``extends`` names:
    ``minimal`` and each family's plain name."""
    return ["minimal", *families(product)]


def builtin_name(product: Product, name: str) -> str:
    """The file stem a built-in profile name means: a family name, plain or a named
    snapshot (retired: ``snapshot_lines`` warns), is the family's newest snapshot."""
    if name == "minimal":
        return name
    family = name if name in FAMILIES else snapshot_family(name)
    if family is not None:
        snapshots = _snapshots(product, family)
        if not snapshots:
            raise ConfigError(f"{product.identity.name} ships no {family} snapshot")
        return snapshots[max(snapshots)]
    names = ", ".join(listed_names(product))
    raise ConfigError(f"no built-in profile {name!r} (built-ins: {names})")


@cache
def _builtin_doc(product: Product, stem: str) -> dict:
    path = product_roots(product).path(f"profiles/{stem}.toml")
    return tomllib.loads(path.read_text())


def builtin_profile(product: Product, name: str) -> tuple[str, dict]:
    """``(stem, document)`` of the built-in profile ``name`` resolves to; an unknown
    name is a ``ConfigError``."""
    stem = builtin_name(product, name)
    return stem, copy.deepcopy(_builtin_doc(product, stem))


def load_builtin(product: Product, stem: str) -> dict:
    """The snapshot file ``stem`` as it is shipped (an old one included), with the
    deprecation table applied quietly (``migrate(strict=False)``), so that it compares
    key for key with the newest."""
    if stem not in builtin_names(product):
        raise ConfigError(f"{product.identity.name} ships no profile {stem}")
    doc, _ = migrate(product, _builtin_doc(product, stem), stem, strict=False)
    return doc


def is_builtin(profile: str) -> bool:
    return profile == "minimal" or family_of(profile) is not None


def _toml_value(value: Any) -> str:
    """``value`` as TOML writes it on one line."""
    if isinstance(value, dict):
        inner = ", ".join(
            f"{tomlkit.key(k).as_string()} = {_toml_value(v)}" for k, v in value.items()
        )
        return "{ " + inner + " }" if inner else "{}"
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    return tomlkit.item(value).as_string()


def flat(doc: Any, prefix: str = "") -> dict[str, Any]:
    """A profile document's values by dotted key, without the top-level ``name``,
    ``description`` and ``schema``."""
    if isinstance(doc, dict):
        out: dict[str, Any] = {}
        for key, value in doc.items():
            if prefix == "" and key in ("name", "description", "schema"):
                continue
            out.update(flat(value, f"{prefix}.{key}" if prefix else key))
        return out
    return {prefix: doc}


def differences(old: dict, new: dict) -> list[tuple[str, Any, Any]]:
    """``(key, old value, new value)`` for each value two profile documents set
    differently (``None``: not set)."""
    a, b = flat(old), flat(new)
    keys = sorted(set(a) | set(b))
    return [(k, a.get(k), b.get(k)) for k in keys if a.get(k) != b.get(k)]


def keep_lines(diffs: list[tuple[str, Any, Any]]) -> list[str]:
    """``key = <old value>`` for each difference whose old value was set: the line that
    keeps it."""
    return [f"{k} = {_toml_value(a)}" for k, a, _ in diffs if a is not None]


def snapshot_lines(product: Product, name: str, label: str) -> list[str]:
    """The warning for a named snapshot (``recommended@1.0``), which resolves to its
    family: each default that differs from the snapshot, and the lines that keep the
    old values. Empty for any other name."""
    family = snapshot_family(name)
    if family is None:
        return []
    identity = product.identity
    stem = builtin_name(product, name)
    head = (
        f'{label}: "{name}" names a frozen snapshot; snapshots are retired, so it'
        f' resolves to "{family}" ({stem} in {identity.distribution}'
        f' {identity.version}): write "{family}"'
    )
    if name not in builtin_names(product):
        return [
            (
                f"{head}. {name} is not shipped, so the defaults that differ are not"
                f" listed ({identity.cli} profile show --explain shows each value)"
            )
        ]
    diffs = differences(load_builtin(product, name), load_builtin(product, stem))
    if not diffs:
        return [f"{head}. No default differs."]
    keep = keep_lines(diffs)
    lines = [f"{head}. Defaults that differ from {name}:"]
    lines += [f"  {k}: {a!r} → {b!r}" for k, a, b in diffs]
    if keep:
        lines.append("to keep an old value, set it:")
        lines += [f"  {line}" for line in keep]
    return lines


# --- per-major profile branches (DESIGN §16.D) -------------------------------------------

_PER_MAJOR_PATH = re.compile(r"(?P<base>(?:github|gitlab):[^/?#]+/[^/?#]+)/v[0-9]+")
_PER_MAJOR_QUERY = re.compile(r"(?P<key>[?&]ref=)(?:refs/heads/)?v[0-9]+(?=&|$)")


def per_major_ref(ref: str) -> str | None:
    """The reference an org profile on a per-major branch (``…/v2``, ``?ref=v2``)
    should follow instead, on ``release``; ``None`` for any other reference."""
    m = _PER_MAJOR_PATH.fullmatch(ref)
    if m:
        return f"{m['base']}/release"
    if ref.startswith("git+https://") and _PER_MAJOR_QUERY.search(ref):
        return _PER_MAJOR_QUERY.sub(lambda q: f"{q['key']}release", ref, count=1)
    return None


def per_major_line(ref: str, label: str) -> str | None:
    """The warning for a profile reference on a per-major branch, or ``None``."""
    to = per_major_ref(ref)
    if to is None:
        return None
    return (
        f"{label}: {ref!r} follows a per-major profile branch; per-major profile"
        f" branches are retired and stop moving: follow /release ({to!r})"
    )


# --- deprecations (DESIGN §16.D) ---------------------------------------------------------

# Renames and removals of the core's own keys; a product's follow them.
CORE_RENAMED: tuple[Renamed, ...] = ()
CORE_REMOVED: tuple[Removed, ...] = ()

# The warnings already printed in this process, each by its key: once each.
_WARNED: set[tuple[str, str]] = set()


def renamed(product: Product) -> tuple[Renamed, ...]:
    return (*CORE_RENAMED, *product.modules.renamed)


def removed(product: Product) -> tuple[Removed, ...]:
    return (*CORE_REMOVED, *product.modules.removed)


def window_end(product: Product, item: Renamed) -> datetime.date:
    """The last day of a rename's deprecation window: ``since`` plus
    ``modules.deprecation_days``."""
    since = datetime.date.fromisoformat(item.since)
    return since + datetime.timedelta(days=product.modules.deprecation_days)


def expired(product: Product, today: datetime.date | None = None) -> list[Renamed]:
    """The renames whose window is over, which conformance asks to see moved to
    ``modules.removed``."""
    today = today or datetime.date.today()
    return [item for item in renamed(product) if window_end(product, item) < today]


def _find(doc: dict, path: str) -> bool:
    node: Any = doc
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def _pop(doc: dict, path: str) -> Any:
    """Remove the key ``path`` names, and each parent table that leaves empty."""
    parts = path.split(".")
    chain = [doc]
    for part in parts[:-1]:
        chain.append(chain[-1][part])
    value = chain[-1].pop(parts[-1])
    for parent, part in zip(reversed(chain[:-1]), reversed(parts[:-1]), strict=True):
        if parent[part]:
            break
        del parent[part]
    return value


def _put(doc: dict, path: str, value: Any, label: str) -> None:
    parts = path.split(".")
    node = doc
    for i, part in enumerate(parts[:-1]):
        node = node.setdefault(part, {})
        if not isinstance(node, dict):
            where = ".".join(parts[: i + 1])
            raise ConfigError(
                f"{label}: {where} is not a table, so {path} can't be set"
            )
    node[parts[-1]] = value


def migrate(
    product: Product, doc: dict, label: str, *, strict: bool = True
) -> tuple[dict, list[str]]:
    """``doc`` (a profile document or a checkout's table) with the deprecation table
    applied, and a warning for each renamed key it set.

    A renamed key's value moves to its new key. A removed key, or a renamed key set
    beside its new name, is exit 2, each one named. ``strict=False`` reads an old
    built-in snapshot: a removed key is dropped, and the new name wins over the old.
    ``doc`` itself is not changed."""
    doc = copy.deepcopy(doc)
    errors: list[str] = []
    warnings: list[str] = []
    for gone in removed(product):
        if not _find(doc, gone.key):
            continue
        if strict:
            errors.append(f"{label}: {gone.key} was removed: {gone.message}")
        else:
            _pop(doc, gone.key)
    for item in renamed(product):
        if not _find(doc, item.old):
            continue
        if _find(doc, item.new):
            if strict:
                errors.append(
                    f"{label}: {item.old} and {item.new} are both set: {item.old} is"
                    f" the old name of {item.new}; remove {item.old}"
                )
            else:
                _pop(doc, item.old)
            continue
        _put(doc, item.new, _pop(doc, item.old), label)
        warnings.append(
            f"{label}: {item.old} is renamed to {item.new} (since {item.since}): set"
            f" {item.new} instead; the old name may be refused after"
            f" {window_end(product, item).isoformat()}"
        )
    if errors:
        raise ConfigError("deprecated keys:\n  " + "\n  ".join(errors))
    return doc, warnings


def warn(product: Product, key: tuple[str, str], lines: list[str]) -> None:
    """Print ``lines`` on stderr as warnings, once per ``key`` in this process."""
    if not lines or key in _WARNED:
        return
    _WARNED.add(key)
    for line in lines:
        print(f"{product.identity.name}: warning: {line}", file=sys.stderr)


# --- layers ------------------------------------------------------------------------------


def validate_profile(product: Product, doc: dict, label: str, *, org: bool) -> None:
    """A profile document against the profile schema, with the key rules of §4.4."""
    identity = product.identity
    only = app_only(product)
    errors = []
    for key in doc:
        if key in only:
            errors.append(
                f"{label}.{key}: an app-only key; set it in the {identity.noun}'s"
                f" [tool.{identity.table}]"
            )
    if org and "extends" not in doc:
        errors.append(f"{label}: extends is required in an org profile")
    if not org and "extends" in doc:
        errors.append(f"{label}: a built-in profile has no extends")
    errors += schema.Validator(
        product, PROFILE_SCHEMA, label, app_only_allowed=False
    ).errors({k: v for k, v in doc.items() if k not in only})
    if errors:
        raise ConfigError("invalid profile:\n  " + "\n  ".join(errors))


def validate_app(product: Product, table: dict) -> None:
    """``[tool.<table>]`` against the app schema, with profile-only keys named as such."""
    where = f"[tool.{product.identity.table}]"
    only = profile_only(product)
    errors = [
        f"{where}.{key}: a profile-only key; a single {product.identity.noun} that"
        " needs it uses an"
        ' in-repo profile (profile = "./<dir>")'
        for key in table
        if key in only
    ]
    errors += schema.Validator(product, APP_SCHEMA, where).errors(
        {k: v for k, v in table.items() if k not in only}
    )
    if errors:
        raise ConfigError("invalid configuration:\n  " + "\n  ".join(errors))


def read_profile_dir(directory: Path, label: str) -> dict:
    path = directory / "profile.toml"
    if path.is_symlink():
        raise ConfigError(
            f"profile {label}: profile.toml is a symlink: a profile is read only from"
            " regular files"
        )
    try:
        return tomllib.loads(path.read_text())
    except FileNotFoundError as e:
        raise ConfigError(f"profile {label}: {path} does not exist") from e
    except (OSError, UnicodeDecodeError) as e:
        raise EnvError(f"profile {label}: {path} is unreadable: {e}") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"profile {label}: {path}: {e}") from e


def org_profile_dir(
    product: Product, profile: str, root: Path, lock_path: Path | None = None
) -> tuple[Path, str]:
    """``(directory, rev)`` of the org profile ``profile`` names.

    ``./<dir>`` is the checkout's own tree (no rev). A flake URL is read from the locked
    ``standards-profile`` input of the checkout's ``flake.lock``: the Nix store path when
    present, else fetched and narHash-verified (``pin-path``).
    """
    if profile.startswith("./"):
        rel = PurePosixPath(profile)
        if ".." in rel.parts or rel.is_absolute():
            raise ConfigError(
                f"profile {profile!r}: an in-repo profile must stay inside the"
                f" {product.identity.noun}"
            )
        # Part of the pull request --check runs on: a committed link (``.lnk ->
        # ../elsewhere``) would read a profile, and print templates, from outside it.
        cur = root
        for i, part in enumerate(rel.parts):
            cur = cur / part
            if cur.is_symlink():
                raise ConfigError(
                    f"profile {profile!r}: {PurePosixPath(*rel.parts[: i + 1])} is a"
                    " symlink: an in-repo profile is never read through a link (remove"
                    " it)"
                )
        return root / rel, ""
    if not profile.startswith(ORG_PROFILE_PREFIXES):
        raise ConfigError(
            f"profile {profile!r} is not a built-in, a github:/gitlab:/git+https:// URL"
            " or ./<dir>"
        )
    lock_path = lock_path or root / "flake.lock"
    lock = flakelock.load(lock_path)
    name = flakelock.PROFILE_INPUT
    if flakelock.input_node(product, lock, name) is None:
        raise ConfigError(
            f"profile {profile!r} is not locked: {lock_path} has no {name} input; run"
            f" {product.identity.sync_command}"
        )
    rev = flakelock.locked_rev(product, lock, name) or ""
    return pin_path(product, name, lock_path), rev


def _record(table: dict, label: str, sources: dict[str, str], prefix: str) -> None:
    for key, value in table.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict) and value:
            _record(value, label, sources, path)
        else:
            sources[path] = label


# --- merge -------------------------------------------------------------------------------


def _merge(
    base: Any, over: Any, label: str, sources: dict[str, str], prefix: str = ""
) -> Any:
    """``over`` merged onto ``base``: tables key by key, everything else replaced whole."""
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for key, value in over.items():
            path = f"{prefix}.{key}" if prefix else key
            out[key] = _merge(base.get(key), value, label, sources, path)
        return out
    if isinstance(over, dict):
        _record(over, label, sources, prefix)
    else:
        sources[prefix] = label
    return copy.deepcopy(over)


def _fill_defaults(cfg: Any, defaults: Any) -> Any:
    if isinstance(cfg, dict) and isinstance(defaults, dict):
        out = dict(cfg)
        for key, value in defaults.items():
            out[key] = (
                _fill_defaults(out[key], value) if key in out else copy.deepcopy(value)
            )
        return out
    return cfg


# --- modules -----------------------------------------------------------------------------


def _switch(cfg: dict, module: str) -> bool:
    table = cfg.get(module, {})
    return bool(table.get("enable")) and table.get("tool") != "none"


def _app_turns_off(app: dict, module: str) -> bool:
    """Whether the checkout's own table turns ``module`` off, which no profile can undo."""
    table = app.get(module, {})
    return table.get("enable") is False or table.get("tool") == "none"


def _modules(
    product: Product,
    cfg: dict,
    app: dict,
    on_github: bool,
    notices: list[str],
    *,
    provisional: bool = False,
) -> dict[str, bool]:
    """``modules``: each module's effective switch under the module rules.

    ``provisional`` is phase A's resolution of an org profile it cannot read yet:
    ``cfg`` stands on ``minimal``, not on the profile, so a need it leaves off may be
    one the profile turns on. Such a module stays as the checkout set it, and the full
    resolution after the lock checks the need; only a need the checkout's own table
    turns off is refused now.
    """
    mods = product.modules
    required = mods.required
    if not _switch(cfg, required):
        raise ConfigError(
            f"module {required} is required: every opted-in {product.identity.noun}"
            " has it"
            " (enable = false is invalid)"
        )
    on = {m: _switch(cfg, m) for m in mods.names}
    host_off: set[str] = set()
    if not on_github:
        for m in mods.github_only:
            if app.get(m, {}).get("enable") is True:
                raise ConfigError(
                    f"module {m} is GitHub-only and this repository is hosted"
                    " elsewhere; remove its enable = true"
                )
            if on[m]:
                host_off.add(m)
                on[m] = False
    product.hooks.host_rules(cfg, app, on_github, notices)
    if host_off:
        notices.append(
            "repository is not on GitHub: GitHub-only modules off:"
            f" {', '.join(sorted(host_off))}"
        )
    changed = True
    while changed:
        changed = False
        for m in mods.names:
            if not on[m]:
                continue
            for need in mods.needs.get(m, ()):
                if on[need]:
                    continue
                if need in host_off and app.get(m, {}).get("enable") is not True:
                    on[m] = False
                    host_off.add(m)
                    changed = True
                    break
                if provisional and not _app_turns_off(app, need):
                    continue
                raise ConfigError(
                    f"module {m} needs module {need}, which is off: turn {need} on or"
                    f" {m} off"
                )
    return on


# --- resolve -----------------------------------------------------------------------------


def _repo(
    cfg: dict, root: Path | None, name: str | None
) -> tuple[str | None, str | None]:
    """``(repo, host)``: the table's, else origin's, else ``<org.github-owner>/<name>``."""
    explicit = cfg.get("repo")
    if explicit:
        parts = explicit.split("/")
        host = parts[0].lower() if len(parts) > 2 and "." in parts[0] else "github.com"
        return (explicit if host == "github.com" else "/".join(parts[1:])), host
    origin = repo.origin_repo(root) if root is not None else None
    if origin:
        host, path = origin
        return path, host
    owner = cfg.get("org", {}).get("github-owner")
    if owner and name:
        return f"{owner}/{name}", "github.com"
    return None, None


def check_requires(product: Product, spec: str | None, label: str) -> None:
    """``requires-<name>`` must admit the running product version (exit 3 otherwise)."""
    if not spec:
        return
    identity = product.identity
    try:
        admits = SpecifierSet(spec).contains(
            Version(identity.version), prereleases=True
        )
    except (InvalidSpecifier, InvalidVersion) as e:
        raise ConfigError(
            f"{label}: {identity.requires_key} {spec!r} is not a version specifier: {e}"
        ) from e
    if not admits:
        raise EnvError(
            f"{label} requires {identity.name} {spec}, but this is"
            f" {identity.distribution} {identity.version}"
        )


def integration_default(product: Product, cfg: dict) -> str:
    """The integration branch when the table names none: the product's rule, else the
    ``releases.branching``'s, else ``main`` (a product with no branching)."""
    if product.hooks.integration_default is not None:
        return product.hooks.integration_default(cfg)
    branching = product.branching.get(cfg.get("releases", {}).get("branching", ""))
    return branching.integration(cfg) if branching is not None else "main"


def resolve_doc(
    product: Product,
    doc: dict,
    *,
    root: Path | None = None,
    checkout: Checkout | None = None,
    lock_path: Path | None = None,
    profile_dir: Path | None = None,
    profile_doc: dict | None = None,
    on_github: bool | None = None,
    provisional: bool = False,
    where: str | None = None,
    quiet: bool = False,
) -> Resolved:
    """Resolve a parsed config file (DESIGN §4.4).

    ``root`` is the checkout's directory (in-repo profiles, the lock, origin); it
    defaults to ``checkout.root``. ``checkout`` feeds ``hooks.derive`` and names the
    checkout for the ``repo`` default (else ``[project].name``). ``profile_dir`` replaces
    the org profile's locked tree with a local checkout (``--profile-path``).
    ``profile_doc`` is the org profile's ``profile.toml`` read by the caller, and
    ``on_github`` the host rule's answer when the caller knows it: both for a committed
    state, whose profile and host may not be today's.

    ``provisional`` resolves the table over ``minimal`` in place of an org profile not
    locked yet (phase A): a module need that profile may meet is left to the full
    resolution (``_modules``).

    The deprecation warnings (a renamed key, a named snapshot, a per-major profile
    branch, DESIGN §16.D) are printed on stderr once per key and process, naming
    ``where`` (the config file; default ``identity.config_file``), and kept in
    ``Resolved.warnings``; ``quiet`` only keeps them, for a committed state that is not
    the one being worked on.
    """
    identity = product.identity
    if root is None and checkout is not None:
        root = checkout.root
    app = pyproject.tool_table(product, doc)
    if app is None:
        raise NotOptedIn(product)
    app_label = f"{where or identity.config_file} [tool.{identity.table}]"
    app, warnings = migrate(product, app, app_label)
    validate_app(product, app)
    name = app.get("profile", "minimal")

    layers: list[tuple[str, dict]] = []
    org_doc: dict | None = None
    profile_info = {"name": "", "source": "builtin", "rev": ""}
    if is_builtin(name):
        builtin_ref, builtin_label = name, f"{app_label} profile"
        stem, base = builtin_profile(product, name)
        profile_info["name"] = stem
    else:
        line = per_major_line(name, f"{app_label} profile")
        warnings += [line] if line else []
        if profile_doc is not None:
            org_doc, rev = profile_doc, ""
        else:
            if profile_dir is not None:
                directory, rev = profile_dir, ""
            elif root is None:
                raise ConfigError(
                    f"profile {name!r} needs the {product.identity.noun}'s directory"
                    " to be read"
                )
            else:
                directory, rev = org_profile_dir(product, name, root, lock_path)
            org_doc = read_profile_dir(directory, name)
        label = f"org:{name}@{rev}" if rev else f"org:{name}"
        org_doc, more = migrate(product, org_doc, f"profile {name}")
        warnings += more
        validate_profile(product, org_doc, f"profile {name}", org=True)
        check_requires(product, org_doc.get(identity.requires_key), f"profile {name}")
        builtin_ref, builtin_label = org_doc["extends"], f"profile {name} extends"
        stem, base = builtin_profile(product, builtin_ref)
        profile_info = {"name": org_doc["name"], "source": name, "rev": rev}
        layers.append((label, org_doc))
    snapshot = snapshot_lines(product, builtin_ref, builtin_label)
    warnings += ["\n".join(snapshot)] if snapshot else []
    validate_profile(product, base, f"built-in profile {stem}", org=False)
    layers.insert(0, (f"builtin:{stem}", base))
    layers.append(("app", app))

    sources: dict[str, str] = {}
    cfg: dict = {}
    meta = ("schema", "name", "description", "extends", identity.requires_key)
    for label, layer in layers:
        body = {k: v for k, v in layer.items() if k not in meta}
        cfg = _merge(cfg, body, label, sources)
    cfg["schema"] = app["schema"]
    for key in resolved_from_profile(product):
        cfg[key] = copy.deepcopy(org_doc.get(key, [])) if org_doc else []
    cfg = _fill_defaults(cfg, schema.defaults(product, PROFILE_SCHEMA))
    cfg = _fill_defaults(cfg, schema.defaults(product, APP_SCHEMA))
    cfg["profile"] = name

    org = cfg["org"]
    if not org.get("copyright-holder"):
        org["copyright-holder"] = org.get("publisher", "")
    if "integration-branch" not in cfg:
        cfg["integration-branch"] = integration_default(product, cfg)
    product.hooks.derive(cfg, checkout)
    unit = checkout.name if checkout is not None else pyproject.project_name(doc)
    repo_path, host = _repo(cfg, root, unit)
    if repo_path:
        cfg["repo"] = repo_path

    notices: list[str] = []
    github = host in (None, "github.com") if on_github is None else on_github
    modules = _modules(product, cfg, app, github, notices, provisional=provisional)
    if family_of(stem) == DEPLOYMENT and modules.get("releases"):
        raise ConfigError(
            f"profile {name!r} is a deployment project's (built on {stem}), which has"
            " no release flow: no release tool, tags or release branch; turn releases"
            " off"
        )
    if not quiet:
        for text in warnings:
            # A named snapshot's warning is several lines, printed together, once.
            lines = text.splitlines()
            warn(product, ("resolve", lines[0]), lines)
    return Resolved(
        cfg=cfg,
        modules=modules,
        profile=profile_info,
        sources=sources,
        repo_host=host,
        notices=notices,
        product=product,
        warnings=warnings,
        builtin=stem,
        builtin_ref=builtin_ref,
    )


def resolve(
    product: Product,
    config_path: Path,
    *,
    root: Path | None = None,
    lock_path: Path | None = None,
    profile_dir: Path | None = None,
    checkout: Checkout | None = None,
) -> Resolved:
    """Resolve the checkout whose config file is ``config_path``.

    Its text must spell the table the way the dev shell's line match finds it
    (``pyproject.check_opt_in_spelling``), so the shell and the tools never disagree on
    whether the checkout opted in. A missing file reads as empty (not opted in) when the
    product's config file is optional. ``root`` is the checkout's directory (in-repo
    profiles, the default lock ``root / "flake.lock"``, origin); it defaults to the
    config file's directory, which is the root when the file sits at it (§15.CR1).
    """
    root = root or config_path.resolve().parent
    if not product.identity.config_required and not config_path.exists():
        text = ""
    else:
        text = pyproject.read(config_path)
    doc = pyproject.parse(text, config_path)
    pyproject.check_opt_in_spelling(product, text, doc)
    try:
        where = config_path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        where = str(config_path)
    return resolve_doc(
        product,
        doc,
        root=root,
        checkout=checkout,
        lock_path=lock_path,
        profile_dir=profile_dir,
        where=where,
    )
