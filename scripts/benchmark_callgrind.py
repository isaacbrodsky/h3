#!/usr/bin/env python3
# Copyright 2026 Uber Technologies, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Compares the instructions each benchmark case executes in two revisions.

    scripts/benchmark_callgrind.py BASE [HEAD]

BASE and HEAD are git revisions. Without HEAD, the working tree is compared
against BASE, uncommitted changes included.

For both revisions the library is built with identical compiler flags. The
benchmark programs themselves come from the current working tree. Both are
run once under Valgrind's Callgrind.

Callgrind counts instructions executed between the benchmarkCaseBegin and
benchmarkCaseEnd markers of benchmark.h. (Not clock timing.) Instruction
counts indicate that a change in code happens, and can show that it is
algorithmically performing less work. That said, instruction counts do NOT
prove a branch is faster or slower. Other effects such as cache, branch
prediction, and the speed of instructions can still dominate.

Counts are only comparable between two builds made on the same machine with
the same C library, etc.

In practice this is Linux only. This script requires Python 3.8 (no extra
deps).
"""

import argparse
import concurrent.futures
import contextlib
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JOBS = os.cpu_count() or 1

# An instruction count that changes by this many percent is flagged.
THRESHOLD = 1.0
# Under Callgrind each case runs its iterations divided by this. The count per
# iteration does not depend on it.
DIVISOR = 10
# As CMake's Release flags. Debug information does not change the code.
FLAGS = ["-O3", "-DNDEBUG", "-g"]
CMAKE_OPTIONS = ["-DCMAKE_BUILD_TYPE=Release", "-DCMAKE_C_FLAGS=-g"] + [
    f"-D{option}=OFF"
    for option in (
        "BUILD_SHARED_LIBS BUILD_TESTING BUILD_BENCHMARKS BUILD_FILTERS "
        "BUILD_GENERATORS BUILD_FUZZERS ENABLE_DOCS ENABLE_FORMAT ENABLE_LINTING"
    ).split()
]
# A result line of benchmark.h, in its original format or in the Go benchmark
# format: the name of the case and its number of iterations.
RESULT_LINE = re.compile(
    r"^\s*-- (\S+): \S+ microseconds per iteration \((\d+) iterations\)"
    r"|^Benchmark(\S+)\s+(\d+)\s"
)


class BenchmarkError(Exception):
    """A step failed in a way the user has to act on."""


def log(message):
    print(message, file=sys.stderr, flush=True)


def run(command, **kwargs):
    """Runs a command and returns its output; raises if it fails."""
    command = [str(part) for part in command]
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        **kwargs,
    )
    if result.returncode != 0:
        raise BenchmarkError(
            "command failed: {}\n{}{}".format(
                " ".join(command), result.stdout[-2000:], result.stderr[-4000:]
            )
        )
    return result.stdout


def require_tools(*tools):
    tools = ("git", "cmake", "tar") + tools
    missing = [tool for tool in tools if shutil.which(tool) is None]
    if missing:
        raise BenchmarkError("not found on PATH: " + ", ".join(missing))


class Side:
    """One of the two revisions being compared, and what is built from it."""

    def __init__(self, label, revision, out):
        self.label = label  # "base" or "head"
        self.revision = revision  # None for the working tree
        self.source = out / ("source-" + label) if revision else ROOT
        self.build = out / ("build-" + label)
        self.library = self.build / "lib" / "libh3.a"
        self.compiler = None
        self.programs = {}  # benchmark program name -> path
        self.skipped = {}  # benchmark program name -> why it was not built
        commit = run(
            [
                "git",
                "-C",
                ROOT,
                "rev-parse",
                "--verify",
                (revision or "HEAD") + "^{commit}",
            ]
        )[:10]
        if revision:
            self.description = f"{revision} ({commit})"
        else:
            self.description = f"working tree (on {commit})"


def build_library(side, compiler):
    """Builds the static library of the side with that revision's CMake files."""
    if side.revision:
        if side.source.exists():
            shutil.rmtree(side.source)
        side.source.mkdir(parents=True)
        archive = side.build.with_suffix(".tar")
        run(["git", "-C", ROOT, "archive", "-o", archive, side.revision])
        run(["tar", "-xf", archive, "-C", side.source])
        archive.unlink()
    command = ["cmake", "-S", side.source, "-B", side.build] + CMAKE_OPTIONS
    if compiler:
        command.append("-DCMAKE_C_COMPILER=" + compiler)
    run(command)
    run(["cmake", "--build", side.build, "--target", "h3", "-j", JOBS])
    cache = (side.build / "CMakeCache.txt").read_text()
    side.compiler = re.search(
        r"^CMAKE_C_COMPILER:\w+=(.+)$", cache, re.MULTILINE
    ).group(1)


