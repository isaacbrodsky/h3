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

For each revision the library is built from that revision's sources with
identical compiler flags. The benchmark programs are always the ones in this
working tree, compiled against each library, so that both sides run the same
cases with the same inputs and only the library differs. Each program runs
once under Valgrind's Callgrind, which counts the instructions executed
between the benchmarkCaseBegin and benchmarkCaseEnd markers of benchmark.h.

Instruction counts are repeatable where times are not, so one run per side is
enough and a shared CI runner can be used. They show that a code path does
more or less work. They do not say how much faster or slower it is: cache
misses, branch mispredictions and slow instructions change the time without
changing the count. Use them to detect a change, and timings to size it.

Counts include the C library's math functions, so they are comparable only
between two builds made on the same machine by one run of this script.

Needs git, cmake, a C compiler and valgrind. Linux only in practice, as
Valgrind does not run on Windows or on recent macOS. Python 3.8 or later, no
packages.
"""

import argparse
import concurrent.futures
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# The label for the working tree when it is one of the two sides.
WORKING_TREE = "working tree"

# Result lines of benchmark.h: the original format, and the Go benchmark
# format (https://go.dev/design/14313-benchmark-format).
RESULT_LINE_ORIGINAL = re.compile(
    r"^\s*-- (?P<name>\S+): \S+ microseconds per iteration"
    r" \((?P<iterations>\d+) iterations\)"
)
RESULT_LINE_GO = re.compile(r"^Benchmark(?P<name>\S+)\s+(?P<iterations>\d+)\s")

CMAKE_OPTIONS = [
    "-DCMAKE_BUILD_TYPE=Release",
    "-DBUILD_SHARED_LIBS=OFF",
    "-DBUILD_TESTING=OFF",
    "-DBUILD_BENCHMARKS=OFF",
    "-DBUILD_FILTERS=OFF",
    "-DBUILD_GENERATORS=OFF",
    "-DBUILD_FUZZERS=OFF",
    "-DENABLE_DOCS=OFF",
    "-DENABLE_FORMAT=OFF",
    "-DENABLE_LINTING=OFF",
]

# Flags for the benchmark programs, matching CMake's Release flags for the
# library. Debug information does not change the generated code, and lets
# Callgrind's own reports name source lines.
OPTIMIZATION_FLAGS = ["-O3", "-DNDEBUG", "-g"]


class BenchmarkError(Exception):
    """A step failed in a way the user has to act on."""


def log(message):
    print(message, file=sys.stderr, flush=True)


def run(command, **kwargs):
    """Runs a command, returning its completed process; raises on failure."""
    result = subprocess.run(
        [str(part) for part in command],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        **kwargs,
    )
    if result.returncode != 0:
        raise BenchmarkError(
            "command failed ({}): {}\n{}{}".format(
                result.returncode,
                " ".join(shlex.quote(str(part)) for part in command),
                result.stdout[-2000:],
                result.stderr[-4000:],
            )
        )
    return result


def require_tools(*tools):
    missing = [tool for tool in tools if shutil.which(tool) is None]
    if missing:
        raise BenchmarkError("not found on PATH: " + ", ".join(missing))


class Side:
    """One of the two revisions being compared, and what was built from it."""

    def __init__(self, label, revision, out):
        self.label = label  # "base" or "head"
        self.revision = revision  # as given, or None for the working tree
        self.out = out
        self.source = None  # root of the sources the library is built from
        self.build = out / ("build-" + label)
        self.bin = out / ("bin-" + label)
        self.library = None
        self.compiler = None
        self.description = None
        self.programs = {}  # benchmark program name -> path
        self.skipped = {}  # benchmark program name -> why it was not built

    def include_flags(self):
        return [
            "-I" + str(ROOT / "src/apps/applib/include"),
            "-I" + str(self.source / "src/h3lib/include"),
            "-I" + str(self.build / "src/h3lib/include"),
        ]


def checkout(side):
    """Makes the sources of the side's revision available under side.source."""
    if side.revision is None:
        side.source = ROOT
        commit = run(["git", "-C", ROOT, "rev-parse", "--short", "HEAD"])
        dirty = run(["git", "-C", ROOT, "status", "--porcelain"]).stdout.strip()
        side.description = "{} ({}{})".format(
            WORKING_TREE, commit.stdout.strip(), ", modified" if dirty else ""
        )
        return
    commit = run(
        ["git", "-C", ROOT, "rev-parse", "--verify", side.revision + "^{commit}"]
    ).stdout.strip()
    side.description = "{} ({})".format(side.revision, commit[:10])
    side.source = side.out / ("source-" + side.label)
    if side.source.exists():
        shutil.rmtree(side.source)
    side.source.mkdir(parents=True)
    archive = side.out / (side.label + ".tar")
    run(["git", "-C", ROOT, "archive", "-o", archive, commit])
    run(["tar", "-xf", archive, "-C", side.source])
    archive.unlink()


