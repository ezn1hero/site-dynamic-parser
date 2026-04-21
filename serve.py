"""Локальный статический сервер с SPA-fallback.

Использование:
    python serve.py ./site/wellcoded.eu 8000

Если запрошенный путь не найден — отдаём index.html, чтобы клиентский роутер
отработал сам. Это критично для SPA (React/Vue/Svelte-роутеры), иначе переход
на /about при перезагрузке даёт 404.
"""

from __future__ import annotations

import os
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer


class SPAHandler(SimpleHTTPRequestHandler):
    root: str = "."

    def translate_path(self, path: str) -> str:
        # базовая трансляция уже учитывает self.directory
        real = super().translate_path(path)
        if os.path.isdir(real):
            idx = os.path.join(real, "index.html")
            if os.path.isfile(idx):
                return idx
        if not os.path.exists(real):
            fallback = os.path.join(self.root, "index.html")
            if os.path.isfile(fallback):
                return fallback
        return real

    def end_headers(self) -> None:
        # отключаем кеш, чтобы пересборка зеркала подхватывалась сразу
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


def main() -> None:
    root = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else ".")
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 8000
    if not os.path.isdir(root):
        print(f"[!] нет такой папки: {root}")
        sys.exit(1)

    SPAHandler.root = root
    handler = lambda *a, **kw: SPAHandler(*a, directory=root, **kw)
    print(f"serving {root} on http://127.0.0.1:{port}  (Ctrl+C чтобы выйти)")
    with ThreadingHTTPServer(("127.0.0.1", port), handler) as srv:
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
