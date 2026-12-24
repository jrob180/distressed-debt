#!/bin/zsh
# Copy the current page and data into the Vercel folder and publish it to the public site.
set -e
cd "$(dirname "$0")"; D=deploy/nyc-distress-map
python3 cites.py; python3 notes.py --rescore "$@"
# notes.py is Miami-Dade only; do not restore multi-county caches
cp index.html notes.html notes.js data.js $D/; mkdir -p $D/cites; rsync -a --delete cites/ $D/cites/
cd $D; vercel deploy --prod --yes >/dev/null; echo https://nyc-distress-map.vercel.app/notes.html
