"""python -m paneboard [--version | doctor | --port N ...]"""
import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
