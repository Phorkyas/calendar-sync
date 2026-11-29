#!/usr/bin/env python3
"""Thin entry point so the tool can run as ``python sync.py ...``."""

import sys

from calendar_sync.cli import main

if __name__ == "__main__":
    sys.exit(main())
