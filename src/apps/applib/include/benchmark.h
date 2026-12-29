/*
 * Copyright 2017, 2026 Uber Technologies, Inc.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *         http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */
/** @file benchmark.h
 * @brief Benchmark harness functions and macros.
 *
 * A benchmark program is a list of cases between BEGIN_BENCHMARKS() and
 * END_BENCHMARKS(). Each case is a block of code to time:
 *
 *     BENCHMARK(cellToLatLng, 10000, {
 *         H3_EXPORT(cellToLatLng)(cell, &out);
 *         benchmarkUse(&out);
 *     });
 *
 * By default the harness finds how many iterations of the block take about
 * 50 milliseconds, then times that many iterations 10 times. Each of those
 * samples is printed as a line of the Go benchmark format
 * (https://go.dev/design/14313-benchmark-format), which tools such as
 * benchstat compare:
 *
 *     BenchmarkCellToLatLng 268435 184.32 ns/op
 *
 * A line starting with `#` follows each case with the median, minimum and
 * maximum of its samples, for reading without a tool.
 *
 * The number given to BENCHMARK is used when the amount of work has to be
 * the same in every run, as when instructions are counted instead of time:
 * with `--iterations-divisor N` each case runs once, for 1/N of that number
 * of iterations.
 *
 * Run a benchmark program with `--help` for its options.
 */

#ifndef BENCHMARK_H
#define BENCHMARK_H

#include <limits.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#define NOGDI
#include <Windows.h>
#else
#include <time.h>
#endif

#if defined(__GNUC__) || defined(__clang__)
#define BENCHMARK_NOINLINE __attribute__((noinline))
#elif defined(_MSC_VER)
#define BENCHMARK_NOINLINE __declspec(noinline)
#else
#define BENCHMARK_NOINLINE
#endif

/** Samples kept for the summary line of a case. More are still printed. */
#define BENCHMARK_MAX_SUMMARY_SAMPLES 1000

/** State of the case that is running. */
typedef struct {
    const char *name;
    /** Iterations in the next run of the case's block. */
    int iterations;
    /** Whether the number of iterations is still being worked out. */
    int calibrating;
    /** Samples left to take. */
    int samplesLeft;
    /** Samples taken, and their times in nanoseconds per iteration. */
    int numSamples;
    double samples[BENCHMARK_MAX_SUMMARY_SAMPLES];
    /** When the current run of the block started. */
    double start;
} BenchmarkCase;

/** Samples taken of each case (`--samples`). */
static int benchmarkSamples = 10;
/** Time one sample should take, in nanoseconds (`--sample-ms`). */
static double benchmarkSampleNanos = 50E6;
/**
 * If not 0, every case runs once, for its number of iterations divided by
 * this (`--iterations-divisor`).
 */
static int benchmarkIterationsDivisor = 0;
/** If set, only cases whose name contains this run (`--filter`). */
static const char *benchmarkFilter = NULL;
/** Whether to print the names of the cases without running them. */
static int benchmarkListOnly = 0;

/**
 * Number of benchmark cases currently running. Only written by the two
 * marker functions below, so that the compiler cannot remove their calls.
 */
static volatile int benchmarkCasesRunning = 0;

/**
 * Called immediately before the iterations of a benchmark case. A tool that
 * counts instructions can use this function and benchmarkCaseEnd to count
 * only the iterations of each case, for example Callgrind with
 * `--zero-before=benchmarkCaseBegin --dump-after=benchmarkCaseEnd`. See
 * scripts/benchmark_callgrind.py.
 */
static BENCHMARK_NOINLINE void benchmarkCaseBegin(void) {
    benchmarkCasesRunning++;
}

/** Called immediately after the iterations of a benchmark case. */
static BENCHMARK_NOINLINE void benchmarkCaseEnd(void) {
    benchmarkCasesRunning--;
}

#if defined(__GNUC__) || defined(__clang__)
/**
 * Makes the compiler treat the object `ptr` points to as read, so that the
 * code computing it cannot be removed as unused. Costs nothing at run time.
 * Call it on every result of a benchmark's block.
 */
