#!/usr/bin/env bash
# Publish the Open-Meteo archive to the orphan branch archive-openmeteo (one force-pushed commit,
# docs/openmeteo_archive.md). Run only from GitHub Actions with contents: write.
# Usage: tools/publish_openmeteo_archive.sh ARCHIVE_DIR
set -euo pipefail
src="${1:?usage: publish_openmeteo_archive.sh ARCHIVE_DIR}"
repo="https://x-access-token:${GITHUB_TOKEN}@github.com/${GITHUB_REPOSITORY}.git"
d="$(mktemp -d)"
cp "$src"/manifest.json "$d/"
for k in hf runs; do [ -d "$src/$k" ] && cp -r "$src/$k" "$d/"; done
cat > "$d/README.md" <<EOT
# Архив на прогнози от Open-Meteo

Прогнози на IFS HRES 9 km, ICON-EU и GFS по точки за LBSF, LBBG, LBWN, LBPD и LBGO, за всички проекти: Historical Forecast от 2022 (\`hf/\`) и отделни прогони с реален срок (\`runs/\`), с околност 3×3 за октомври–април (\`nb/\`). Формат: docs/openmeteo_archive.md в основния клон на fogNowcast.

> **Изследване, не за оперативна употреба.** Личен проект, не е официален продукт на сертифициран доставчик.

Weather data by Open-Meteo.com (https://open-meteo.com/), CC BY 4.0.
EOT
cd "$d"
git init -q
git checkout -q -b archive-openmeteo
git add -A
git -c user.name="fogNowcast Actions" -c user.email="actions@users.noreply.github.com" \
  commit -q -m "Open-Meteo archive"
git push -q -f "$repo" archive-openmeteo
echo "published archive-openmeteo"
