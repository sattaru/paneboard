"""Package data lookup (standard library only, Python 3.9+).

Works from a source checkout, an installed wheel and a zipapp/zip import without extracting anything to disk:
  path()        a real file path when the package lives on disk, else None
  get()         that path, or (inside a zip) an object with read_bytes()
  read_bytes()  the file's bytes either way
Only fixed names inside this package are looked up; nothing here takes a client-supplied path.
"""
import os

PKG = __name__.rpartition(".")[0] or "paneboard"
HERE = os.path.dirname(os.path.abspath(__file__))


def path(*parts):
    p = os.path.join(HERE, *parts)
    return p if os.path.isfile(p) else None


class _Res:
    """A package file that is not on disk (zip import). Same read_bytes() as importlib's Traversable."""

    def __init__(self, parts):
        self.parts = parts

    def read_bytes(self):
        try:
            from importlib.resources import files  # 3.9+
            t = files(PKG)
            for p in self.parts:
                t = t.joinpath(p)
            return t.read_bytes()
        except Exception:  # noqa: BLE001  (fallback: the zipimporter loader reads archive members directly)
            loader = globals().get("__loader__")
            return loader.get_data(os.path.join(HERE, *self.parts))

    def __repr__(self):
        return "<package resource %s>" % "/".join(self.parts)


def get(*parts):
    return path(*parts) or _Res(parts)


def read_bytes(*parts):
    p = path(*parts)
    if p:
        with open(p, "rb") as fh:
            return fh.read()
    return _Res(parts).read_bytes()


def static_dir():
    """Folder holding index.html when it is on disk, else None (zip import: serve the bytes instead)."""
    d = os.path.join(HERE, "static")
    return d if os.path.isfile(os.path.join(d, "index.html")) else None