def compile_against(side, source, target):
    """Compiles a program of the working tree against the side's library.

    Returns None, or the compiler's first message if the program does not
    build, as when it uses a function the side's library does not have.
    """
    applib = ROOT / "src/apps/applib"
    includes = [applib / "include", side.source / "src/h3lib/include"]
    includes.append(side.build / "src/h3lib/include")
    command = [side.compiler] + FLAGS + [f"-I{path}" for path in includes]
    command += [source] + [
        applib / "lib" / name for name in ("args.c", "kml.c", "utility.c")
    ]
    command += [side.library, "-lm", "-o", target]
    result = subprocess.run(
        [str(part) for part in command],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if result.returncode != 0:
        lines = result.stdout.strip().splitlines() or ["failed"]
        wanted = re.compile(r"error:|undefined")
        return next((line for line in lines if wanted.search(line)), lines[0])
    return None


def prepare(arguments, out):
    """Builds both libraries and the benchmark programs; returns both sides."""
    sources = sorted((ROOT / "src/apps/benchmarks").glob("benchmark*.c"))
    if arguments.programs:
        sources = [s for s in sources if re.search(arguments.programs, s.stem)]
    if not sources:
        raise BenchmarkError("no benchmark programs match")
    sides = [Side("base", arguments.base, out), Side("head", arguments.head, out)]
    for side in sides:
        log("building " + side.description)
        build_library(side, arguments.cc)
        (side.build / "bin").mkdir(exist_ok=True)
        targets = [side.build / "bin" / source.stem for source in sources]
        with concurrent.futures.ThreadPoolExecutor(JOBS) as pool:
            failures = pool.map(
                lambda pair: compile_against(side, *pair), zip(sources, targets)
            )
            for target, failure in zip(targets, failures):
                if failure:
                    side.skipped[target.name] = failure
                else:
                    side.programs[target.name] = target
    return sides


def count_instructions(side, program):
    """Runs one program under Callgrind.

    Returns [(case, instructions per iteration)]. Callgrind zeroes its
    counters when a case begins and writes them to a numbered file when the
    case ends, so the nth file holds the count of the nth case.
    """
    work = side.build / "callgrind" / program
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    command = [
        "valgrind",
        "--tool=callgrind",
        "--callgrind-out-file={}".format(work / "out"),
    ]
    command += ["--zero-before=benchmarkCaseBegin", "--dump-after=benchmarkCaseEnd"]
    output = run(command + [side.programs[program], "--iterations-divisor", DIVISOR])
    matches = [match for match in map(RESULT_LINE.match, output.splitlines()) if match]
    dumps = sorted(
        (path for path in work.glob("out.*") if path.suffix[1:].isdigit()),
        key=lambda path: int(path.suffix[1:]),
    )
    if len(dumps) != len(matches):
        raise BenchmarkError(
            f"{program}: {len(matches)} cases but {len(dumps)} Callgrind dumps"
        )
    counts = []
    for match, dump in zip(matches, dumps):
        total = int(
            re.search(r"^totals: (\d+)", dump.read_text(), re.MULTILINE).group(1)
        )
        iterations = int(match.group(2) or match.group(4))
        counts.append((match.group(1) or match.group(3), total / iterations))
    return counts


def measure_instructions(sides):
    """Returns {(program, case): {side label: instructions per iteration}}."""
    tasks = [(side, program) for side in sides for program in sorted(side.programs)]
    log(f"counting instructions: {len(tasks)} Callgrind runs")
    counts = {}
    with concurrent.futures.ThreadPoolExecutor(JOBS) as pool:
        results = pool.map(lambda task: count_instructions(*task), tasks)
        for (side, program), cases in zip(tasks, results):
            for case, count in cases:
                counts.setdefault((program, case), {})[side.label] = count
    return counts


def percent_change(base, head):
    return (head / base - 1.0) * 100.0 if base else float("nan")


def format_percent(value):
    if math.isnan(value):
        return "n/a"
    return "0.00%" if abs(value) < 0.005 else f"{value:+.2f}%"


def format_count(value):
    return f"{value:,.0f}" if value >= 1000 else f"{value:,.1f}"


def geometric_mean_change(pairs):
    """The mean change in percent over (base, head) pairs of positive values."""
    logs = [math.log(head / base) for base, head in pairs if base > 0 and head > 0]
    return (math.exp(sum(logs) / len(logs)) - 1.0) * 100.0 if logs else float("nan")


def instruction_flag(change):
    if abs(change) < THRESHOLD:
        return ""
    return "more instructions" if change > 0 else "fewer instructions"


def instruction_summary(counts):
    pairs = [(c["base"], c["head"]) for c in counts.values() if len(c) == 2]
    flags = [instruction_flag(percent_change(*pair)) for pair in pairs]
    return (
        "Instructions: {} cases, {} execute at least {:g}% more, {} at least "
        "{:g}% fewer, geometric mean {}.".format(
            len(pairs),
            sum(flag.startswith("more") for flag in flags),
            THRESHOLD,
            sum(flag.startswith("fewer") for flag in flags),
            THRESHOLD,
            format_percent(geometric_mean_change(pairs)),
        )
    )


def size_lines(sides):
    """The change of the size of the library: its code and data, without
    debug information, as `size` reports them."""
    if shutil.which("size") is None:
        return []
    totals = []
    for side in sides:
        rows = [line.split() for line in run(["size", side.library]).splitlines()[1:]]
        totals.append(sum(int(row[0]) + int(row[1]) for row in rows))
    base, head = totals
    change = format_percent(percent_change(base, head))
    return [f"Library size: {base:,} → {head:,} bytes ({head - base:+,}, {change})."]


def skipped_lines(sides):
    return [
        f"{program} was not built for the {side.label}: {reason}"
        for side in sides
        for program, reason in sorted(side.skipped.items())
    ]


def table(header, rows, right):
    """A Markdown table with padded columns, so that it also reads as text."""
    rows = [[str(cell) for cell in row] for row in [header] + rows]
    widths = [max(len(row[column]) for row in rows) for column in range(len(header))]
    lines = []
    for row in rows:
        cells = [
            cell.rjust(width) if column in right else cell.ljust(width)
            for column, (cell, width) in enumerate(zip(row, widths))
        ]
        lines.append("| " + " | ".join(cells) + " |")
    rule = [
        "-" * (width - 1) + (":" if column in right else "-")
        for column, width in enumerate(widths)
    ]
    lines.insert(1, "| " + " | ".join(rule) + " |")
    return lines


def heading(sides):
    version = run([sides[1].compiler, "--version"]).splitlines()[0]
    return [
        f"## Benchmarks: {sides[1].description} against {sides[0].description}",
        "",
        "Compiler: {}, {}.".format(version, " ".join(FLAGS)),
        "",
    ]


def report(arguments, lines, header, rows, right, footer=()):
    """Prints the report, and appends it to the file given with --markdown.

    The last column of a row is its flag. The file gets the flagged rows
    first and the full table folded away.
    """
    full = table(header, rows, right)
    print("\n".join(lines + [""] + full + list(footer)))
    if arguments.markdown:
        flagged = [row for row in rows if row[-1]]
        if flagged:
            lines = lines + ["", "### Flagged benchmarks", ""]
            lines += table(header, flagged, right)
        lines = lines + ["", f"<details><summary>All {len(rows)} benchmarks</summary>"]
        lines += [""] + full + ["", "</details>"] + list(footer)
        with open(arguments.markdown, "a") as file:
            file.write("\n".join(lines) + "\n")


def argument_parser(description):
    parser = argparse.ArgumentParser(description=description.split("\n\n")[0])
    parser.add_argument("base", help="git revision to compare against")
    parser.add_argument(
        "head", nargs="?", help="git revision to measure (default: the working tree)"
    )
    parser.add_argument(
        "--out",
        type=Path,
        metavar="DIR",
        help="keep the builds and Callgrind's output in DIR (default: a "
        "temporary directory, deleted afterwards)",
    )
    parser.add_argument("--cc", help="C compiler (default: CMake's choice)")
    parser.add_argument(
        "--programs",
        metavar="REGEX",
        help="only benchmark programs whose name matches, e.g. 'H3Api|Vertex'",
    )
    parser.add_argument(
        "--markdown",
        type=Path,
        metavar="FILE",
        help="also append the report to FILE, e.g. $GITHUB_STEP_SUMMARY",
    )
    parser.add_argument(
        "--fail-on-increase",
        action="store_true",
        help=f"exit with status 1 if a case executes at least {THRESHOLD:g}%% more "
        "instructions",
    )
    return parser


@contextlib.contextmanager
def output_directory(arguments):
    """Yields --out, or a temporary directory that is deleted afterwards."""
    if arguments.out:
        arguments.out.mkdir(parents=True, exist_ok=True)
        yield arguments.out.resolve()
    else:
        with tempfile.TemporaryDirectory(prefix="h3-benchmarks-") as path:
            yield Path(path)


def main():
    arguments = argument_parser(__doc__).parse_args()
    require_tools("valgrind")
    with output_directory(arguments) as out:
        sides = prepare(arguments, out)
        counts = measure_instructions(sides)
        rows = []
        for (program, case), count in counts.items():
            if len(count) == 2:
                change = percent_change(count["base"], count["head"])
                rows.append(
                    [
                        program,
                        case,
                        format_count(count["base"]),
                        format_count(count["head"]),
                    ]
                    + [format_percent(change), instruction_flag(change)]
                )
        lines = heading(sides)
        lines += [
            "- " + line for line in [instruction_summary(counts)] + size_lines(sides)
        ]
        lines += ["- " + line for line in skipped_lines(sides)]
        header = ["Program", "Case", "Base", "Head", "Change", "Flag"]
        report(arguments, lines, header, rows, {2, 3, 4})
    increased = any(row[5].startswith("more") for row in rows)
    return 1 if arguments.fail_on_increase and increased else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BenchmarkError as error:
        log(f"benchmark_callgrind: {error}")
        sys.exit(2)
