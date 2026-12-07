"""Retired walkthrough entry point; see the current executable syllabus."""

import sys

if __name__ == "__main__":
    print(
        "This legacy exercise is withdrawn: its outputs did not establish Runtime behavior. "
        "Run python walkthroughs/run.py --help and follow walkthroughs/README.md.",
        file=sys.stderr,
    )
    raise SystemExit(2)
