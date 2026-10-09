import os
from pathlib import Path
import signal
import sys


child = os.fork()
if child == 0:
    os._exit(0)


def stop(signum, frame):
    os.waitpid(child, 0)
    sys.exit(0)


os.setpgid(0, 0)
signal.signal(signal.SIGTERM, stop)
os.waitid(os.P_PID, child, os.WEXITED | os.WNOWAIT)
Path(sys.argv[1], "holder.pid").write_text(str(os.getpid()))
signal.pause()