def build_library(side, compiler, cflags, jobs):
    """Builds the static library of the side with CMake."""
    command = ["cmake", "-S", side.source, "-B", side.build] + CMAKE_OPTIONS
    command.append("-DCMAKE_C_FLAGS=" + " ".join(["-g"] + cflags))
    if compiler:
        command.append("-DCMAKE_C_COMPILER=" + compiler)
    run(command)
    run(["cmake", "--build", side.build, "--target", "h3", "-j", str(jobs)])
    cache = (side.build / "CMakeCache.txt").read_text()
    side.compiler = re.search(r"^CMAKE_C_COMPILER:\w+=(.+)$", cache, re.M).group(1)
    side.library = side.build / "lib" / "libh3.a"
    if not side.library.exists():
        raise BenchmarkError("no library at {}".format(side.library))


def benchmark_sources(pattern):
    sources = sorted((ROOT / "src/apps/benchmarks").glob("benchmark*.c"))
    if pattern:
        sources = [path for path in sources if re.search(pattern, path.stem)]
    if not sources:
        raise BenchmarkError("no benchmark programs match")
    return sources


def compile_against(side, source, cflags, target):
    """Compiles a program of this working tree against the side's library.

    Returns None, or the compiler's message if the program does not build,
    which happens when it uses something the side's library does not have.
    """
    # The parts of applib that programs are linked with in CMakeLists.txt
    # (APP_SOURCE_FILES).
    support = [
        ROOT / "src/apps/applib/lib" / name
        for name in ("args.c", "kml.c", "utility.c")
    ]
    command = (
        [side.compiler]
        + OPTIMIZATION_FLAGS
        + cflags
        + side.include_flags()
        + [source]
        + support
        + [side.library, "-lm", "-o", target]
    )
    result = subprocess.run(
        [str(part) for part in command],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        universal_newlines=True,
    )
    if result.returncode != 0:
        return result.stdout.strip().splitlines()[0] if result.stdout else "failed"
    return None


def compile_program(side, source, cflags):
    """Compiles one benchmark program; returns None or why it failed."""
    target = side.bin / source.stem
    failure = compile_against(side, source, cflags, target)
    if not failure:
        side.programs[source.stem] = target
    return failure


