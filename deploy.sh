#!/bin/sh
# Обновить код с GitHub и пересобрать бота. Запуск на сервере: ./deploy.sh
set -e
cd "$(dirname "$0")"
git pull --ff-only
export GIT_COMMIT="$(git rev-parse --short HEAD)"
sudo GIT_COMMIT="$GIT_COMMIT" docker compose up -d --build
echo "Выложена версия $GIT_COMMIT"
