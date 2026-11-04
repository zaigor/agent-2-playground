#!/usr/bin/env bash
# Memo 22: the Dinari paper study's daily reading. Run once per US trading day from the repo root,
# a few minutes before the regular session opens (9:30 ET), e.g. on a laptop set to Jerusalem time:
#   25 16 * * 1-5  cd /path/to/agent-2-playground && bash scripts/dinari_collect.sh >> data/dinari/collect.log 2>&1
# (16:25 Jerusalem is 9:25 ET while both are on daylight time; after the clocks change check the
# offset: the collector reads the book in any session and marks each reading with the session, so an
# early start is harmless, a late one loses readings). It polls the HyperCore book, the exchange quote
# (one of the keys in .env.example; without one the deviation stays empty) and HyperEVM gas every
# POLL seconds until 16:00 ET, appends to data/dinari/readings.jsonl, writes the report and commits
# the record. No money, no Dinari account: everything read is public or market data on your key.
set -u
cd "$(dirname "$0")/.."
export PYTHONUNBUFFERED=1
PY="$(command -v python3 || command -v python)"
POLL="${POLL:-45}"
date -u +"%Y-%m-%dT%H:%M:%SZ dinari collect"
"$PY" -m pm_scanner dinari --collect --until-close --poll "$POLL" --dir data/dinari
"$PY" -m pm_scanner dinari --report --dir data/dinari
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  git pull -q --no-rebase || echo "dinari: pull failed; the record is committed locally"
  git add data/dinari >/dev/null 2>&1
  git commit -q -m "dinari: $(date -u +%Y-%m-%d) readings and report" && git push -q || echo "dinari: nothing to commit or push failed"
fi
