"""Is the comic library reachable right now?

The library (DESTINATION_DIR) often lives on a network share, such as /Volumes/<share> on macOS.
When that share is not mounted, a rescan finds no files and turns every Downloaded issue into
Archived, and creating a series folder can put comics on the local disk under an empty mount
point. Callers ask library_unavailable() first and leave things alone when it gives a reason.
"""

import os

import mylar


def _volume_of(path):
    """The /Volumes/<name> folder a macOS path sits on, or None for any other path."""
    parts = os.path.abspath(path).split(os.sep)
    if len(parts) > 2 and parts[0] == '' and parts[1] == 'Volumes' and parts[2]:
        return os.sep + os.path.join('Volumes', parts[2])
    return None


def _inside(path, root):
    path = os.path.normcase(os.path.abspath(path))
    root = os.path.normcase(os.path.abspath(root))
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def library_unavailable(path=None, expect_content=False):
    """Return why the library (or path in it) cannot be used now, or None when it can.

    path: the folder about to be used; the library folder itself when None.
    expect_content: the library should already hold comics (true for a rescan of a series), so
    an empty library folder means an unmounted share whose empty mount point is left behind.
    """
    dest = getattr(mylar.CONFIG, 'DESTINATION_DIR', None) if mylar.CONFIG is not None else None
    target = path or dest
    if not target:
        return None

    volume = _volume_of(target)
    if volume is not None and not os.path.ismount(volume):
        return '%s is not mounted' % volume

    if dest and _inside(target, dest):
        dest = os.path.abspath(dest)
        if not os.path.isdir(dest):
            return 'the library folder %s is not there' % dest
        if expect_content:
            try:
                with os.scandir(dest) as entries:
                    empty = not any(True for _ in entries)
            except OSError as e:
                return 'the library folder %s cannot be read (%s)' % (dest, e)
            if empty:
                return 'the library folder %s is empty' % dest
    return None
