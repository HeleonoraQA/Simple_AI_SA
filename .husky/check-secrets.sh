#!/usr/bin/env sh
# Общая проверка запрещённых путей (читает список файлов из stdin).
# Запрещено: .env, .env.*, *.key, *.pem, содержимое secrets/ на любой вложенности.
set -eu

bad=0
while IFS= read -r file; do
  file=$(printf '%s' "$file" | tr -d '\r')
  [ -n "$file" ] || continue
  case "$file" in
    .env|.env.*|*.env|*.env.*|*.key|*.pem|secrets/*|*/secrets/*)
      echo "✖ Запрещённый файл в коммите/пуше: $file" >&2
      bad=1
      ;;
  esac
done

if [ "$bad" -ne 0 ]; then
  echo "  Секреты и чувствительные файлы (.env, .env.*, *.key, *.pem, secrets/) коммитить нельзя." >&2
  exit 1
fi
exit 0
