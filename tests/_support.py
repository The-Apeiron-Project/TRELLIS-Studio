"""Temporary Studio storage for standalone regression tests."""

from contextlib import contextmanager
from functools import partial
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.staticfiles import StaticFiles


@contextmanager
def isolated_workspace(name):
    with TemporaryDirectory(prefix=f'trellis-test-{name}-') as directory:
        root = Path(directory)
        paths = {
            'TRELLIS_OUTPUT_DIR': str(root / 'outputs'),
            'TRELLIS_TRASH_DIR': str(root / 'trash'),
            'TRELLIS_EXPORT_DIR': str(root / 'exports'),
            'TRELLIS_STATE_DIR': str(root / 'state'),
            'TRELLIS_PROFILES_FILE': str(root / 'profiles.json'),
        }
        # Backend tests mount the UI but never serve it. Check static paths on first request.
        static_files = partial(StaticFiles, check_dir=False)
        with patch.dict(os.environ, paths), patch('fastapi.staticfiles.StaticFiles', static_files):
            try:
                yield root
            finally:
                # Windows requires closing the worker log before removing the temporary files.
                log = getattr(sys.modules.get('app'), 'LOG_HANDLE', None)
                if log is not None:
                    log.close()
