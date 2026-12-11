#!/bin/sh
# Ежедневный бэкап базы. Добавь в cron:  0 4 * * * /path/to/anxiety-diary/backup.sh
cd "$(dirname "$0")"
mkdir -p backups
docker compose exec -T app python -c "import sqlite3;s=sqlite3.connect('/data/diary.db');d=sqlite3.connect('/data/backup.db');s.backup(d);d.close()"
mv data/backup.db "backups/diary-$(date +%F).db"
find backups -name 'diary-*.db' -mtime +30 -delete
