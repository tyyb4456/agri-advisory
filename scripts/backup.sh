#!/usr/bin/env bash
# Backs up the database of the running stack and proves that the file can be restored.
#
#   bash scripts/backup.sh /d/agri-advisor-backups
#
# The file holds farmers' data: keep the folder private and outside the project.
# Delete old files yourself. They also hold people whose data was erased later.
set -euo pipefail
export MSYS_NO_PATHCONV=1      # Git Bash on Windows must not change container paths
umask 077

[ $# -eq 1 ] || { echo "Give one folder, for example: bash scripts/backup.sh /d/agri-advisor-backups"; exit 2; }
here=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$1"
folder=$(cd "$1" && pwd)
case "$folder/" in "${here%/scripts}"/*) echo "Choose a folder outside the project."; exit 2;; esac

file="$folder/agri-$(date +%Y-%m-%d-%H%M%S).dump"
trap 'rm -f "$file.partial"' EXIT
docker compose exec -T postgres pg_dump -U postgres -Fc agri_advisory > "$file.partial"
bash "$here/check_backup.sh" "$file.partial"
mv "$file.partial" "$file"
echo "The backup is $file"
