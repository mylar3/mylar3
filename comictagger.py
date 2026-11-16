"""Launch the installed ComicTagger for Mylar.

ComicTagger is no longer bundled; it is a pinned dependency in requirements.txt.
Mylar runs this file as a subprocess (see mylar/cmtagmylar.py) instead of the
``comictagger`` console script so it always uses the same interpreter as Mylar,
and so the small compatibility patches below are applied before CT starts.

Keep patches here minimal and remove each one once upstream fixes it.
"""
import os
import sys

# This file lives in Mylar's program dir, which Python puts first on sys.path.
# Drop it so nothing in Mylar's tree can shadow ComicTagger's own packages.
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.curdir) != _HERE]


def _patch_language_lookup():
    # ComicTagger 1.6.0b10: comicapi.utils.get_language_from_iso() raises
    # KeyError for None/unknown codes. The ComicBookInfo (CBI/"CBL") writer
    # calls it unconditionally, so tagging any comic without a language crashes.
    from comicapi import utils

    original = utils.get_language_from_iso

    def get_language_from_iso(iso):
        if not iso:
            return None
        try:
            return original(iso)
        except KeyError:
            return None

    utils.get_language_from_iso = get_language_from_iso


def main():
    _patch_language_lookup()
    from comictaggerlib.main import main as ct_main
    ct_main()


if __name__ == '__main__':
    main()
