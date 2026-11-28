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


def _patch_rar_directory_entries():
    # ComicTagger 1.6.0b10: RarArchiver.get_filename_list() only drops entries
    # whose file_size is 0. Some old (RAR 1.5-era) archives store directory
    # entries with a bogus non-zero size, so the directory is listed as a file,
    # read_file() fails on it, and the whole cbr -> cbz export is aborted.
    from comicapi.archivers import rar

    original = rar.RarArchiver.get_filename_list

    def get_filename_list(self):
        names = original(self)
        rarc = self.get_rar_obj() if names else None
        if rarc is None:
            return names
        dirs = {item.filename for item in rarc.infolist() if item.is_dir()}
        if dirs:
            names = [n for n in names if n not in dirs]
            self._filename_list = names
        return names

    rar.RarArchiver.get_filename_list = get_filename_list


def main():
    _patch_language_lookup()
    _patch_rar_directory_entries()
    from comictaggerlib.main import main as ct_main
    ct_main()


if __name__ == '__main__':
    main()
