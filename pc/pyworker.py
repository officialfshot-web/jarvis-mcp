"""Persistent Python for Jarvis UI steps on the PC: keeps pyautogui/uiautomation loaded, so a step costs
~0.1 s instead of 1-2.5 s of `py -c` startup. POST base64 code to 127.0.0.1:8769 with header X-Key (from
pyworker.key); it runs the code and returns stdout+stderr, with the exit code in header X-Exit.
Started on demand by free_task's pyui(); a second copy exits at once because the port is taken."""
import base64, contextlib, io, os, secrets, traceback
from http.server import BaseHTTPRequestHandler, HTTPServer

import pyautogui, pygetwindow  # noqa: F401  preloading these is the whole point
try:
    import uiautomation  # noqa: F401
except Exception:
    pass

D = os.path.join(os.environ["USERPROFILE"], "jarvis")
KEY = secrets.token_hex(16)


class Step(BaseHTTPRequestHandler):
    def do_POST(self):
        # secret custom header: a web page can't send it (CORS preflight), so it can't make us run code
        if self.headers.get("X-Key") != KEY:
            self.send_response(403)
            self.end_headers()
            return
        code = base64.b64decode(self.rfile.read(int(self.headers["Content-Length"])))
        buf, rc = io.StringIO(), 0
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                exec(compile(code, "<step>", "exec"), {"__name__": "__step__"})
            except SystemExit as e:
                rc = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
                if isinstance(e.code, str):
                    print(e.code)
            except BaseException:
                traceback.print_exc()
                rc = 1
        out = buf.getvalue().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("X-Exit", str(rc))
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    srv = HTTPServer(("127.0.0.1", 8769), Step)  # raises if a worker already runs: this copy just exits
    with open(os.path.join(D, "pyworker.pid"), "w") as f:
        f.write(str(os.getpid()))
    with open(os.path.join(D, "pyworker.key"), "w") as f:
        f.write(KEY)
    srv.serve_forever()  # one step at a time, like the old one-process-per-step path
