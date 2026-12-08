#!/usr/bin/env bash
# Clone the reference repos into reference/ (git-ignored), pinned to the commits
# docs/mapping-analysis.md was written against. Safe to re-run: existing clones are skipped.
#   flowline-pwc-demo  - the PowerCenter XML export (converter input, e2e test)
#   jaffle-shop        - seed CSVs loaded as RAW tables + models to compare against (e2e test)
#   jaffle_shop_duckdb - dbt + DuckDB project layout, reference only
set -euo pipefail

cd "$(dirname "$0")/.."
mkdir -p reference

fetch() {  # name url sha
  local dir="reference/$1"
  if [ -d "$dir/.git" ]; then
    echo "skip  $1 (already present)"
    return
  fi
  echo "fetch $1 @ ${3:0:7}"
  git init -q "$dir"
  git -C "$dir" remote add origin "$2"
  git -C "$dir" fetch -q --depth 1 origin "$3"
  git -C "$dir" checkout -q FETCH_HEAD
}

fetch flowline-pwc-demo  https://github.com/infinitelambda/flowline-pwc-demo 550a222cf73ecca3bd423b1f5770461914889615
fetch jaffle-shop        https://github.com/dbt-labs/jaffle-shop             5beb145b00f5465ec759cfcdd9745e858818cf95
fetch jaffle_shop_duckdb https://github.com/dbt-labs/jaffle_shop_duckdb      20cc904370818ceab08cf19f8fd196e9e81def88