static inline void benchmarkUse(const void *ptr) {
    __asm__ volatile("" : : "g"(ptr) : "memory");
}
#else
static const void *volatile benchmarkUsed;
/**
 * Makes the compiler treat the object `ptr` points to as used, so that the
 * code computing it cannot be removed. Call it on every result of a
 * benchmark's block.
 */
static inline void benchmarkUse(const void *ptr) { benchmarkUsed = ptr; }
#endif

/** Nanoseconds on a clock that only moves forward. */
static inline double benchmarkNow(void) {
#ifdef _WIN32
    LARGE_INTEGER count;
    LARGE_INTEGER frequency;
    QueryPerformanceFrequency(&frequency);
    QueryPerformanceCounter(&count);
    return (double)count.QuadPart / (double)frequency.QuadPart * 1E9;
#else
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (double)now.tv_sec * 1E9 + (double)now.tv_nsec;
#endif
}

static inline void benchmarkUsage(const char *program) {
    fprintf(stderr,
            "Usage: %s [options]\n"
            "  --samples N             samples to take of each case "
            "(default 10)\n"
            "  --sample-ms MS          time one sample should take "
            "(default 50)\n"
            "  --iterations-divisor N  run each case once, for 1/N of the "
            "iterations\n"
            "                          it declares, so that every run does "
            "the same work\n"
            "  --filter TEXT           only run cases whose name contains "
            "TEXT\n"
            "  --list                  print the names of the cases and "
            "exit\n",
            program);
}

/** Reads the command line of a benchmark program. */
static inline void benchmarkParseArgs(int argc, char *argv[]) {
    for (int a = 1; a < argc; a++) {
        const char *option = argv[a];
        const char *value = a + 1 < argc ? argv[a + 1] : NULL;
        int valid = 1;
        if (strcmp(option, "--list") == 0) {
            benchmarkListOnly = 1;
        } else if (!value) {
            valid = 0;
        } else if (strcmp(option, "--samples") == 0) {
            benchmarkSamples = atoi(value);
            valid = benchmarkSamples >= 1;
        } else if (strcmp(option, "--sample-ms") == 0) {
            benchmarkSampleNanos = atof(value) * 1E6;
            valid = benchmarkSampleNanos > 0;
        } else if (strcmp(option, "--iterations-divisor") == 0) {
            benchmarkIterationsDivisor = atoi(value);
            valid = benchmarkIterationsDivisor >= 1;
        } else if (strcmp(option, "--filter") == 0) {
            benchmarkFilter = value;
        } else {
            valid = 0;
        }
        if (!valid) {
            benchmarkUsage(argv[0]);
            exit(strcmp(option, "--help") == 0 ? 0 : 1);
        }
        if (strcmp(option, "--list") != 0) {
            a++;
        }
    }
}

/** Prints the name of a case as the Go benchmark format has it. */
static inline void benchmarkPrintName(const char *name) {
    char first = name[0];
    if (first >= 'a' && first <= 'z') {
        first = (char)(first - 'a' + 'A');
    }
    printf("Benchmark%c%s", first, name + 1);
}

/**
 * Starts a case. Returns 0 if the case is not to be run.
 * @param declaredIterations Iterations to run when every run has to do the
 * same work.
 */
static inline int benchmarkCaseStart(BenchmarkCase *benchmarkCase,
                                     const char *name, int declaredIterations) {
    if (benchmarkFilter && !strstr(name, benchmarkFilter)) {
        return 0;
    }
    if (benchmarkListOnly) {
        printf("%s\n", name);
        return 0;
    }
    benchmarkCase->name = name;
    benchmarkCase->numSamples = 0;
    if (benchmarkIterationsDivisor) {
        benchmarkCase->iterations =
            declaredIterations / benchmarkIterationsDivisor;
        if (benchmarkCase->iterations < 1) {
            benchmarkCase->iterations = 1;
        }
        benchmarkCase->calibrating = 0;
        benchmarkCase->samplesLeft = 1;
    } else {
        benchmarkCase->iterations = 1;
        benchmarkCase->calibrating = 1;
        benchmarkCase->samplesLeft = benchmarkSamples;
    }
    return 1;
}

static inline int benchmarkCompareDoubles(const void *a, const void *b) {
    const double x = *(const double *)a;
    const double y = *(const double *)b;
    return (x > y) - (x < y);
}

