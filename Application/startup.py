"""Start and dismiss the separate loading screen process."""
import os
import select
import subprocess
import sys
from pathlib import Path


class StartupScreenProcess:
    def __init__(self, process):
        """Keep a handle to the loading screen's subprocess."""
        self.process = process

    def close(self):
        """Dismiss the loading screen by closing its stdin, escalating to terminate and kill if it does not exit in time."""
        if self.process is None:
            return
        process, self.process = self.process, None
        if process.stdin:
            process.stdin.close()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            print("Startup screen did not close; stopping it.", file=sys.stderr)
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                process.wait()
        if process.stdout:
            process.stdout.close()


def start_startup_screen():
    """Spawn the loading screen in its own process and wait for its READY
    handshake, so the animation keeps running while the shell starts.
    Returns None when the screen could not be started.
    """
    if sys.platform != "linux":
        raise SystemExit(
            "Titans Shell requires Linux. Start it in a Linux desktop session; "
            "Arch Linux with pacman is the supported setup."
        )
    root = Path(__file__).resolve().parent.parent
    try:
        process = subprocess.Popen(
            [sys.executable, "-m", "Application.ui.startup_screen"],
            cwd=root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
    except OSError as error:
        print(f"Could not start the loading screen: {error}", file=sys.stderr)
        return None

    screen = StartupScreenProcess(process)
    try:
        ready, _, _ = select.select([process.stdout], [], [], 8)
        if not ready or os.read(process.stdout.fileno(), 6) != b"READY\n":
            print("The loading screen did not become ready; continuing without it.", file=sys.stderr)
            screen.close()
            return None
    except OSError as error:
        print(f"Could not initialize the loading screen: {error}", file=sys.stderr)
        screen.close()
        return None
    return screen
