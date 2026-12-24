"""Load the service modules while the main thread initializes Qt libraries."""
import importlib
import threading
import sys

if __name__ == "__main__":
    worker = threading.Thread(target=importlib.import_module, args=("core.launcher",))
    worker.start()
    from PyQt6 import QtWidgets  # noqa: F401
    worker.join()
    from core.desktop_app import main

    sys.exit(main())
