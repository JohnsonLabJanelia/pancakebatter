// Per-CPU clock-fault spell recorder (the compositor-vsync-investigator's clockwatch, made permanent).
// Once per second, on every listed CPU: read the cycle counter and CLOCK_MONOTONIC_RAW 64 times, and
// log a line whenever that CPU's state changes, plus a heartbeat each minute. Unlike clock_watch.c
// (which checks every CPU only while a probe CPU is bad), this checks all listed CPUs every second, so
// each CPU's spells start and end at the second they happen.
//
// States: 0 good, 1 clock frozen (>= 60 of 64 consecutive reads equal), 2 clock and counter disagree
// (clock minus counter prediction > +1 ms or < -5 ms), 3 both. Line formats are the same as the
// original clockwatch, so the same tools read both:
//   <epoch> cpu N state a->b zero_steps z/64 tsc T ref_tsc R clock_minus_tsc_pred_ms X
//   <epoch> heartbeat bad_cpus N
//
// Output goes to LOGDIR/clockwatch-YYYYMMDD.log (UTC day), a new file each day; every file starts with
// a "# start" or "# continued" line that names the reference CPU and counter rate.
//
// It refuses any CPU outside the affinity it was started with (the unit's CPUAffinity, i.e. the
// non-isolated CPUs), and exits if it cannot pin to a CPU, so it never reads on the wrong one.
//
// Usage: clockwatch_spells LOGDIR REFCPU CPULIST      (CPULIST like 0,3-5,7)
#define _GNU_SOURCE
#include <errno.h>
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <x86intrin.h>

#define MAXCPU 1024

static cpu_set_t allowed;

static void pin(int c) {
    cpu_set_t s;
    CPU_ZERO(&s);
    CPU_SET(c, &s);
    if (sched_setaffinity(0, sizeof s, &s) != 0) {
        fprintf(stderr, "clockwatch_spells: cannot pin to cpu %d: %s\n", c, strerror(errno));
        exit(1);
    }
}

static long long clk(clockid_t id) {
    struct timespec t;
    clock_gettime(id, &t);
    return t.tv_sec * 1000000000LL + t.tv_nsec;
}

static int parse_list(const char *s, unsigned char *out) {
    int n = 0;
    while (*s) {
        char *end;
        long a = strtol(s, &end, 10), b;
        if (end == s || a < 0 || a >= MAXCPU) return -1;
        b = a;
        if (*end == '-') {
            s = end + 1;
            b = strtol(s, &end, 10);
            if (end == s || b < a || b >= MAXCPU) return -1;
        }
        for (long c = a; c <= b; c++) { if (!out[c]) n++; out[c] = 1; }
        if (*end == ',') end++;
        else if (*end) return -1;
        s = end;
    }
    return n;
}

static void usage(void) {
    fprintf(stderr, "usage: clockwatch_spells LOGDIR REFCPU CPULIST\n");
    exit(2);
}

// Open (append) the log for the current UTC day; returns the day number it is for.
static FILE *open_day(const char *dir, long *day) {
    time_t now = time(NULL);
    struct tm tm;
    gmtime_r(&now, &tm);
    char path[4096];
    snprintf(path, sizeof path, "%s/clockwatch-%04d%02d%02d.log", dir, tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday);
    FILE *f = fopen(path, "a");
    if (!f) { fprintf(stderr, "clockwatch_spells: cannot open %s: %s\n", path, strerror(errno)); exit(1); }
    *day = (long)(now / 86400);
    return f;
}

int main(int argc, char **argv) {
    if (argc != 4) usage();
    const char *dir = argv[1];
    char *end;
    long refl = strtol(argv[2], &end, 10);
    if (*end || refl < 0 || refl >= MAXCPU) usage();
    int ref = (int)refl;
    static unsigned char want[MAXCPU];
    if (parse_list(argv[3], want) <= 0) usage();

    if (sched_getaffinity(0, sizeof allowed, &allowed) != 0) { perror("sched_getaffinity"); return 1; }
    if (!CPU_ISSET(ref, &allowed)) { fprintf(stderr, "clockwatch_spells: ref cpu %d is outside my affinity\n", ref); return 2; }
    for (int c = 0; c < MAXCPU; c++)
        if (want[c] && !CPU_ISSET(c, &allowed)) {
            fprintf(stderr, "clockwatch_spells: cpu %d is outside my affinity (isolated?); refusing\n", c);
            return 2;
        }

    static int state[MAXCPU];
    unsigned aux;
    long beat = 0, day;
    FILE *out = open_day(dir, &day);

    pin(ref);
    long long r0 = clk(CLOCK_MONOTONIC_RAW);
    unsigned long long t0 = __rdtscp(&aux);
    struct timespec half = {0, 500000000};
    nanosleep(&half, 0);
    long long r1 = clk(CLOCK_MONOTONIC_RAW);
    unsigned long long t1 = __rdtscp(&aux);
    double hz = (double)(t1 - t0) / ((r1 - r0) / 1e9);
    fprintf(out, "# start epoch %.3f ref cpu %d tsc %.3f MHz cpus %s\n", clk(CLOCK_REALTIME) / 1e9, ref, hz / 1e6, argv[3]);
    fflush(out);

    for (;;) {
        long today = (long)(time(NULL) / 86400);
        if (today != day) {
            fclose(out);
            out = open_day(dir, &day);
            fprintf(out, "# continued epoch %.3f ref cpu %d tsc %.3f MHz cpus %s\n", clk(CLOCK_REALTIME) / 1e9, ref, hz / 1e6, argv[3]);
        }
        int bad = 0;
        pin(ref);
        long long rr = clk(CLOCK_MONOTONIC_RAW);
        unsigned long long tr = __rdtscp(&aux);
        for (int c = 0; c < MAXCPU; c++) {
            if (!want[c]) continue;
            pin(c);
            unsigned long long a = __rdtscp(&aux);
            long long first = clk(CLOCK_MONOTONIC_RAW), p = first, q;
            int z = 0;
            for (int k = 0; k < 64; k++) { q = clk(CLOCK_MONOTONIC_RAW); if (q == p) z++; p = q; }
            double pred = rr + (double)((long long)(a - tr)) / hz * 1e9;
            double off_ms = (first - pred) / 1e6;
            int st = (z >= 60) ? 1 : 0;
            if (off_ms > 1.0 || off_ms < -5.0) st |= 2;
            if (st) bad++;
            if (st != state[c]) {
                fprintf(out, "%.3f cpu %d state %d->%d zero_steps %d/64 tsc %llu ref_tsc %llu clock_minus_tsc_pred_ms %.3f\n",
                        clk(CLOCK_REALTIME) / 1e9, c, state[c], st, z, a, tr, off_ms);
                state[c] = st;
            }
        }
        pin(ref);
        if (++beat % 60 == 0) fprintf(out, "%.3f heartbeat bad_cpus %d\n", clk(CLOCK_REALTIME) / 1e9, bad);
        if (fflush(out) != 0) { fprintf(stderr, "clockwatch_spells: write failed: %s\n", strerror(errno)); return 1; }
        struct timespec w = {1, 0};
        nanosleep(&w, 0);
    }
}
