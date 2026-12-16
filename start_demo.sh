#!/bin/bash
# The Wheel - Live Demo Startup Script
set -e

echo "🎯 The Wheel - Live GitHub & Gemini Research Engine"
echo "==================================================="

# Prefer active python3; fall back to local venv only if usable on this OS
PYTHON_BIN="$(command -v python3 || true)"
if [ -z "$PYTHON_BIN" ]; then
    echo "❌ python3 not found. Please install Python 3.11+."
    exit 1
fi

PORT="${PORT:-5000}"
echo "🚀 Starting The Wheel API & Web UI on http://localhost:${PORT}..."
exec "$PYTHON_BIN" api_server.py
