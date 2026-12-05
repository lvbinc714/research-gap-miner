#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

mkdir -p build data

if [ ! -x build/pdftext ] || [ tools/pdftext.swift -nt build/pdftext ]; then
  echo "[run] 编译 PDFKit 辅助程序 tools/pdftext.swift ..."
  swiftc -O tools/pdftext.swift -o build/pdftext
fi

echo "[run] 启动研究缺口挖掘助手 MVP：http://127.0.0.1:${APP_PORT:-8080}"
exec python3 server.py
