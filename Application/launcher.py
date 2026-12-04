"""Compatibility module for existing Titans Launcher sessions."""

import runpy

if __name__ == "__main__":
    runpy.run_module("Application.shell", run_name="__main__")
else:
    from Application.shell import *
