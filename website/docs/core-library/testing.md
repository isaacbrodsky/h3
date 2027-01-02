---
id: testing
title: Testing strategy
sidebar_label: Testing strategy
slug: /core-library/testing
---

The H3 developers try to ensure the robustness and reliability of the H3 library. Tools used to do this include defensive code, unit tests with coverage reporting, and fuzzing.

The H3 library may despite these efforts behave unexpectedly; in these cases the developers
[welcome feedback and contributions](https://github.com/uber/h3/blob/master/CONTRIBUTING.md).

## Unit testing

Github Actions are used to run the H3 test suite for every commit. A variety of configurations, described below, are tested.

Coverage information is collected in Coveralls. Because of the self-contained nature of the H3 library, we seek to have as close to 100% code coverage as possible.

| Operating system | Compiler    | Build type     | Processor architecture | Special notes
| ---------------- | ----------- | -------------- | ---------------------- | -------------
| Linux (Ubuntu)   | Clang       | Debug, Release | x64                    | clang-format is used to ensure all code is consistently formatted
| Linux            | Clang       | Debug          | x64                    | An additional copy of the job runs with [Valgrind](https://valgrind.org/)
| Linux            | Clang       | Debug          | x64                    | An additional copy of the job runs with coverage reporting, and excerising the `H3_PREFIX` mechanism.
| Linux            | gcc         | Debug, Release | x64                    |
| Mac OS           | Apple Clang | Debug, Release | x64                    |
| Windows          | MSVC        | Debug, Release | x64                    | Static library
| Windows          | MSVC        | Debug, Release | x86                    | Static library
| Windows          | MSVC        | Debug, Release | x64                    | Dynamic library; testing is not run in this configuration
| Windows          | MSVC        | Debug, Release | x86                    | Dynamic library; testing is not run in this configuration

## Defensive code

H3 uses preprocessor macros borrowed from [SQLite's testing methodology](https://www.sqlite.org/testing.html) to include defensive code in the library. Defensive code is code that handles error conditions for which there are no known test cases to demonstrate it. The lack of known test cases means that without the macros, the defensive cases could inappropriately reduce coverage metrics, disincentivizing including them. The macros behave differently, depending on the build configuration:

* Under release builds of the library (`CMAKE_BUILD_TYPE=Release`), the defensive code is included without modification. These branches are intended to be very simple (usually only `return`ing an error code and possibly `free`ing some resources) and to be visually inspectable.

* Under debug builds of the library (`CMAKE_BUILD_TYPE=Debug`), the defensive code is included and `assert` calls are included if the defensive code is invoked. Any unit test or fuzzer which can demonstrate the defensive code is actually reached will trigger a test failure and the developers can be alerted to cover the defensive code in unit tests.

* Under coverage builds of the library (`CMAKE_BUILD_TYPE=Debug ENABLE_COVERAGE=ON`), the defensive code is not included by replacing its condition with a constant value. The compiler removes the defensive code and it is not counted in coverage metrics. This is intended only for determining test coverage of the library.

## Benchmarks

H3 uses benchmarks to offer a comparison of the library's performance between revisions. The benchmark programs are in `src/apps/benchmarks`. Build with `CMAKE_BUILD_TYPE=Release` and run them all with `make benchmarks`, or run one program from `build/bin`.

Each program times a list of cases. For each case it finds how many iterations take about 50 milliseconds, then times that many iterations 10 times. Each of those samples is printed as a line of the [Go benchmark format](https://go.dev/design/14313-benchmark-format), followed by a summary of the case:

```
BenchmarkLatLngToCell 218389 229.39 ns/op
...
# latLngToCell: median 228.96 ns/op, min 227.74, max 231.19, 10 samples
```

Tools that read the format, such as [benchstat](https://pkg.go.dev/golang.org/x/perf/cmd/benchstat), can compare the output of two runs. `--samples` and `--sample-ms` change the number and the length of the samples, `--filter` selects cases by name, and `--help` lists all options.

When adding a case, pass every result to `benchmarkUse`, so that the compiler cannot remove the code that computes it:

```c
BENCHMARK(cellToLatLng, 10000, {
    H3_EXPORT(cellToLatLng)(cell, &out);
    benchmarkUse(&out);
});
```

`benchmarkH3Api` times the indexing functions on one input. `benchmarkIndexing` times them on sets of inputs with a fixed seed: points spread over the globe, points in one city, and points near pentagons, at several resolutions. Prefer the latter when judging a change to those functions, as a processor predicts the branches of a single repeated input perfectly.

### Comparing two revisions

A time means little on its own, and two runs of a benchmark made at different times on a shared machine often differ by more than the change being measured. To measure a change, run:

```
scripts/benchmark_compare.py master
```

This compares `master` with the working tree. For both revisions the library is built with identical compiler flags. The benchmark programs themselves come from the current working tree. To compare two revisions with each other, without the working tree, give both on the command line, the base first: `scripts/benchmark_compare.py master my-branch`.

The report has four parts:

* **Output**: the [conformance generator](https://github.com/uber/h3/blob/master/dev-docs/conformance.md) runs with both libraries and what it writes is compared exactly, so that a change in speed is never shown without the change in results that may explain it. This covers the digests of the discrete results of every cell at coarse resolutions, and sampled results including coordinates. A difference in the last digits of a coordinate is reported too; the conformance tests decide whether it is within tolerance.
* **Time**: the programs run alternately for the two libraries, 10 times each. For every case the report gives the median time of each, the change, a 95% confidence interval for the change, and the p-value of the Mann-Whitney U test (the same test benchstat uses).
* **Instructions**: [Callgrind](https://valgrind.org/docs/manual/cl-manual.html) counts instructions executed between the `benchmarkCaseBegin` and `benchmarkCaseEnd` markers of `benchmark.h`. (Not clock timing.)
* **Size**: the code and data of the two static libraries.

Read the time and the instruction count of a case together:

* Times vary. On a hosted CI runner they differ by 10 to 30% between runs, so a time is only flagged when its median changes by at least 20% with p below 0.05. On a quiet machine smaller changes can be trusted; pass a lower `--time-threshold`, and more `--rounds` for a narrower interval. With 100 cases, about 5 have p below 0.05 by chance.
* Instruction counts are flagged when they change by 1%. They indicate that a change in code happens, and can show that it is algorithmically performing less work. That said, instruction counts do not prove a branch is faster or slower. Other effects such as cache, branch prediction, and the speed of instructions can still dominate.
* A case can get several percent faster or slower without executing different instructions, because a change elsewhere in the library moved its code to other addresses. If the time of a case changes and its instruction count does not, the change is unlikely to be one to rely on.

In practice this is Linux only. This script requires Python 3.8 (no extra dependencies). `--no-instructions` skips Callgrind. Builds are made in a temporary directory. `--out DIR` keeps them in `DIR`, along with the samples as `base.txt` and `head.txt` in the Go benchmark format, for `benchstat base.txt head.txt`. `scripts/benchmark_callgrind.py` runs the instruction counts alone, which takes about a minute.

The comparison runs for each pull request in Github Actions, against the base of the pull request, with Clang and GCC. The result is in the summary of the `test-bench-compare` job.

## Fuzzers

H3 uses [fuzzers](https://github.com/uber/h3/tree/master/src/apps/fuzzers) to find novel inputs that crash or result in other undefined behavior.

On each commit, CI is triggered to run [OSS-Fuzz](https://github.com/google/oss-fuzz/tree/master/projects/h3) for H3. OSS-Fuzz regularly runs fuzzers against the latest development version of H3 and reports newly discovered issues to the H3 core maintainers.
