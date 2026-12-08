# Synthetic dashboard demo

The demo shows 12 weeks of deterministic synthetic activity, with model names
selected from the bundled price catalog. The generator constructs provider-neutral
snapshots in memory, validates and ingests them into a temporary SQLite database,
normalizes ingestion timestamps and identifiers for reproducibility, and removes
the database automatically. It uses no provider files.

Regenerate and verify the self-contained dashboard:

```bash
uv run python docs/demo/generate.py
uv run pytest tests/test_demo.py
```

`dashboard.png` and `dashboard-dark.png` are 1440×900 light- and dark-mode Chromium
captures of `dashboard.html`, not independent mockups. They can be refreshed on a
workstation with Playwright and Chromium runtime dependencies installed:

```bash
for scheme in light dark; do
  suffix=""; [ "$scheme" = dark ] && suffix=-dark
  npx --yes playwright@1.62.1 screenshot \
    --viewport-size="1440,900" --color-scheme="$scheme" \
    --wait-for-selector="#conversationCount" --wait-for-timeout=500 \
    "file://$PWD/docs/demo/dashboard.html" "docs/demo/dashboard$suffix.png"
done
```

The Python build contract excludes the whole `docs/` tree, tests, and repository-only
assets from both wheels and source distributions.
