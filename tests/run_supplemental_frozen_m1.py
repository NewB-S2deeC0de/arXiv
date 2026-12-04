"""Run unchanged historical M1 gates without altering this checkout or production."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile

REVISION='768f065a270df66f0272be53da6ec561fa55cab3'
ROOT=Path(__file__).resolve().parents[1]

def main():
    with tempfile.TemporaryDirectory(prefix='supplemental-frozen-m1-') as directory:
        clone=Path(directory)/'code'
        subprocess.run(['git','clone','--quiet','--no-hardlinks','--no-checkout',str(ROOT),str(clone)],check=True)
        subprocess.run(['git','-C',str(clone),'checkout','--quiet','--detach',REVISION],check=True)
        env={**os.environ,'PYTHONPATH':str(clone/'src'),'PYTHONDONTWRITEBYTECODE':'1'}
        return subprocess.call([sys.executable,'-m','pytest','tests/test_report_preflight.py','tests/test_m1_report.py','tests/test_export.py','tests/test_metrics.py','-q'],cwd=clone,env=env)

if __name__=='__main__':raise SystemExit(main())
