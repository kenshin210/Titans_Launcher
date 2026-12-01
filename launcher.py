"""Compatibility entry point for existing Titans Launcher shortcuts."""

import runpy
import sys

sys.dont_write_bytecode = True

if __name__ == "__main__":
    runpy.run_module("Application.shell", run_name="__main__")
else:
    from Application.shell import *
