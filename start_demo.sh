#!/bin/bash
# The Wheel - Live Demo Startup Script
set -e

echo "🎯 The Wheel - Live GitHub & Gemini Research Engine"
echo "==================================================="

# Use the active environment or the project environment before system Python.
if [ -n "${VIRTUAL_ENV:-}" ] && [ -x "$VIRTUAL_ENV/bin/python3" ]; then
    PYTHON_BIN="$VIRTUAL_ENV/bin/python3"
elif [ -x "venv/bin/python3" ]; then
    PYTHON_BIN="venv/bin/python3"
else
    PYTHON_BIN="$(command -v python3 || true)"
fi
if [ -z "$PYTHON_BIN" ]; then
    echo "❌ python3 not found. Please install Python 3.11+."
    exit 1
fi

PORT="${PORT:-5000}"
echo "🚀 Starting The Wheel API & Web UI on http://localhost:${PORT}..."
exec "$PYTHON_BIN" api_server.py