def prepare(side, sources, compiler, cflags, jobs):
    """Checks out, builds the library and compiles the benchmark programs."""
    log("{}: building {}".format(side.label, side.revision or WORKING_TREE))
    checkout(side)
    build_library(side, compiler, cflags, jobs)
    side.bin.mkdir(parents=True, exist_ok=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        failures = pool.map(lambda s: compile_program(side, s, cflags), sources)
        for source, failure in zip(sources, failures):
            if failure:
                side.skipped[source.stem] = failure
                log(
                    "{}: {} does not build against this revision: {}".format(
                        side.label, source.stem, failure
                    )
                )


def parse_cases(output):
    """Returns [(case name, iterations)] in the order the cases ran."""
    cases = []
    for line in output.splitlines():
        match = RESULT_LINE_ORIGINAL.match(line) or RESULT_LINE_GO.match(line)
        if match:
            cases.append((match.group("name"), int(match.group("iterations"))))
    return cases


def count_instructions(side, program, arguments):
    """Runs one benchmark program under Callgrind.

    Returns [(case name, iterations, instructions)]. Callgrind zeroes its
    counters when a case begins and writes them to a numbered file when the
    case ends, so the nth file holds the count of the nth case.
    """
    work = side.out / ("callgrind-" + side.label) / program
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    output = run(
        [
            "valgrind",
            "--tool=callgrind",
            "--callgrind-out-file=" + str(work / "out"),
            "--zero-before=benchmarkCaseBegin",
            "--dump-after=benchmarkCaseEnd",
            side.programs[program],
        ]
        + arguments
    ).stdout
    cases = parse_cases(output)
    dumps = sorted(
        (path for path in work.glob("out.*") if path.suffix[1:].isdigit()),
        key=lambda path: int(path.suffix[1:]),
    )
    if len(dumps) != len(cases):
        raise BenchmarkError(
            "{}: {} cases but {} Callgrind dumps; is benchmark.h in this "
            "working tree missing the benchmarkCaseBegin markers?".format(
                program, len(cases), len(dumps)
            )
        )
    counts = []
    for (name, iterations), dump in zip(cases, dumps):
        totals = re.search(r"^totals: (\d+)", dump.read_text(), re.M)
        counts.append((name, iterations, int(totals.group(1))))
    return counts


def measure_instructions(sides, arguments, jobs):
    """Counts instructions for every program of every side.

    Returns {side label: {(program, case): (iterations, instructions)}}.
    """
    require_tools("valgrind")
    tasks = [(side, program) for side in sides for program in sorted(side.programs)]
    log("counting instructions: {} Callgrind runs".format(len(tasks)))
    results = {side.label: {} for side in sides}
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        counted = pool.map(lambda t: count_instructions(t[0], t[1], arguments), tasks)
        for (side, program), counts in zip(tasks, counted):
            for name, iterations, instructions in counts:
                results[side.label][(program, name)] = (iterations, instructions)
    return results


def library_size(side):
    """Returns {"text": bytes, "data": bytes} of the library, or None.

    Sums the first two columns `size` prints for each object in the archive,
    which are code and initialized data with both GNU and Apple tools.
    """
    if shutil.which("size") is None:
        return None
    text = data = 0
    for line in run(["size", side.library]).stdout.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0].isdigit() and fields[1].isdigit():
            text += int(fields[0])
            data += int(fields[1])
    return {"text": text, "data": data} if text else None


def percent_change(base, head):
    return (head / base - 1.0) * 100.0 if base else float("nan")


def format_count(value):
    """Formats a per-iteration count: whole above 1000, else one decimal."""
    return "{:,.0f}".format(value) if value >= 1000 else "{:,.1f}".format(value)


def format_percent(value):
    if math.isnan(value):
        return "n/a"
    return "0.00%" if abs(value) < 0.005 else "{:+.2f}%".format(value)


class InstructionReport:
    """The per-case comparison of instruction counts."""

    def __init__(self, counts, threshold):
        self.threshold = threshold
        self.rows = []  # (program, case, base per iteration, head, change %)
        self.unmatched = []  # (program, case, the one side that has it)
        base, head = counts["base"], counts["head"]
        for key in base:
            if key not in head:
                self.unmatched.append(key + ("base",))
        for key, (iterations, instructions) in head.items():
            if key not in base:
                self.unmatched.append(key + ("head",))
                continue
            base_iterations, base_instructions = base[key]
            before = base_instructions / base_iterations
            after = instructions / iterations
            self.rows.append(key + (before, after, percent_change(before, after)))
        self.increases = [row for row in self.rows if row[4] >= threshold]
        self.decreases = [row for row in self.rows if row[4] <= -threshold]

    def geometric_mean_change(self):
        ratios = [row[3] / row[2] for row in self.rows if row[2] > 0 and row[3] > 0]
        if not ratios:
            return float("nan")
        mean = math.exp(sum(math.log(ratio) for ratio in ratios) / len(ratios))
        return (mean - 1.0) * 100.0

    def flag(self, change):
        if change >= self.threshold:
            return "more"
        if change <= -self.threshold:
            return "fewer"
        return ""

    def summary(self):
        return (
            "{} cases: {} execute at least {:g}% more instructions, {} at "
            "least {:g}% fewer, geometric mean {}.".format(
                len(self.rows),
                len(self.increases),
                self.threshold,
                len(self.decreases),
                self.threshold,
                format_percent(self.geometric_mean_change()),
            )
        )

    def table(self):
        """Returns header and rows of strings for the per-case table."""
        header = ["Program", "Case", "Base", "Head", "Change", ""]
        rows = [
            [
                program,
                case,
                format_count(before),
                format_count(after),
                format_percent(change),
                self.flag(change),
            ]
            for program, case, before, after, change in self.rows
        ]
        return header, rows


