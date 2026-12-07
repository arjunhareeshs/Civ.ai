#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if command -v wslpath >/dev/null 2>&1; then
  WIN_ROOT="$(wslpath -w "$ROOT")"
elif command -v cygpath >/dev/null 2>&1; then
  WIN_ROOT="$(cygpath -w "$ROOT")"
else
  WIN_ROOT="$ROOT"
fi

powershell.exe -NoProfile -Command "
  Start-Process powershell -WorkingDirectory '$WIN_ROOT\\backend' -ArgumentList '-NoExit', '-Command', '.\\.venv\\Scripts\\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000 --log-level info'
  Start-Process powershell -WorkingDirectory '$WIN_ROOT\\voice'   -ArgumentList '-NoExit', '-Command', '\$env:BOLSEVA_API_URL=\"http://127.0.0.1:8000\"; \$env:VOICE_LOAD_THRESHOLD=\"0.999\"; .\\.venv\\Scripts\\python.exe agent.py start'
  Start-Process powershell -WorkingDirectory '$WIN_ROOT\\frontend' -ArgumentList '-NoExit', '-Command', 'npm run dev'
"

echo "Launched 3 terminals:"
echo "  Frontend: http://127.0.0.1:5173"
echo "  Logs:     http://127.0.0.1:5173/logs"
echo "  Backend:  http://127.0.0.1:8000"
