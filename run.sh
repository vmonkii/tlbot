#!/usr/bin/env bash
# One-click launcher for Linux / macOS.
# Creates a venv (if missing), installs dependencies, and starts the bot.

set -e
cd "$(dirname "$0")"

PYTHON="${PYTHON:-python3}"

if [ ! -d ".venv" ]; then
    echo ">>> Creating virtual environment (.venv)"
    "$PYTHON" -m venv .venv
fi

# shellcheck disable=SC1091
source .venv/bin/activate

echo ">>> Upgrading pip"
python -m pip install --upgrade pip --quiet

echo ">>> Installing dependencies"
python -m pip install -r requirements.txt --quiet

if [ ! -f ".env" ]; then
    echo "!!! Missing .env file. Copy .env.example to .env and fill it in."
    exit 1
fi

echo ">>> Launching bot"
python main.py