def size_lines(sizes):
    """Describes the change of the library's size, one line per section."""
    base, head = sizes.get("base"), sizes.get("head")
    if not base or not head:
        return ["Library size: not available (no `size` tool)."]
    return [
        "Library {}: {:,} → {:,} bytes ({:+,}, {})".format(
            name,
            base[key],
            head[key],
            head[key] - base[key],
            format_percent(percent_change(base[key], head[key])),
        )
        for key, name in (("text", "code"), ("data", "initialized data"))
    ]


def text_table(header, rows, right_aligned):
    widths = [
        max(len(str(row[column])) for row in [header] + rows)
        for column in range(len(header))
    ]
    lines = []
    for row in [header] + rows:
        cells = [
            str(cell).rjust(width) if column in right_aligned else str(cell).ljust(width)
            for column, (cell, width) in enumerate(zip(row, widths))
        ]
        lines.append("  ".join(cells).rstrip())
    return "\n".join(lines)


def markdown_table(header, rows, right_aligned):
    lines = ["| " + " | ".join(header) + " |"]
    lines.append(
        "|"
        + "|".join(
            " ---: " if column in right_aligned else " --- "
            for column in range(len(header))
        )
        + "|"
    )
    for row in rows:
        lines.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return "\n".join(lines)


def skipped_lines(sides):
    lines = []
    for side in sides:
        for program, reason in sorted(side.skipped.items()):
            lines.append(
                "{} was not built for {}: {}".format(program, side.label, reason)
            )
    return lines


def write_go_format(path, counts):
    """Writes counts in the Go benchmark format, for use with benchstat."""
    with open(path, "w") as out:
        out.write("pkg: h3\n")
        for (program, case), (iterations, instructions) in counts.items():
            out.write(
                "Benchmark{}{} {} {:.2f} instructions/op\n".format(
                    case[0].upper(), case[1:], iterations, instructions / iterations
                )
            )


def instruction_sections(sides, report, sizes):
    """Returns (text, markdown) describing the instruction comparison."""
    header, rows = report.table()
    right = {2, 3, 4}
    notes = size_lines(sizes) + skipped_lines(sides)
    for program, case, label in report.unmatched:
        notes.append("{} {} ran only for {}.".format(program, case, label))
    title = "Instructions per iteration"
    text = "\n".join(
        [title, "", text_table(header, rows, right), "", report.summary()] + notes
    )
    flagged = [row for row in rows if row[5]]
    markdown = ["### " + title, "", report.summary(), ""]
    markdown += ["- " + note for note in notes] + [""]
    if flagged:
        markdown += [
            "Cases that changed by at least {:g}%:".format(report.threshold),
            "",
            markdown_table(header, flagged, right),
            "",
        ]
    markdown += [
        "<details><summary>All {} cases</summary>".format(len(rows)),
        "",
        markdown_table(header, rows, right),
        "",
        "</details>",
        "",
    ]
    return text, "\n".join(markdown)


def heading(sides, compiler_note):
    """Returns the title and the subtitle of a report."""
    base, head = sides
    title = "Benchmark comparison: {} against {}".format(
        head.description, base.description
    )
    subtitle = "Compiler: {}. Benchmark programs from the {}.".format(
        compiler_note, WORKING_TREE
    )
    return title, subtitle


