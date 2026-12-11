# Hermes Agent reference source

- Source: <https://github.com/NousResearch/hermes-agent>
- Version followed: **v1.0.2** (released 2026-12-11), commit `750c82d8c6ea29fe0d431cd71d4baef86692eb64`
  (local `reference/hermes-agent` checkout currently at `v0.23.0` `2bd378ed`; `v1.0.2` diffs were fetched via GitHub API — fetch `v1.0.2` locally before running `scripts/hermes_changes.py v1.0.2 <new>`).
- License: MIT. Ported code keeps Hermes' copyright notice and names its source file in the
  header (see [NOTICE.md](../NOTICE.md)).
- Only for reading and comparing; it is not run or installed. About 330 MB, so it is **not
  committed** (see `.gitignore`).

## Get it

```bash
cd reference
git clone --depth 1 --branch v1.0.2 https://github.com/NousResearch/hermes-agent.git
```

## Upgrade

Follow [docs/upgrading-hermes.md](../docs/upgrading-hermes.md), then update the version and
commit above.
