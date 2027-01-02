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

With --out, the samples are also saved there in the Go benchmark format, as
base.txt and head.txt, for `benchstat base.txt head.txt`.

In practice this is Linux only. This script requires Python 3.8 (no extra
deps).
"""

import concurrent.futures
import functools
import json
import math
import re
import shutil
import statistics
import sys
import time

import benchmark_callgrind as common
from benchmark_callgrind import ROOT, BenchmarkError, log

SAMPLE_LINE = re.compile(r"^Benchmark(\S+)\s+\d+\s+(\S+) ns/op")

# Above this many samples in total, p-values and intervals come from the
# normal approximation instead of the exact distribution.
EXACT_LIMIT = 60
CONFIDENCE = 0.95
# A difference in time counts when its p-value is below this.
ALPHA = 0.05
# The time one sample should take, in milliseconds.
SAMPLE_MS = 50
# The finest resolution of the conformance digests.
MAX_RES = 3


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


def measure_times(sides, rounds):
    """Samples every case of every program, alternating between the sides.

    Returns {side label: {(program, case): [nanoseconds per iteration]}} and
    {side label: [lines of the Go benchmark format]}.
    """
    programs = sorted(set(sides[0].programs) & set(sides[1].programs))
    samples = {side.label: {} for side in sides}
    lines = {side.label: [] for side in sides}
    started = time.monotonic()
    for number in range(rounds):
        # The side that runs first alternates, so that neither is always the
        # one to run on a processor the other has just warmed up.
        order = sides if number % 2 == 0 else sides[::-1]
        for program in programs:
            for side in order:
                command = [side.programs[program], "--samples", 1]
                output = common.run(command + ["--sample-ms", SAMPLE_MS])
                for line in output.splitlines():
                    match = SAMPLE_LINE.match(line)
                    if match:
                        key = (program, match.group(1))
                        value = float(match.group(2))
                        samples[side.label].setdefault(key, []).append(value)
                        lines[side.label].append(line)
        elapsed = time.monotonic() - started
        log(f"timing: round {number + 1} of {rounds} done after {elapsed:.0f} s")
    return samples, lines


def compare_times(samples, threshold):
    """Returns {(program, case): (base median, head median, change in %,
    interval of the change in % or None, p, flag)}."""
    rows = {}
    for key, after in samples["head"].items():
        before = samples["base"].get(key)
        if not before:
            continue
        medians = statistics.median(before), statistics.median(after)
        change = common.percent_change(*medians)
        interval = ratio_interval(before, after)
        if interval:
            interval = tuple((bound - 1.0) * 100.0 for bound in interval)
        p = mann_whitney_p(before, after)
        flag = ""
        if p < ALPHA and abs(change) >= threshold:
            flag = "slower" if change > 0 else "faster"
        rows[key] = medians + (change, interval, p, flag)
    return rows


def time_summary(times, rounds, threshold):
    flags = [row[5] for row in times.values()]
    small = sum(1 for row in times.values() if row[4] < ALPHA and not row[5])
    mean = common.geometric_mean_change([row[:2] for row in times.values()])
    summary = (
        f"Time, median of {rounds} interleaved samples per side: "
        f"{len(times)} cases, {flags.count('slower')} at least {threshold:g}% "
        f"slower, {flags.count('faster')} at least {threshold:g}% faster "
        f"(p < {ALPHA:g}); {small} more differ at p < {ALPHA:g} by less than "
        f"that; geometric mean {common.format_percent(mean)}."
    )
    if rounds < 4:
        summary += f" With fewer than 4 samples per side no p is below {ALPHA:g}."
    return summary


def format_time(nanoseconds):
    """Formats a time with four significant digits and a unit."""
    value, unit = nanoseconds, "ns"
    for name, scale in (("s", 1e9), ("ms", 1e6), ("µs", 1e3)):
        if nanoseconds >= scale:
            value, unit = nanoseconds / scale, name
            break
    decimals = 3 if value < 10 else 2 if value < 100 else 1 if value < 1000 else 0
    return f"{value:.{decimals}f} {unit}"


def conformance_outputs(side):
    """Runs the conformance generator (dev-docs/conformance.md) of this
    working tree with the side's library.

    Returns ({(stream, what it covers): digest}, {file: [lines]}). The digests
    are of the discrete results, such as cell indexes, of every cell up to
    MAX_RES. The files are the samples of the conformance suite, which also
    hold floating-point results such as coordinates and areas.
    """
    target = side.build / "bin" / "mkConformance"
    out = side.build / "conformance"
    if out.exists():
        shutil.rmtree(out)
    common.run(["bash", ROOT / "scripts/conformance_digests.sh", target, out, MAX_RES])
    digests = {}
    for name in ("resolutions", "patterns"):
        for line in (out / "digests" / (name + ".jsonl")).read_text().splitlines():
            row = json.loads(line)
            what = (
                f"resolution {row['res']}"
                if "res" in row
                else f"{row['count']:,} patterns"
            )
            for stream, digest in row["sha256"].items():
                digests[(stream, what)] = digest
    command = [target, "-o", out / "suite"]
    for group in sorted((ROOT / "tests/inputfiles").iterdir()):
        if group.is_dir() and group.name != "digests":
            (out / "suite" / group.name).mkdir(parents=True)
            command += ["-g", group.name]
    common.run(command)
    files = {
        str(path.relative_to(out / "suite")): path.read_text().splitlines()
        for path in sorted((out / "suite").rglob("*.jsonl"))
    }
    return digests, files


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
        return f"{len(before):,} lines against {len(after or []):,}"
    changed = [pair for pair in zip(before, after) if pair[0] != pair[1]]
    try:
        largest = max(
            largest_difference(json.loads(old), json.loads(new)) for old, new in changed
        )
    except ValueError:
        largest = math.inf
    how = "not only in numbers"
    if not math.isinf(largest):
        how = f"numbers by at most {largest:.2g}"
    return f"{len(changed):,} of {len(before):,} lines, {how}"


def output_line(sides):
    """Says whether the two libraries give the same results."""
    generator = ROOT / "src/apps/testapps/mkConformance.c"
    for side in sides:
        target = side.build / "bin" / "mkConformance"
        failure = common.compile_against(side, generator, target)
        if failure:
            return (
                "**Output was not compared**: mkConformance does not build for "
                f"the {side.label}: {failure}. A change in speed may come with "
                "a change in results."
            )
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        (base_digests, base_files), (head_digests, head_files) = pool.map(
            conformance_outputs, sides
        )
    scope = (
        f"{len(base_digests)} digests of discrete results at resolutions 0 to "
        f"{MAX_RES}, {len(base_files)} files of sampled results including "
        "coordinates"
    )
    streams = {}
    for (stream, what), digest in base_digests.items():
        if head_digests.get((stream, what)) != digest:
            streams.setdefault(stream, []).append(what)
    differences = [
        f"digest of {stream} ({', '.join(what)})"
        for stream, what in sorted(streams.items())
    ]
    for name, lines in base_files.items():
        how = file_difference(lines, head_files.get(name))
        if how:
            differences.append(f"{name} ({how})")
    if not differences:
        return f"Output is identical ({scope})."
    return (
        f"**Output differs** between the two libraries ({scope}): "
        + "; ".join(differences)
        + "."
    )


def case_table(times, counts):
    """Returns header, rows and right-aligned columns of the per-case table."""
    header = ["Program", "Case", "Time base", "Time head", "Change"]
    header += ["95% interval", "p"]
    if counts is not None:
        header += ["Instr. base", "Instr. head", "Change"]
    header.append("Flag")
    counts = {key: c for key, c in (counts or {}).items() if len(c) == 2}
    rows = []
    for key in list(times) + [key for key in counts if key not in times]:
        row = [key[0].replace("benchmark", "", 1), key[1]]
        flags = []
        if key in times:
            before, after, change, interval, p, flag = times[key]
            row += [format_time(before), format_time(after)]
            row.append(common.format_percent(change))
            row.append("{:+.1f}% to {:+.1f}%".format(*interval) if interval else "n/a")
            row.append(f"{p:.3f}")
            flags.append(flag)
        else:
            row += [""] * 5
        if key in counts:
            before, after = counts[key]["base"], counts[key]["head"]
            change = common.percent_change(before, after)
            row += [common.format_count(before), common.format_count(after)]
            row.append(common.format_percent(change))
            flags.append(common.instruction_flag(change))
        elif len(header) > 8:
            row += [""] * 3
        row.append(", ".join(flag for flag in flags if flag))
        rows.append(row)
    return header, rows, set(range(2, len(header) - 1))


def main():
    parser = common.argument_parser(__doc__)
    parser.add_argument(
        "--rounds",
        type=int,
        default=10,
        metavar="N",
        help="samples of each case per side (default: 10)",
    )
    parser.add_argument(
        "--time-threshold",
        type=float,
        default=20.0,
        metavar="PERCENT",
        help=f"flag cases whose median time changes by this much with p below "
        f"{ALPHA:g} (default: 20)",
    )
    parser.add_argument(
        "--no-instructions", action="store_true", help="skip the instruction counts"
    )
    arguments = parser.parse_args()
    if arguments.rounds < 1:
        parser.error("--rounds must be at least 1")
    common.require_tools("bash", *([] if arguments.no_instructions else ["valgrind"]))
    with common.output_directory(arguments) as out:
        sides = common.prepare(arguments, out)
        # Timings first and alone: the other steps use every processor.
        samples, lines = measure_times(sides, arguments.rounds)
        times = compare_times(samples, arguments.time_threshold)
        counts = None
        if not arguments.no_instructions:
            counts = common.measure_instructions(sides)
        log("comparing the results of the two libraries")
        notes = [output_line(sides)]
        notes.append(time_summary(times, arguments.rounds, arguments.time_threshold))
        if counts is not None:
            notes.append(common.instruction_summary(counts))
        notes += common.size_lines(sides) + common.skipped_lines(sides)
        if arguments.out:
            for side in sides:
                text = "\n".join(lines[side.label]) + "\n"
                (out / (side.label + ".txt")).write_text(text)
        header, rows, right = case_table(times, counts)
        report = common.heading(sides) + ["- " + note for note in notes]
        report += [""] + common.table(header, rows, right)
        note = (
            f"Thresholds for flagging is {arguments.time_threshold:g}% clock time "
            f"or {common.THRESHOLD:g}% instruction count changes. Remember time "
            'can differ >=20% on a shared machine. The "interval" is the 95% '
            "confidence interval of the change in time."
        )
        common.report(arguments, report + ["", note])
    increased = any("more instructions" in row[-1] for row in rows)
    return 1 if arguments.fail_on_increase and increased else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BenchmarkError as error:
        log(f"benchmark_compare: {error}")
        sys.exit(2)