def compiler_description(side, cflags):
    version = run([side.compiler, "--version"]).stdout.splitlines()[0]
    return "{}, {}".format(version, " ".join(OPTIMIZATION_FLAGS + cflags))


def add_common_arguments(parser):
    parser.add_argument("base", help="git revision to compare against")
    parser.add_argument(
        "head",
        nargs="?",
        help="git revision to measure (default: the working tree)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=ROOT / "build-benchmarks",
        help="directory for builds and results (default: build-benchmarks)",
    )
    parser.add_argument("--cc", help="C compiler (default: CMake's choice)")
    parser.add_argument(
        "--cflags",
        default="",
        help="extra compiler flags for both libraries and the benchmarks",
    )
    parser.add_argument(
        "--programs",
        metavar="REGEX",
        help="only benchmark programs whose name matches, e.g. 'H3Api|Vertex'",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=os.cpu_count() or 1,
        help="parallel builds and Callgrind runs (default: all processors)",
    )
    parser.add_argument(
        "--markdown",
        type=Path,
        metavar="FILE",
        help="append the report as Markdown to FILE, e.g. $GITHUB_STEP_SUMMARY",
    )
    parser.add_argument(
        "--instruction-threshold",
        type=float,
        default=1.0,
        metavar="PERCENT",
        help="flag cases whose instruction count changes by this much "
        "(default: 1)",
    )
    parser.add_argument(
        "--iterations-divisor",
        type=int,
        default=10,
        metavar="N",
        help="run 1/N of each case's iterations under Callgrind; the count "
        "per iteration does not depend on it (default: 10)",
    )
    parser.add_argument(
        "--fail-on-increase",
        action="store_true",
        help="exit with status 1 if any case executes more instructions "
        "than the threshold allows",
    )


def prepare_sides(arguments):
    """Builds both sides; returns (sides, cflags)."""
    require_tools("git", "cmake", "tar")
    arguments.out.mkdir(parents=True, exist_ok=True)
    cflags = shlex.split(arguments.cflags)
    sources = benchmark_sources(arguments.programs)
    sides = [
        Side("base", arguments.base, arguments.out),
        Side("head", arguments.head, arguments.out),
    ]
    for side in sides:
        prepare(side, sources, arguments.cc, cflags, arguments.jobs)
    return sides, cflags


def emit(arguments, text, markdown):
    print(text)
    (arguments.out / "report.txt").write_text(text + "\n")
    (arguments.out / "report.md").write_text(markdown + "\n")
    if arguments.markdown:
        with open(arguments.markdown, "a") as out:
            out.write(markdown + "\n")


def main():
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0],
        epilog="See the top of this file for how the comparison is made.",
    )
    add_common_arguments(parser)
    arguments = parser.parse_args()

    sides, cflags = prepare_sides(arguments)
    counts = measure_instructions(
        sides,
        ["--iterations-divisor", str(arguments.iterations_divisor)],
        arguments.jobs,
    )
    sizes = {side.label: library_size(side) for side in sides}
    report = InstructionReport(counts, arguments.instruction_threshold)

    for side in sides:
        write_go_format(
            arguments.out / (side.label + "-instructions.txt"), counts[side.label]
        )
    (arguments.out / "instructions.json").write_text(
        json.dumps(
            {
                "base": sides[0].description,
                "head": sides[1].description,
                "threshold_percent": report.threshold,
                "library_size": sizes,
                "cases": [
                    {
                        "program": program,
                        "case": case,
                        "base": before,
                        "head": after,
                        "change_percent": change,
                    }
                    for program, case, before, after, change in report.rows
                ],
            },
            indent=2,
        )
        + "\n"
    )

    title, subtitle = heading(sides, compiler_description(sides[1], cflags))
    text, markdown = instruction_sections(sides, report, sizes)
    emit(
        arguments,
        "\n".join([title, subtitle, "", text]),
        "\n".join(["## " + title, "", subtitle, "", markdown]),
    )
    if arguments.fail_on_increase and report.increases:
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BenchmarkError as error:
        log("benchmark_callgrind: {}".format(error))
        sys.exit(2)