/** Prints the median, minimum and maximum of the samples of a case. */
static inline void benchmarkPrintSummary(BenchmarkCase *benchmarkCase) {
    const int n = benchmarkCase->numSamples;
    double *samples = benchmarkCase->samples;
    if (n < 2) {
        return;
    }
    qsort(samples, n, sizeof(double), benchmarkCompareDoubles);
    const double median =
        n % 2 ? samples[n / 2] : (samples[n / 2 - 1] + samples[n / 2]) / 2;
    printf("# %s: median %.2f ns/op, min %.2f, max %.2f, %d samples\n",
           benchmarkCase->name, median, samples[0], samples[n - 1], n);
}

/**
 * Returns whether the block of the case is to be run once more, and if so
 * starts timing it.
 */
static inline int benchmarkSampleStart(BenchmarkCase *benchmarkCase) {
    if (benchmarkCase->samplesLeft < 1) {
        benchmarkPrintSummary(benchmarkCase);
        fflush(stdout);
        return 0;
    }
    benchmarkCase->start = benchmarkNow();
    return 1;
}

/** Stops timing a run of the block of a case, and records it. */
static inline void benchmarkSampleEnd(BenchmarkCase *benchmarkCase) {
    const double elapsed = benchmarkNow() - benchmarkCase->start;
    const double iterations = benchmarkCase->iterations;

    if (benchmarkCase->calibrating) {
        double next;
        if (elapsed < benchmarkSampleNanos / 2 &&
            benchmarkCase->iterations < INT_MAX) {
            // Too short to tell how many iterations a sample needs. Aim past
            // the sample time, at most 100 times more iterations at once.
            double scale =
                elapsed > 0 ? 1.2 * benchmarkSampleNanos / elapsed : 100;
            scale = scale > 100 ? 100 : scale < 2 ? 2 : scale;
            next = ceil(iterations * scale);
        } else {
            benchmarkCase->calibrating = 0;
            next = floor(iterations * benchmarkSampleNanos / elapsed + 0.5);
        }
        next = next < 1 ? 1 : next > INT_MAX ? INT_MAX : next;
        if (benchmarkCase->calibrating || next != iterations) {
            benchmarkCase->iterations = (int)next;
            return;
        }
        // This run had the number of iterations of a sample, so it is one.
    }

    const double nanosPerIteration = elapsed / iterations;
    if (benchmarkCase->numSamples < BENCHMARK_MAX_SUMMARY_SAMPLES) {
        benchmarkCase->samples[benchmarkCase->numSamples++] = nanosPerIteration;
    }
    benchmarkCase->samplesLeft--;
    benchmarkPrintName(benchmarkCase->name);
    printf(" %d %.2f ns/op\n", benchmarkCase->iterations, nanosPerIteration);
}

#define BEGIN_BENCHMARKS()             \
    int main(int argc, char *argv[]) { \
        benchmarkParseArgs(argc, argv);

/**
 * A benchmark case whose name is a string, which may be made at run time.
 * Give parameters in the name as `/key=value`, for example
 * "latLngToCell/res=9", so that tools can group cases by them.
 *
 * BODY may use `i`, the number of the iteration, counted from 0.
 */
#define BENCHMARK_NAMED(NAME, ITERATIONS, BODY)                         \
    do {                                                                \
        static BenchmarkCase benchmarkCase;                             \
        if (benchmarkCaseStart(&benchmarkCase, (NAME), (ITERATIONS))) { \
            while (benchmarkSampleStart(&benchmarkCase)) {              \
                const int iterations = benchmarkCase.iterations;        \
                benchmarkCaseBegin();                                   \
                for (int i = 0; i < iterations; i++) {                  \
                    BODY;                                               \
                }                                                       \
                benchmarkCaseEnd();                                     \
                benchmarkSampleEnd(&benchmarkCase);                     \
            }                                                           \
        }                                                               \
    } while (0)

/** A benchmark case named by an identifier. */
#define BENCHMARK(NAME, ITERATIONS, BODY) \
    BENCHMARK_NAMED(#NAME, ITERATIONS, BODY)

#define END_BENCHMARKS() }

#endif
