# Refuse to upload unless the operator named exactly one environment, both
# with -e and in BENCH_UPLOAD_ENV, so that a variable left over or
# "pio run -t upload" cannot flash variants one after the other.
# Also holds the check on the core revision used by use_pr_core.py.
import os
import shlex
import subprocess

PR_HEAD = "de46013b0b496862e8cb80ed66bea15badf46f33"


def core_problem(head, porcelain):
    if head != PR_HEAD:
        return "cores-pr is at %s, expected %s" % (head, PR_HEAD)
    if porcelain.strip():
        return "cores-pr is not clean"
    return None


def upload_problem(targets, pioenv, named, selected):
    """None if this run may go on. selected: the -e values of "pio run"."""
    targets = [str(t) for t in targets]
    if "nobuild" in targets:
        return "nobuild is refused: it could flash a stale image"
    if not any("upload" in t or t == "program" for t in targets):
        return None
    if pioenv.startswith("probe_"):
        return "%s is a link probe, never to be flashed" % pioenv
    if selected != [pioenv]:
        return "select exactly one environment with -e (got %s)" % selected
    if named != pioenv:
        return "set BENCH_UPLOAD_ENV=%s" % pioenv
    return None


def environments(argv):
    out, take = [], False
    for arg in argv:
        if take:
            out.append(arg)
            take = False
        elif arg in ("-e", "--environment"):
            take = True
        elif arg.startswith("--environment="):
            out.append(arg.split("=", 1)[1])
        elif arg.startswith("-e") and len(arg) > 2:
            out.append(arg[2:])
    return out


def pio_command():
    """Arguments of the "pio run" process above this one; [] if not found."""
    pid = os.getppid()
    for _ in range(4):
        out = subprocess.run(["ps", "-o", "ppid=,command=", "-p", str(pid)],
                             capture_output=True, text=True).stdout.split(None, 1)
        if len(out) != 2:
            break
        argv = shlex.split(out[1])
        if "run" in argv and any(os.path.basename(a) in ("pio", "platformio") for a in argv[:3]):
            return argv[argv.index("run") + 1:]
        pid = int(out[0])
    return []


if "Import" in globals():  # run by SCons
    from SCons.Script import COMMAND_LINE_TARGETS

    Import("env")  # noqa: F821
    selected = environments(pio_command())
    print("bench targets: %s, -e: %s" % ([str(t) for t in COMMAND_LINE_TARGETS], selected))
    problem = upload_problem(COMMAND_LINE_TARGETS, env["PIOENV"],
                             os.environ.get("BENCH_UPLOAD_ENV"), selected)
    if problem:
        print("upload refused: " + problem)
        env.Exit(1)
