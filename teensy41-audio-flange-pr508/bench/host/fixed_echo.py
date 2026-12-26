"""Check a case of a capture against a plain fixed echo, without any model.

    python3 -I fixed_echo.py CAPTURE CASE K [CASE K ...]
    python3 -I fixed_echo.py --self-test

The input x is read from the "passthru" case of the same capture (every case
restarts the same noise source). For each CASE, output samples y[n] are
compared with (x[n] + x[n-K]) / 2, truncated toward zero as in C, for
K <= n < min(len(x), len(y)). This script shares no code with reference.py and
does not validate the capture: run reference.py for that.

Exit code: 0 if no compared sample differs, 1 otherwise, 2 usage.
"""
import sys


def read_cases(text):
    cases, data = {}, None
    for line in text.splitlines():
        words = line.split()
        if not words:
            continue
        if words[0] == "CASE":
            name = dict(w.split("=", 1) for w in words[1:])["name"]
            if name in cases:
                raise ValueError("case %s twice" % name)
            data = cases[name] = []
        elif words[0] == "D" and data is not None:
            data.extend(int(w) for w in words[1:])
        elif words[0] == "ENDCASE":
            data = None
    return cases


def echo(x, n, k):
    total = x[n] + x[n - k]
    return total // 2 if total >= 0 else -((-total) // 2)


def check(cases, name, k):
    """Return (differing samples, compared samples)."""
    x, y = cases["passthru"], cases[name]
    end = min(len(x), len(y))
    if not 0 < k < end:
        raise ValueError("K=%d leaves nothing to compare" % k)
    return sum(y[n] != echo(x, n, k) for n in range(k, end)), end - k


def self_test():
    x = [((n * 7919) % 16384) - 8192 for n in range(1024)]
    y = [x[n] if n < 127 else echo(x, n, 127) for n in range(1024)]
    text = "".join("CASE name=%s\nD %s\nENDCASE\n"
                   % (name, " ".join(map(str, data)))
                   for name, data in (("passthru", x), ("echo", y)))
    cases = read_cases(text)
    good, bad = check(cases, "echo", 127), check(cases, "echo", 128)
    ok = good == (0, 897) and bad[0] > bad[1] // 2
    print("known good K=127: %d of %d differ" % good)
    print("known bad  K=128: %d of %d differ" % bad)
    print("self-test:", "passed" if ok else "FAILED")
    return 0 if ok else 1


def main(argv):
    if argv == ["--self-test"]:
        return self_test()
    if len(argv) < 3 or len(argv) % 2 == 0:
        print(__doc__)
        return 2
    with open(argv[0], encoding="ascii", errors="replace") as fh:
        text = fh.read()
    worst = 0
    try:
        cases = read_cases(text)
        for name, k in zip(argv[1::2], argv[2::2]):
            differ, total = check(cases, name, int(k))
            print("%s K=%s: %d of %d samples differ" % (name, k, differ, total))
            worst = max(worst, 1 if differ else 0)
    except (KeyError, ValueError) as err:
        print("cannot check:", repr(err))
        return 1
    return worst


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
