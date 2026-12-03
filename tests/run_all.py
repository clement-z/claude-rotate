"""Run every test file in this directory: python3 tests/run_all.py"""
import os
import subprocess
import sys
from pathlib import Path

# Memory-pressure shedding reads this process's own cgroup: a busy container must not
# turn large test requests into 503s. Tests that check it turn it on themselves.
os.environ.setdefault("CLAUDE_ROTATE_MEMORY_SHED_PERCENT", "0")
failed = []
for f in sorted(Path(__file__).parent.glob("test_*.py")):
    print(f"=== {f.name} ===")
    if subprocess.run([sys.executable, str(f)]).returncode != 0:
        failed.append(f.name)
    print()

if failed:
    sys.exit(f"FAILED: {', '.join(failed)}")
print("all test files passed")
