#!/bin/sh
# Starts ytwrap on Linux and macOS. Any arguments are passed along:
#   ./start.sh get https://... --audio mp3
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
for python in python3 python3.14 python3.13 python3.12 python3.11 python3.10 python3.9 python; do
  if command -v "$python" >/dev/null 2>&1 &&
     "$python" -c 'import sys; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1; then
    exec "$python" "$here/ytwrap.py" "$@"
  fi
done
echo "ytwrap needs Python 3.9 or newer." >&2
if [ "$(uname)" = Darwin ]; then
  echo "Get it from https://www.python.org/downloads/ or run: brew install python" >&2
else
  echo "Install python3 with your package manager, for example: sudo apt install python3" >&2
fi
exit 1
