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

"""Compares the performance of two revisions of the library.

    scripts/benchmark_compare.py BASE [HEAD]

BASE and HEAD are git revisions. Without HEAD, the working tree is compared
against BASE, uncommitted changes included.

For both revisions the library is built with identical compiler flags. The
benchmark programs themselves come from the current working tree. The report
has four parts:

Output. The conformance generator (dev-docs/conformance.md) runs with both
libraries and what it writes is compared, so that a change in speed is never
shown without the change in results that may explain it: the digests of the
discrete results of every cell at coarse resolutions, and the sampled files,
which also hold coordinates and other floating-point results. These are
compared exactly, as both libraries are built by one compiler on one machine.

Time. Every benchmark program runs once for the base and once for the head,
taking one sample of each case, and this is repeated for a number of rounds.
Samples of the two sides are therefore taken minutes apart at most, and
anything that slows the machine down for a while slows both. Per case the
report gives the median of each side, the change between the medians, a 95%
confidence interval for the change, and the p-value of the Mann-Whitney U
test, which is the chance of samples at least this different if the two
libraries were equally fast. With 100 cases, about 5 have p < 0.05 by chance.

Instructions. Each program runs once per side under Valgrind's Callgrind
(see scripts/benchmark_callgrind.py), which counts instructions executed
between the benchmarkCaseBegin and benchmarkCaseEnd markers of benchmark.h.
(Not clock timing.) Instruction counts indicate that a change in code
happens, and can show that it is algorithmically performing less work. That
said, instruction counts do NOT prove a branch is faster or slower. Other
effects such as cache, branch prediction, and the speed of instructions can
still dominate.

Size. The code and data of the two static libraries.

Times measured on a shared machine, such as a hosted CI runner, differ by 10
to 30% between runs, and a change of the library can move unrelated code to
addresses that make it a few percent faster or slower. So by default a time
is only flagged when it changes by 20%, and an instruction count when it
changes by 1%. On a quiet machine, pass a lower --time-threshold.

The samples are saved in the Go benchmark format as base.txt and head.txt
under --out, for `benchstat base.txt head.txt`; if benchstat is installed
its own comparison is added to the report.

In practice this is Linux only. This script requires Python 3.8 (no extra
deps).
"""

import argparse
import concurrent.futures
import functools
import json
import math
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import time

import benchmark_callgrind as common
from benchmark_callgrind import ROOT, BenchmarkError, log

SAMPLE_LINE = re.compile(
    r"^Benchmark(?P<name>\S+)\s+(?P<iterations>\d+)\s+(?P<value>\S+) ns/op"
)

# Above this many samples in total, p-values and intervals come from the
# normal approximation instead of the exact distribution.
EXACT_LIMIT = 60

CONFIDENCE = 0.95


# Statistics


