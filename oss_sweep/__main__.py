import sys

if sys.version_info < (3, 13):
    print("OSS Sweep requires Python 3.13 or newer. Select a supported interpreter or activate its virtual environment, then retry.", file=sys.stderr)
    raise SystemExit(2)

from .cli import main

raise SystemExit(main())
