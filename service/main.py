"""Entry point used by server.js: python main.py PORT [--parent PID]"""
import os
import sys
import threading
import time

import uvicorn


def wait_for_exit(pid):
    if sys.platform == "win32":
        import ctypes
        kernel = ctypes.WinDLL("kernel32")
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if handle:
            kernel.WaitForSingleObject(ctypes.c_void_p(handle), 0xFFFFFFFF)
        return
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(1)


def exit_with_parent(pid):
    """Stop when server.js does. (Blocking on stdin instead deadlocks library imports on Windows.)"""
    wait_for_exit(pid)
    server.should_exit = True
    time.sleep(5)
    os._exit(0)


if __name__ == "__main__":
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    server = uvicorn.Server(uvicorn.Config("app:app", host=os.environ.get("FC_HOST", "127.0.0.1"),
                                           port=int(sys.argv[1]) if len(sys.argv) > 1 else 8090,
                                           log_level="warning"))
    if "--parent" in sys.argv:
        pid = int(sys.argv[sys.argv.index("--parent") + 1])
        threading.Thread(target=exit_with_parent, args=(pid,), daemon=True).start()
    server.run()