@functools.lru_cache(maxsize=None)
def subset_sum_counts(values, size):
    """Counts the subsets of `size` of the integers `values` by their sum.

    Returns a list whose element s is the number of such subsets that sum to
    s. The counts for every sum are kept in one big integer, `width` bits
    each, so that adding a value to every subset is one shift.
    """
    width = math.comb(len(values), len(values) // 2).bit_length() + 1
    packed = [1] + [0] * size
    for seen, value in enumerate(values):
        for chosen in range(min(size, seen + 1), 0, -1):
            if packed[chosen - 1]:
                packed[chosen] += packed[chosen - 1] << (value * width)
    counts = []
    rest = packed[size]
    mask = (1 << width) - 1
    while rest:
        counts.append(rest & mask)
        rest >>= width
    return counts


def doubled_ranks(values):
    """Returns twice the rank of each value, ties sharing their mean rank."""
    order = sorted(range(len(values)), key=lambda index: values[index])
    ranks = [0] * len(values)
    start = 0
    while start < len(order):
        end = start
        while end + 1 < len(order) and values[order[end + 1]] == values[order[start]]:
            end += 1
        for position in range(start, end + 1):
            ranks[order[position]] = start + end + 2
        start = end + 1
    return ranks


def mann_whitney_p(base, head):
    """Two-sided p-value of the Mann-Whitney U test.

    Exact, ties included, up to EXACT_LIMIT samples; beyond that the normal
    approximation with corrections for ties and continuity.
    """
    n, total = len(head), len(base) + len(head)
    if not base or not head:
        return float("nan")
    ranks = doubled_ranks(list(head) + list(base))
    rank_sum = sum(ranks[:n])
    if total <= EXACT_LIMIT:
        counts = subset_sum_counts(tuple(sorted(ranks)), n)
        subsets = sum(counts)
        lower = sum(counts[: rank_sum + 1]) / subsets
        upper = sum(counts[rank_sum:]) / subsets
        return min(1.0, 2.0 * min(lower, upper))
    m = total - n
    u = rank_sum / 2.0 - n * (n + 1) / 2.0
    ties = {}
    for rank in ranks:
        ties[rank] = ties.get(rank, 0) + 1
    tie_term = sum(count**3 - count for count in ties.values())
    variance = n * m / 12.0 * ((total + 1) - tie_term / (total * (total - 1.0)))
    if variance <= 0:
        return 1.0
    z = max(0.0, abs(u - n * m / 2.0) - 0.5) / math.sqrt(variance)
    return math.erfc(z / math.sqrt(2.0))


def ratio_interval(base, head, confidence=CONFIDENCE):
    """Confidence interval of the ratio of a head sample to a base sample.

    This is the interval that goes with the Mann-Whitney U test (Moses): the
    ratios of every head sample to every base sample are sorted, and as many
    are dropped from each end as the test allows U to be from its extremes.
    Returns (low, high), or None with too few samples for the confidence.
    """
    n, m = len(head), len(base)
    if not n or not m or min(base) <= 0:
        return None
    tail = (1.0 - confidence) / 2.0
    if n + m <= EXACT_LIMIT:
        # Without ties, twice the rank sum of the head is 2U + n(n+1).
        counts = subset_sum_counts(tuple(range(2, 2 * (n + m) + 1, 2)), n)
        subsets = sum(counts)
        offset = n * (n + 1)
        dropped = -1
        cumulative = 0
        for u in range(n * m + 1):
            cumulative += counts[2 * u + offset]
            if cumulative / subsets > tail:
                break
            dropped = u
    else:
        z = statistics.NormalDist().inv_cdf(1.0 - tail)
        deviation = math.sqrt(n * m * (n + m + 1) / 12.0)
        dropped = math.floor(n * m / 2.0 - 0.5 - z * deviation)
    if dropped < 0:
        return None
    ratios = sorted(after / before for after in head for before in base)
    return ratios[dropped], ratios[len(ratios) - 1 - dropped]


# Time


def machine_description():
    """Lines describing this machine, as `go test` starts its output."""
    cpu = platform.processor()
    try:
        with open("/proc/cpuinfo") as info:
            names = re.findall(r"^model name\s*:\s*(.+)$", info.read(), re.M)
            cpu = names[0] if names else cpu
    except OSError:
        pass
    lines = [
        "goos: " + platform.system().lower(),
        "goarch: " + platform.machine().lower(),
        "pkg: h3",
    ]
    return lines + (["cpu: " + cpu] if cpu else [])


def run_samples(side, program, sample_ms, cpu):
    """Runs one benchmark program, taking one sample of each case.

    Returns its lines of the Go benchmark format.
    """
    pin = None
    if cpu is not None:
        pin = lambda: os.sched_setaffinity(0, {cpu})  # noqa: E731
    output = common.run(
        [side.programs[program], "--samples", "1", "--sample-ms", str(sample_ms)],
        preexec_fn=pin,
    ).stdout
    return [line for line in output.splitlines() if SAMPLE_LINE.match(line)]


def measure_times(sides, rounds, sample_ms, cpu):
    """Samples every case of every program, alternating between the sides.

    Returns ({side label: {(program, case): [nanoseconds per iteration]}},
    {side label: [lines of the Go benchmark format]}).
    """
    base, head = sides
    programs = sorted(set(base.programs) & set(head.programs))
    samples = {side.label: {} for side in sides}
    lines = {side.label: [] for side in sides}
    started = time.monotonic()
    for number in range(rounds):
        # The side that runs first alternates, so that neither is always the
        # one to run on a processor the other has just warmed up.
        order = sides if number % 2 == 0 else sides[::-1]
        for program in programs:
            for side in order:
                for line in run_samples(side, program, sample_ms, cpu):
                    match = SAMPLE_LINE.match(line)
                    key = (program, match.group("name"))
                    samples[side.label].setdefault(key, []).append(
                        float(match.group("value"))
                    )
                    lines[side.label].append(line)
        log(
            "timing: round {} of {} done after {:.0f} s".format(
                number + 1, rounds, time.monotonic() - started
            )
        )
    return samples, lines


class TimeReport:
    """The per-case comparison of times."""

    def __init__(self, samples, threshold, alpha):
        self.threshold = threshold
        self.alpha = alpha
        # (program, case) -> (base median, head median, change %, interval
        # of the change in % or None, p, number of samples per side)
        self.rows = {}
        base, head = samples["base"], samples["head"]
        for key, after in head.items():
            before = base.get(key)
            if not before:
                continue
            medians = statistics.median(before), statistics.median(after)
            interval = ratio_interval(before, after)
            if interval:
                interval = tuple((bound - 1.0) * 100.0 for bound in interval)
            self.rows[key] = medians + (
                common.percent_change(*medians),
                interval,
                mann_whitney_p(before, after),
                min(len(before), len(after)),
            )
        self.slower = [key for key in self.rows if self.flag(key) == "slower"]
        self.faster = [key for key in self.rows if self.flag(key) == "faster"]

    def significant(self, key):
        return self.rows[key][4] < self.alpha

    def flag(self, key):
        change = self.rows[key][2]
        if not self.significant(key) or abs(change) < self.threshold:
            return ""
        return "slower" if change > 0 else "faster"

    def geometric_mean_change(self):
        ratios = [row[1] / row[0] for row in self.rows.values() if row[0] > 0]
        if not ratios:
            return float("nan")
        mean = math.exp(sum(math.log(ratio) for ratio in ratios) / len(ratios))
        return (mean - 1.0) * 100.0

    def summary(self):
        small = sum(
            1 for key in self.rows if self.significant(key) and not self.flag(key)
        )
        return (
            "{} cases: {} at least {:g}% slower, {} at least {:g}% faster "
            "(p < {:g}); {} more differ at p < {:g} by less than that; "
            "geometric mean {}.".format(
                len(self.rows),
                len(self.slower),
                self.threshold,
                len(self.faster),
                self.threshold,
                self.alpha,
                small,
                self.alpha,
                common.format_percent(self.geometric_mean_change()),
            )
        )


def format_time(nanoseconds):
    """Formats a time with four significant digits and a unit."""
    value, unit = nanoseconds, "ns"
    for name, scale in (("s", 1e9), ("ms", 1e6), ("µs", 1e3)):
        if nanoseconds >= scale:
            value, unit = nanoseconds / scale, name
            break
    decimals = 3 if value < 10 else 2 if value < 100 else 1 if value < 1000 else 0
    return "{:.{}f} {}".format(value, decimals, unit)


def format_interval(interval):
    if not interval:
        return "n/a"
    return "{:+.1f}% to {:+.1f}%".format(*interval)


# Output


def conformance_outputs(side, cflags, max_res):
    """Runs the conformance generator of this working tree with the side's
    library.

    Returns ({(stream, what it covers): digest}, {file: [lines]}, None), or
    (None, None, why the outputs could not be computed). The digests are of
    the discrete results, such as cell indexes, of every cell up to max_res.
    The files are the samples of the conformance suite, which also hold
    floating-point results such as coordinates and areas.
    """
    generator = ROOT / "src/apps/testapps/mkConformance.c"
    script = ROOT / "scripts/conformance_digests.sh"
    suite = ROOT / "tests/inputfiles"
    if not generator.exists() or not script.exists():
        return None, None, "this working tree has no conformance generator"
    target = side.bin / "mkConformance"
    failure = common.compile_against(side, generator, cflags, target)
    if failure:
        reason = "mkConformance does not build for {}: {}".format(side.label, failure)
        return None, None, reason
    out = side.out / ("conformance-" + side.label)
    if out.exists():
        shutil.rmtree(out)

    common.run(["bash", script, target, out, str(max_res)])
    digests = {}
    for line in (out / "digests/resolutions.jsonl").read_text().splitlines():
        row = json.loads(line)
        for stream, digest in row["sha256"].items():
            digests[(stream, "resolution {}".format(row["res"]))] = digest
    for line in (out / "digests/patterns.jsonl").read_text().splitlines():
        row = json.loads(line)
        for stream, digest in row["sha256"].items():
            digests[(stream, "{:,} patterns".format(row["count"]))] = digest

    groups = sorted(
        path.name
        for path in suite.iterdir()
        if path.is_dir() and path.name != "digests"
    )
    command = [target, "-o", out / "suite"]
    for group in groups:
        (out / "suite" / group).mkdir(parents=True)
        command += ["-g", group]
    common.run(command)
    files = {
        str(path.relative_to(out / "suite")): path.read_text().splitlines()
        for path in sorted((out / "suite").rglob("*.jsonl"))
    }
    return digests, files, None


def largest_difference(before, after):
    """Returns the largest difference between numbers at the same place in
    two JSON values, or infinity if anything else about them differs."""
    numbers = (int, float)
    if isinstance(before, bool) or isinstance(after, bool):
        return 0.0 if before is after else math.inf
    if isinstance(before, numbers) and isinstance(after, numbers):
        return abs(before - after)
    if isinstance(before, dict) and isinstance(after, dict):
        if before.keys() != after.keys():
            return math.inf
        pairs = [(before[key], after[key]) for key in before]
    elif isinstance(before, list) and isinstance(after, list):
        if len(before) != len(after):
            return math.inf
        pairs = list(zip(before, after))
    else:
        return 0.0 if before == after else math.inf
    return max((largest_difference(*pair) for pair in pairs), default=0.0)


def file_difference(before, after):
    """Describes how the lines of a conformance file differ, or returns None."""
    if before == after:
        return None
    if after is None or len(before) != len(after):
        return "{:,} lines against {:,}".format(len(before), len(after or []))
    changed = [pair for pair in zip(before, after) if pair[0] != pair[1]]
    largest = 0.0
    try:
        for pair in changed:
            largest = max(
                largest, largest_difference(json.loads(pair[0]), json.loads(pair[1]))
            )
    except ValueError:
        largest = math.inf
    return "{:,} of {:,} lines, {}".format(
        len(changed),
        len(before),
        "not only in numbers"
        if math.isinf(largest)
        else "numbers by at most {:.2g}".format(largest),
    )


class OutputReport:
    """Whether the two libraries give the same results."""

    def __init__(self, sides, cflags, max_res):
        self.max_res = max_res
        self.unavailable = None
        self.differences = []  # (what differs, how)
        self.digests = 0
        self.files = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(lambda s: conformance_outputs(s, cflags, max_res), sides)
            )
        for _, _, reason in results:
            if reason:
                self.unavailable = reason
                return
        (base_digests, base_files, _), (head_digests, head_files, _) = results
        self.digests = len(base_digests)
        self.files = len(base_files)
        streams = {}
        for key in base_digests:
            if head_digests.get(key) != base_digests[key]:
                streams.setdefault(key[0], []).append(key[1])
        for stream, what in sorted(streams.items()):
            self.differences.append(("digest of " + stream, ", ".join(what)))
        for name, lines in base_files.items():
            how = file_difference(lines, head_files.get(name))
            if how:
                self.differences.append((name, how))

    def lines(self):
        if self.unavailable:
            return [
                "Output was NOT compared: {}. A change in speed may come "
                "with a change in results.".format(self.unavailable)
            ]
        scope = (
            "{} digests of discrete results at resolutions 0 to {}, {} files "
            "of sampled results including coordinates".format(
                self.digests, self.max_res, self.files
            )
        )
        if not self.differences:
            return ["Output is identical ({}).".format(scope)]
        lines = ["Output DIFFERS between the two libraries ({}):".format(scope)]
        lines += ["  {}: {}".format(*difference) for difference in self.differences]
        return lines


