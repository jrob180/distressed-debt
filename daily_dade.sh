#!/bin/zsh
set -e
cd "$(dirname "$0")"
if [ -f .env.dade ]; then set -a; source .env.dade; set +a; fi
python3 dade.py --pull --download --days "${DADE_DAYS:-5}"
python3 dade.py
python3 notes.py --rescore
echo "done $(date -u +%Y-%m-%dT%H:%M:%SZ)"
