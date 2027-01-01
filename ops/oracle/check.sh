#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
dc=(docker compose -p hl-oci-check -f backend.yml -f test.yml)
trap '"${dc[@]}" down -v' EXIT
"${dc[@]}" up -d --wait --build --wait-timeout 180
for path in health api/v1/ready battles cases; do
    curl -fsS --max-time 15 "http://127.0.0.1:18105/$path" -o /dev/null
done
"${dc[@]}" exec -T backend node -e '
const ws=new (require("ws"))("ws://127.0.0.1:8080")
const deadline=setTimeout(()=>process.exit(1),5000)
ws.on("open",()=>{clearTimeout(deadline);ws.close()})'