# Report


def combined_table(time_report, instruction_report):
    """Returns header, rows and right-aligned columns of the per-case table."""
    header = ["Program", "Case"]
    if time_report:
        header += ["Time base", "Time head", "Change", "95% interval", "p"]
    if instruction_report:
        header += ["Instr. base", "Instr. head", "Change"]
    header.append("Flag")
    instructions = {}
    if instruction_report:
        instructions = {row[:2]: row[2:] for row in instruction_report.rows}
    keys = list(time_report.rows) if time_report else []
    keys += [key for key in instructions if key not in set(keys)]
    rows = []
    for key in keys:
        row = [key[0].replace("benchmark", "", 1), key[1]]
        flags = []
        if time_report:
            if key in time_report.rows:
                before, after, change, interval, p, _ = time_report.rows[key]
                row += [
                    format_time(before),
                    format_time(after),
                    common.format_percent(change),
                    format_interval(interval),
                    "{:.3f}".format(p),
                ]
                flags.append(time_report.flag(key))
            else:
                row += [""] * 5
        if instruction_report:
            if key in instructions:
                before, after, change = instructions[key]
                row += [
                    common.format_count(before),
                    common.format_count(after),
                    common.format_percent(change),
                ]
                flag = instruction_report.flag(change)
                flags.append(flag + " instructions" if flag else "")
            else:
                row += [""] * 3
        row.append(", ".join(flag for flag in flags if flag))
        rows.append(row)
    return header, rows, set(range(2, len(header) - 1))


