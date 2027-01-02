/*
 * Copyright 2017 Uber Technologies, Inc.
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
 */

#ifndef BENCHMARK_H
#define BENCHMARK_H

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define MICROSECONDS_PER_SECOND 1E6
#define NANOSECONDS_PER_SECOND 1E9
#define NANOSECONDS_PER_MICROSECOND 1E3

#ifdef _WIN32

#define NOGDI
#include <Windows.h>

#define START_TIMER                   \
    LARGE_INTEGER start;              \
    LARGE_INTEGER freq;               \
    QueryPerformanceFrequency(&freq); \
    QueryPerformanceCounter(&start)

#define END_TIMER(var)                                                       \
    LARGE_INTEGER end;                                                       \
    QueryPerformanceCounter(&end);                                           \
    const long double var = ((long double)(end.QuadPart - start.QuadPart)) / \
                            freq.QuadPart * MICROSECONDS_PER_SECOND

#else  // !defined(_WIN32)

#include <time.h>

#define START_TIMER        \
    struct timespec start; \
    clock_gettime(CLOCK_MONOTONIC, &start)

#define END_TIMER(var)                                                \
    struct timespec end;                                              \
    clock_gettime(CLOCK_MONOTONIC, &end);                             \
    struct timespec elapsed;                                          \
    elapsed.tv_nsec = end.tv_nsec - start.tv_nsec;                    \
    elapsed.tv_sec = end.tv_sec - start.tv_sec;                       \
    if (elapsed.tv_nsec < 0) {                                        \
        elapsed.tv_sec--;                                             \
        elapsed.tv_nsec = NANOSECONDS_PER_SECOND + elapsed.tv_nsec;   \
    }                                                                 \
    const long double var =                                           \
        (elapsed.tv_sec * NANOSECONDS_PER_SECOND + elapsed.tv_nsec) / \
        NANOSECONDS_PER_MICROSECOND

#endif

#if defined(__GNUC__) || defined(__clang__)
#define BENCHMARK_NOINLINE __attribute__((noinline))
#elif defined(_MSC_VER)
#define BENCHMARK_NOINLINE __declspec(noinline)
#else
#define BENCHMARK_NOINLINE
#endif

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

/** Every case runs its number of iterations divided by this. */
static int benchmarkIterationsDivisor = 1;

/**
 * Reads the command line of a benchmark program. The only option is
 * `--iterations-divisor N`, which runs 1/N of the iterations of each case
 * (at least one). Use it to shorten a run under a tool such as Callgrind,
 * where the number of instructions per iteration does not depend on how
 * many iterations run.
 */
static void benchmarkParseArgs(int argc, char *argv[]) {
    for (int a = 1; a < argc; a++) {
        if (strcmp(argv[a], "--iterations-divisor") == 0 && a + 1 < argc) {
            benchmarkIterationsDivisor = atoi(argv[++a]);
            if (benchmarkIterationsDivisor < 1) {
                fprintf(stderr, "--iterations-divisor must be at least 1\n");
                exit(1);
            }
        } else {
            fprintf(stderr, "Usage: %s [--iterations-divisor N]\n", argv[0]);
            exit(1);
        }
    }
}

#define BEGIN_BENCHMARKS()             \
    int main(int argc, char *argv[]) { \
        benchmarkParseArgs(argc, argv);
#define BENCHMARK(NAME, ITERATIONS, BODY)                                      \
    do {                                                                       \
        const int iterations = (ITERATIONS) / benchmarkIterationsDivisor > 0   \
                                   ? (ITERATIONS) / benchmarkIterationsDivisor \
                                   : 1;                                        \
        const char *name = #NAME;                                              \
        START_TIMER;                                                           \
        benchmarkCaseBegin();                                                  \
        for (int i = 0; i < iterations; i++) {                                 \
            BODY;                                                              \
        }                                                                      \
        benchmarkCaseEnd();                                                    \
        END_TIMER(duration);                                                   \
        printf("\t-- %s: %Lf microseconds per iteration (%d iterations)\n",    \
               name, (duration / iterations), iterations);                     \
    } while (0)
#define END_BENCHMARKS() }

#endif
