// SPDX-License-Identifier: GPL-2.0
/*
 * Count one uncore PMU event for N seconds and print the delta.
 *
 * perf(1) attaches per-task semantics even in system-wide mode, which uncore
 * PMUs reject with EINVAL. This tool opens the counter directly with
 * pid=-1 and flags=0, which is the calling convention uncore requires.
 *
 * The tool only measures. Traffic correlation is done by the caller:
 * run it once on an idle system, then again while generating PCIe traffic
 * through the target root complex, and compare the two rates.
 *
 * The CPU is picked from the PMU's own cpumask (uncore counters only count
 * on their affiliated CPUs). Events needing filter parameters are rejected
 * instead of being silently miscounted.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/perf_event.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

static int pmu_type(const char *pmu)
{
	char path[512];
	int type;
	FILE *f;

	snprintf(path, sizeof(path), "/sys/bus/event_source/devices/%s/type", pmu);
	f = fopen(path, "r");
	if (!f)
		return -1;
	if (fscanf(f, "%d", &type) != 1)
		type = -1;
	fclose(f);
	return type;
}

static int event_code(const char *pmu, const char *event, unsigned long long *out)
{
	char path[512], buf[256];
	FILE *f;
	char *p;

	snprintf(path, sizeof(path), "/sys/bus/event_source/devices/%s/events/%s",
		 pmu, event);
	f = fopen(path, "r");
	if (!f)
		return -1;
	p = fgets(buf, sizeof(buf), f);
	fclose(f);
	if (!p)
		return -1;
	if (strstr(buf, "filter")) {
		fprintf(stderr, "%s: event needs filter parameters, refusing to guess\n",
			event);
		return -1;
	}
	p = strstr(buf, "event=");
	if (!p)
		return -1;
	*out = strtoull(p + 6, NULL, 0);
	return 0;
}

/* Return the first CPU in the PMU's cpumask, or 0 when no cpumask exists. */
static int pmu_first_cpu(const char *pmu)
{
	char path[512], buf[256];
	FILE *f;
	int cpu = 0;

	snprintf(path, sizeof(path), "/sys/bus/event_source/devices/%s/cpumask", pmu);
	f = fopen(path, "r");
	if (!f) {
		fprintf(stderr, "%s: no cpumask file, defaulting to CPU0\n", pmu);
		return 0;
	}
	if (fgets(buf, sizeof(buf), f))
		cpu = atoi(buf); /* "3", "0-3" and "0,2" all start with the first CPU */
	fclose(f);
	return cpu;
}

static long open_counter(unsigned int type, unsigned long long config, int cpu)
{
	struct perf_event_attr attr;

	memset(&attr, 0, sizeof(attr));
	attr.type = type;
	attr.size = sizeof(attr);
	attr.config = config;
	/* disabled=0, inherit=0, no task attachment: uncore requires this. */
	return syscall(SYS_perf_event_open, &attr, -1, cpu, -1, 0);
}

static int read_count(long fd, unsigned long long *out)
{
	ssize_t n = read(fd, out, sizeof(*out));

	if (n != sizeof(*out))
		return -1;
	return 0;
}

int main(int argc, char **argv)
{
	const char *pmu, *event;
	unsigned long long code, before, after;
	int type, cpu, seconds;
	long fd;

	if (argc != 4) {
		fprintf(stderr, "usage: %s <pmu> <event> <seconds>\n", argv[0]);
		return 2;
	}
	pmu = argv[1];
	event = argv[2];
	seconds = atoi(argv[3]);
	if (seconds <= 0) {
		fprintf(stderr, "seconds must be positive\n");
		return 2;
	}

	type = pmu_type(pmu);
	if (type < 0 || event_code(pmu, event, &code)) {
		fprintf(stderr, "cannot read the PMU type or event code for %s/%s\n",
			pmu, event);
		return 2;
	}
	cpu = pmu_first_cpu(pmu);

	fd = open_counter(type, code, cpu);
	if (fd < 0) {
		fprintf(stderr, "perf_event_open(%s/%s, cpu=%d) failed: %s\n",
			pmu, event, cpu, strerror(errno));
		return 1;
	}
	if (read_count(fd, &before)) {
		perror("baseline read");
		close(fd);
		return 1;
	}
	sleep(seconds);
	if (read_count(fd, &after)) {
		perror("read");
		close(fd);
		return 1;
	}
	close(fd);

	printf("pmu=%s event=%s cpu=%d seconds=%d\n", pmu, event, cpu, seconds);
	printf("count_delta=%llu\n", after - before);
	printf("rate_per_sec=%.1f\n", (double)(after - before) / seconds);
	return 0;
}
