/*
 * Copyright 2026 Uber Technologies, Inc.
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
/** @file
 * @brief Benchmarks of latLngToCell, cellToLatLng and cellToBoundary on sets
 * of inputs with different distributions, at several resolutions.
 *
 * benchmarkH3Api times the same functions on one input at one resolution.
 * Every call then takes the same branches, which a processor predicts
 * perfectly, so it shows the best case. The sets here show what the functions
 * cost when the icosahedron face, the base cell and the digits change from
 * one call to the next, as they do for most callers:
 *
 * - `uniform`: points spread evenly over the globe. Consecutive points are on
 *   unrelated faces, the hardest case to predict.
 * - `city`: points in a box of half a degree, about 50 km, around San
 *   Francisco. One face, different cells.
 * - `fixed`: one point, as in benchmarkH3Api.
 * - `pentagon`: points within about 3 degrees of the center of one of the 12
 *   resolution 0 pentagons, which take the code paths for pentagon
 *   distortion.
 *
 * The points come from a generator with a fixed seed, so every run and every
 * build of the library is given the same inputs. For cellToLatLng and
 * cellToBoundary the inputs are the cells of the points.
 */

#include <math.h>
#include <stdint.h>
#include <stdio.h>

#include "benchmark.h"
#include "constants.h"
#include "h3api.h"

/** Inputs in a set. A power of 2, so that an index wraps with a mask. */
#define NUM_INPUTS 8192
#define INPUT(i) ((i) & (NUM_INPUTS - 1))
/**
 * Iterations when every run has to do the same work. With the divisor of 10
 * that scripts/benchmark_callgrind.py uses, each input is used exactly once.
 */
#define DECLARED_ITERATIONS (10 * NUM_INPUTS)

#define NUM_PENTAGONS 12
#define NUM_RESOLUTIONS 4

typedef enum {
    WORKLOAD_UNIFORM,
    WORKLOAD_CITY,
    WORKLOAD_FIXED,
    WORKLOAD_PENTAGON,
    NUM_WORKLOADS
} Workload;

static const char *const WORKLOAD_NAMES[NUM_WORKLOADS] = {"uniform", "city",
                                                          "fixed", "pentagon"};
static const int RESOLUTIONS[NUM_RESOLUTIONS] = {0, 5, 10, 15};

static LatLng points[NUM_INPUTS];
static H3Index cells[NUM_INPUTS];

static uint64_t randomState;

/** xorshift64: the same sequence on every platform. */
static uint64_t randomBits(void) {
    randomState ^= randomState << 13;
    randomState ^= randomState >> 7;
    randomState ^= randomState << 17;
    return randomState;
}

/** A number in [0, 1). */
static double randomUnit(void) {
    return (double)(randomBits() >> 11) * (1.0 / 9007199254740992.0);
}

/** Fills `points` with the inputs of a workload. */
static void generatePoints(Workload workload) {
    LatLng pentagonCenters[NUM_PENTAGONS];
    H3Index pentagons[NUM_PENTAGONS];
    H3_EXPORT(getPentagons)(0, pentagons);
    for (int p = 0; p < NUM_PENTAGONS; p++) {
        H3_EXPORT(cellToLatLng)(pentagons[p], &pentagonCenters[p]);
    }

    randomState = UINT64_C(0x9E3779B97F4A7C15);
    for (int n = 0; n < NUM_INPUTS; n++) {
        switch (workload) {
            case WORKLOAD_UNIFORM:
                // Uniform over the sphere's area, not over latitude.
                points[n].lat = asin(2.0 * randomUnit() - 1.0);
                points[n].lng = (2.0 * randomUnit() - 1.0) * M_PI;
                break;
            case WORKLOAD_CITY:
                points[n].lat =
                    H3_EXPORT(degsToRads)(37.5 + 0.5 * randomUnit());
                points[n].lng =
                    H3_EXPORT(degsToRads)(-122.6 + 0.5 * randomUnit());
                break;
            case WORKLOAD_FIXED:
                points[n].lat = 0.659966917655;
                points[n].lng = -2.1364398519396;
                break;
            default: {
                const LatLng center =
                    pentagonCenters[randomBits() % NUM_PENTAGONS];
                points[n].lat = center.lat + (randomUnit() - 0.5) * 0.1;
                points[n].lng = center.lng + (randomUnit() - 0.5) * 0.1;
                break;
            }
        }
    }
}

BEGIN_BENCHMARKS();

char name[64];

for (int workload = 0; workload < NUM_WORKLOADS; workload++) {
    generatePoints((Workload)workload);

    for (int r = 0; r < NUM_RESOLUTIONS; r++) {
        const int res = RESOLUTIONS[r];
        for (int n = 0; n < NUM_INPUTS; n++) {
            if (H3_EXPORT(latLngToCell)(&points[n], res, &cells[n])) {
                printf("Failed\n");
                return 1;
            }
        }

        snprintf(name, sizeof(name), "latLngToCell/inputs=%s/res=%d",
                 WORKLOAD_NAMES[workload], res);
        BENCHMARK_NAMED(name, DECLARED_ITERATIONS, {
            H3Index out;
            H3_EXPORT(latLngToCell)(&points[INPUT(i)], res, &out);
            benchmarkUse(&out);
        });

        snprintf(name, sizeof(name), "cellToLatLng/inputs=%s/res=%d",
                 WORKLOAD_NAMES[workload], res);
        BENCHMARK_NAMED(name, DECLARED_ITERATIONS, {
            LatLng out;
            H3_EXPORT(cellToLatLng)(cells[INPUT(i)], &out);
            benchmarkUse(&out);
        });

        snprintf(name, sizeof(name), "cellToBoundary/inputs=%s/res=%d",
                 WORKLOAD_NAMES[workload], res);
        BENCHMARK_NAMED(name, DECLARED_ITERATIONS, {
            CellBoundary out;
            H3_EXPORT(cellToBoundary)(cells[INPUT(i)], &out);
            benchmarkUse(&out);
        });
    }
}

END_BENCHMARKS();
