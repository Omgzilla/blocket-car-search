#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
VENV="${VENV:-venv}"
PY="$VENV/bin/python"
PIP="$VENV/bin/pip"
if [[ ! -x "$PY" ]]; then
python3 -m venv "$VENV"
"$PIP" install -r requirements.txt
fi
exec "$PY" blocket_cars.py --make Volvo --model V40 --model "V40 Cross Country" --model S40 --model S60 --model "S60 Cross Country" --year-min 2015 --year-max 2025 --price-min 10000 --price-max 140000 --mileage-min 3000 --mileage-max 15000 --outfile output/volvo.csv --all