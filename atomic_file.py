"""Durable, owner-only writes for private deployment state."""

import os
import tempfile
from pathlib import Path


def write_atomic(path, text, *, create_only=False):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False) as output:
        try:
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
            if create_only:
                os.link(output.name, path)  # Do not replace an account another process just set up.
            else:
                os.replace(output.name, path)
        finally:
            Path(output.name).unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