def run_benchstat(out):
    """Returns benchstat's comparison of the saved samples, if installed."""
    if shutil.which("benchstat") is None:
        return None
    result = subprocess.run(
        ["benchstat", "base.txt", "head.txt"],
        cwd=str(out),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        universal_newlines=True,
    )
    return result.stdout.rstrip() if result.returncode == 0 else None


def write_samples(out, sides, lines):
    """Writes the samples in the Go benchmark format, as base.txt and head.txt."""
    for side in sides:
        with open(out / (side.label + ".txt"), "w") as file:
            file.write("\n".join(machine_description()) + "\n")
            file.write("\n".join(lines.get(side.label, [])) + "\n")


def write_json(out, sides, output, time_report, instruction_report, sizes):
    instructions = {}
    if instruction_report:
        instructions = {row[:2]: row[2:] for row in instruction_report.rows}
    cases = []
    keys = list(time_report.rows) if time_report else []
    keys += [key for key in instructions if key not in set(keys)]
    for key in keys:
        case = {"program": key[0], "case": key[1]}
        if time_report and key in time_report.rows:
            before, after, change, interval, p, count = time_report.rows[key]
            case["time"] = {
                "base_ns": before,
                "head_ns": after,
                "change_percent": change,
                "interval_percent": interval,
                "p": p,
                "samples": count,
                "flag": time_report.flag(key),
            }
        if key in instructions:
            before, after, change = instructions[key]
            case["instructions"] = {
                "base": before,
                "head": after,
                "change_percent": change,
                "flag": instruction_report.flag(change),
            }
        cases.append(case)
    document = {
        "base": sides[0].description,
        "head": sides[1].description,
        "library_size": sizes,
        "cases": cases,
    }
    if output:
        document["output"] = {
            "digests": output.digests,
            "files": output.files,
            "unavailable": output.unavailable,
            "differences": [list(difference) for difference in output.differences],
        }
    (out / "compare.json").write_text(json.dumps(document, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0],
        epilog="See the top of this file for how the comparison is made.",
    )
    common.add_common_arguments(parser)
    parser.add_argument(
        "--rounds",
        type=int,
        default=10,
        metavar="N",
        help="samples of each case per side (default: 10)",
    )
    parser.add_argument(
        "--sample-ms",
        type=float,
        default=50,
        metavar="MS",
        help="time one sample should take (default: 50)",
    )
    parser.add_argument(
        "--time-threshold",
        type=float,
        default=20.0,
        metavar="PERCENT",
        help="flag cases whose median time changes by this much with "
        "p below --alpha (default: 20)",
    )
    parser.add_argument(
        "--alpha",
        type=float,
        default=0.05,
        help="p-value below which a difference in time counts (default: 0.05)",
    )
    parser.add_argument(
        "--cpu",
        type=int,
        metavar="N",
        help="run the timed benchmarks on processor N only (Linux)",
    )
    parser.add_argument(
        "--conformance-max-res",
        type=int,
        default=3,
        metavar="RES",
        help="finest resolution of the conformance digests (default: 3)",
    )
    parser.add_argument("--no-time", action="store_true", help="skip the timings")
    parser.add_argument(
        "--no-instructions", action="store_true", help="skip the instruction counts"
    )
    parser.add_argument(
        "--no-conformance",
        action="store_true",
        help="skip the comparison of the libraries' results",
    )
    arguments = parser.parse_args()
    if arguments.rounds < 1:
        parser.error("--rounds must be at least 1")
    if arguments.cpu is not None and not hasattr(os, "sched_setaffinity"):
        parser.error("--cpu is not supported on this system")
    if not arguments.no_instructions:
        common.require_tools("valgrind")
    if not arguments.no_conformance:
        common.require_tools("bash")

    sides, cflags = common.prepare_sides(arguments)
    out = arguments.out

    # Timings first and alone: the other steps use every processor.
    time_report = None
    lines = {}
    if not arguments.no_time:
        samples, lines = measure_times(
            sides, arguments.rounds, arguments.sample_ms, arguments.cpu
        )
        time_report = TimeReport(samples, arguments.time_threshold, arguments.alpha)

    instruction_report = None
    counts = None
    if not arguments.no_instructions:
        counts = common.measure_instructions(
            sides,
            ["--iterations-divisor", str(arguments.iterations_divisor)],
            arguments.jobs,
        )
        instruction_report = common.InstructionReport(
            counts, arguments.instruction_threshold
        )

    output = None
    if not arguments.no_conformance:
        log("comparing the results of the two libraries")
        output = OutputReport(sides, cflags, arguments.conformance_max_res)

    sizes = {side.label: common.library_size(side) for side in sides}
    if time_report:
        write_samples(out, sides, lines)
    write_json(out, sides, output, time_report, instruction_report, sizes)

    title, subtitle = common.heading(
        sides, common.compiler_description(sides[1], cflags)
    )
    notes = []
    if output:
        notes += output.lines()
    if time_report:
        notes.append(
            "Time, median of {} interleaved samples per side: {}".format(
                arguments.rounds, time_report.summary()
            )
        )
        if arguments.rounds < 4:
            notes.append(
                "With fewer than 4 samples per side no difference can reach "
                "p < 0.05."
            )
    if instruction_report:
        notes.append("Instructions: " + instruction_report.summary())
        for program, case, label in instruction_report.unmatched:
            notes.append("{} {} ran only for {}.".format(program, case, label))
    notes += common.size_lines(sizes) + common.skipped_lines(sides)

    header, rows, right = combined_table(time_report, instruction_report)
    flagged = [row for row in rows if row[-1]]
    benchstat = run_benchstat(out) if time_report else None

    text = [title, subtitle, ""] + notes
    if rows:
        text += ["", common.text_table(header, rows, right)]
    if benchstat:
        text += ["", "benchstat base.txt head.txt", "", benchstat]

    markdown = ["## " + title, "", subtitle, ""]
    markdown += ["- " + note.strip() for note in notes] + [""]
    if flagged:
        markdown += [
            "### Flagged cases",
            "",
            common.markdown_table(header, flagged, right),
            "",
        ]
    if rows:
        markdown += [
            "<details><summary>All {} cases</summary>".format(len(rows)),
            "",
            common.markdown_table(header, rows, right),
            "",
            "</details>",
            "",
        ]
    if benchstat:
        markdown += [
            "<details><summary>benchstat base.txt head.txt</summary>",
            "",
            "```",
            benchstat,
            "```",
            "",
            "</details>",
            "",
        ]
    if time_report:
        markdown += [
            "Times are flagged at {:g}% and instruction counts at {:g}%: "
            "times on a shared machine differ by 10 to 30% between runs, "
            "while instruction counts are repeatable. The interval is the "
            "95% confidence interval of the change in time.".format(
                arguments.time_threshold, arguments.instruction_threshold
            ),
            "",
        ]
    common.emit(arguments, "\n".join(text), "\n".join(markdown))

    if (
        arguments.fail_on_increase
        and instruction_report
        and instruction_report.increases
    ):
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BenchmarkError as error:
        log("benchmark_compare: {}".format(error))
        sys.exit(2)
