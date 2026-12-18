#!/usr/bin/env bash
# Start a local RevBank on 127.0.0.1:2222 for development.
#   ./dev/revbank/up.sh            build and (re)start, keeps its data
#   ./dev/revbank/up.sh --reset    start again from the seed data
# Then point the server at it:
#   SNOEP_REVBANK=bank@127.0.0.1 SNOEP_REVBANK_PORT=2222 \
#   SNOEP_REVBANK_KEY=dev/revbank/keys/id_ed25519 python3 server/app.py
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
mkdir -p keys
[[ -f keys/id_ed25519 ]] || ssh-keygen -q -t ed25519 -N "" -C snoep-revbank-dev -f keys/id_ed25519
docker build -q -t snoep-revbank-dev . >/dev/null
docker rm -f snoep-revbank-dev >/dev/null 2>&1 || true
if [[ "${1:-}" == "--reset" ]]; then docker volume rm -f snoep-revbank-dev-data >/dev/null; fi
docker run -d --name snoep-revbank-dev -p 127.0.0.1:2222:22 \
  -v "$PWD/keys/id_ed25519.pub:/keys/id_ed25519.pub:ro" \
  -v snoep-revbank-dev-data:/home/bank snoep-revbank-dev >/dev/null
echo "RevBank dev on 127.0.0.1:2222. Try:"
echo "  ssh -i dev/revbank/keys/id_ed25519 -p 2222 bank@127.0.0.1 -- 3124480200488"
