#!/usr/bin/env python3
"""Command-line entry point of the indexing pipeline. See DESIGN.md."""
import sys

from indexer.runner import main

if __name__ == "__main__":
    sys.exit(main())
