"""Check tracked Python, shell and browser JavaScript syntax without running it."""

import os
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]


def check_source():
    tracked = subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT).split(b'\0')
    checked = 0
    for entry in filter(None, tracked):
        relative = Path(os.fsdecode(entry))
        path = ROOT / relative
        if path.is_symlink() or not path.is_file():
            continue
        if path.suffix == '.py':
            compile(path.read_bytes(), str(relative), 'exec')
        elif path.suffix == '.mjs' or (relative.parts[0] == 'apps' and path.suffix == '.js'):
            with path.open('rb') as source:
                result = subprocess.run(['node', '--check', '--input-type=module'], stdin=source)
            if result.returncode:
                raise SystemExit(f'JavaScript syntax check failed for {str(relative)!r}.')
        else:
            with path.open('rb') as source:
                header = source.readline(256).rstrip()
            if path.suffix != '.sh' and not (header.startswith(b'#!') and header.endswith(b'bash')):
                continue
            subprocess.run(['bash', '-n', str(path)], check=True)
        checked += 1
    print(f'Checked syntax in {checked} tracked source files.')


if __name__ == '__main__':
    check_source()
