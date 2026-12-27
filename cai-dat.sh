#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
VENV="$HOME/.local/share/server-1-cham/venv"
PY="$VENV/bin/python"

# Cài vào môi trường Python riêng để không đụng hệ thống (PEP 668).
if [ ! -x "$PY" ]; then
  echo "Đang tạo môi trường Python riêng..."
  if ! python3 -m venv "$VENV"; then
    echo "Không tạo được venv. Cài gói python3-venv rồi chạy lại script này."
    exit 1
  fi
fi

if ! "$PY" -c "import PIL" >/dev/null 2>&1; then
  echo "Đang cài thư viện cần thiết..."
  "$PY" -m pip install -r "$DIR/requirements.txt"
fi
"$PY" -c "import PIL"

chmod +x "$DIR/app_ctk.py" 2>/dev/null || true

mkdir -p "$HOME/.local/share/applications"
"$PY" - "$DIR" "$PY" "$HOME/.local/share/applications/server-1-cham.desktop" <<'PY'
import sys
from pathlib import Path

project_dir, python_exe, desktop_path = sys.argv[1:4]
script = str(Path(project_dir) / "app_ctk.py")
icon = str(Path(project_dir) / "icons" / "server.png")


def quote(value):
    escaped = (value.replace("\\", "\\\\")
               .replace('"', '\\"')
               .replace("`", "\\`")
               .replace("$", "\\$"))
    return f'"{escaped}"'


content = (
    "[Desktop Entry]\n"
    "Type=Application\n"
    "Name=Server 1 Chạm\n"
    "Comment=Bật server local bằng một nút bấm\n"
    f"Exec={quote(python_exe)} {quote(script)}\n"
    f"Path={project_dir}\n"
    f"Icon={icon}\n"
    "Terminal=false\n"
    "Categories=Development;\n"
    "StartupNotify=true\n"
)
Path(desktop_path).write_text(content, encoding="utf-8")
PY
echo "Xong. Tìm 'Server 1 Chạm' trong menu ứng dụng."
