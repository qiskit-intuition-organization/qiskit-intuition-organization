"""Build the Vercel Sandbox snapshot that learner code runs from.

The snapshot holds Python and the packages learner code may import, installed in
the venv that ``backend/core/vercel_sandbox.py`` runs, plus a warm matplotlib
font cache. Rebuild it when those packages change, then set the printed id as
``QI_SANDBOX_SNAPSHOT`` on the backend's Vercel project (Production) and redeploy.

Run from the repository root with a Vercel access token for the backend project:

    VERCEL_TOKEN=... VERCEL_TEAM_ID=team_... VERCEL_PROJECT_ID=prj_... \\
        .venv/bin/python scripts/build_sandbox_snapshot.py
"""

import sys
import time

from vercel.sandbox import NetworkPolicy, SandboxResources
from vercel.sandbox import sync as sandbox

sys.path.insert(0, ".")
from backend.core.vercel_sandbox import SANDBOX_MPLCONFIGDIR, SANDBOX_PYTHON  # noqa: E402

IMAGE = "vercel/sandbox/python:3.14"
VENV = SANDBOX_PYTHON.removesuffix("/bin/python")
# Keep in step with the versions the backend runs (uv.lock).
PACKAGES = ["numpy==2.5.4", "qiskit==2.6.1", "qiskit-aer==0.17.2", "matplotlib==3.11.2", "pylatexenc==2.11"]
WARM = (
    "import matplotlib; matplotlib.use('Agg'); import matplotlib.pyplot as plt; plt.figure(); "
    "import numpy, qiskit, qiskit_aer, sys; "
    "print(sys.version.split()[0], numpy.__version__, qiskit.__version__, qiskit_aer.__version__, matplotlib.__version__)"
)


def run(box, command, args, env=None):
    done = box.run_command(command, args, env=env, capture_output=True)
    if done.returncode:
        sys.exit(f"{command} {' '.join(args[:3])} failed:\n{done.stderr.decode()[-2000:]}")
    return done.stdout.decode().strip()


def main():
    started = time.perf_counter()
    with sandbox.create_sandbox(
        image=IMAGE, resources=SandboxResources(vcpus=2, memory=4096), execution_time_limit=900,
        network_policy=NetworkPolicy.allow_all(),  # only while installing; learner runs use deny_all
        destroy=False,  # destroying the builder would delete the snapshot taken from it
    ) as box:
        run(box, "python3", ["-m", "venv", VENV])
        run(box, f"{VENV}/bin/pip", ["install", "--quiet", "--no-cache-dir", *PACKAGES])
        run(box, "mkdir", ["-p", SANDBOX_MPLCONFIGDIR])
        print("installed:", run(box, SANDBOX_PYTHON, ["-c", WARM], env={"MPLCONFIGDIR": SANDBOX_MPLCONFIGDIR}))
        snapshot = box.snapshot(expiration=0)  # never expires; stops the sandbox
    print(f"done in {time.perf_counter() - started:.0f}s")
    print(f"QI_SANDBOX_SNAPSHOT={snapshot.id}")


if __name__ == "__main__":
    main()
