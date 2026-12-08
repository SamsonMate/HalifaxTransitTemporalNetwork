#!/usr/bin/env bash
# Run from the GraphCompiler folder:  bash export_all.sh [days|weeks|profile ...]
# With no arguments it does all three. Output: <network_root>/Graphs/
set -euo pipefail

NET="${NET:-$HOME/School/ComplexNetworks/Project/Data/network}"   # = network_root in compiler.toml
PY="${PY:-.venv/bin/python}"
WHAT=("$@"); [ ${#WHAT[@]} -eq 0 ] && WHAT=(days weeks profile)

$PY -m transitnet compile
mapfile -t DAYS < <(ls "$NET/events" | sed 's/service_date=//' | sort)
FIRST=${DAYS[0]}; LAST=${DAYS[-1]}
echo "${#DAYS[@]} compiled days: $FIRST .. $LAST"

for w in "${WHAT[@]}"; do
  case $w in
    days)    # 1. every day: full per-traversal + pairs
      for d in "${DAYS[@]}"; do
        echo "== day $d"
        $PY scripts/export_gexf.py --from "$d" --to "$d"
        $PY scripts/export_gexf.py --from "$d" --to "$d" --aggregate
      done ;;
    weeks)   # 2. every Mon-Sun week: pairs
      MON=$(date -d "$FIRST -$(( $(date -d "$FIRST" +%u) - 1 )) days" +%F)
      while [[ ! "$MON" > "$LAST" ]]; do
        SUN=$(date -d "$MON +6 days" +%F)
        echo "== week $MON .. $SUN"
        $PY scripts/export_gexf.py --from "$MON" --to "$SUN" --aggregate
        MON=$(date -d "$MON +7 days" +%F)
      done ;;
    profile) # 3. average day, 30 s bins, all + clean
      echo "== average day"
      $PY scripts/export_daily_profile.py ;;
    *) echo "unknown: $w (use days, weeks, profile)"; exit 1 ;;
  esac
done
ls -lh "$NET/Graphs"
