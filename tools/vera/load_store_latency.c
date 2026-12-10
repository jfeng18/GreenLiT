// SPDX-License-Identifier: GPL-2.0
/*
 * Measure Tegra410 load_average_latency with raw perf counters, no perf(1).
 *
 * The upstream fix changes the metric from MEM_ACCESS_RD_PERCYC / MEM_ACCESS
 * (where MEM_ACCESS is RD+WR) to dividing by MEM_ACCESS_RD only. With a pure
 * store workload the old formula under-reports load latency, which is exactly
 * what this program demonstrates on real hardware.
 *
 * It opens the counters with flags cleared (uncore PMUs reject per-task events,
 * which is what perf(1) currently sets), runs a pure-load or pure-store loop,
 * and prints both formulas side by side.
 *
 * Event codes are read from the PMU's own sysfs events/ entries, so nothing is
 * hardcoded against a particular PMU revision.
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

static int event_code(const char *pmu, const char *event, unsigned long long *out)
{
	char path[512], buf[128];
	FILE *f;

	snprintf(path, sizeof(path), "/sys/bus/event_source/devices/%s/events/%s",
		 pmu, event);
	f = fopen(path, "r");
	if (!f)
		return -1;
	if (!fgets(buf, sizeof(buf), f)) {
		fclose(f);
		return -1;
	}
	fclose(f);
	/* The entries look like "event=0x121" or "event=0x121,filter=..." */
	char *p = strstr(buf, "event=");
	if (!p)
		return -1;
	*out = strtoull(p + 6, NULL, 0);
	return 0;
}

static int pmu_type(const char *pmu)
{
	char path[512];
	int type;

	snprintf(path, sizeof(path), "/sys/bus/event_source/devices/%s/type", pmu);
	FILE *f = fopen(path, "r");
	if (!f || fscanf(f, "%d", &type) != 1)
		return -1;
	if (f)
		fclose(f);
	return type;
}

static void workload(int store, size_t bytes, int seconds)
{
	volatile unsigned char *buf;
	size_t i;
	time_t end;

	buf = malloc(bytes);
	if (!buf) {
		perror("malloc");
		exit(2);
	}
	memset((void *)buf, 1, bytes);
	end = time(NULL) + seconds;
	while (time(NULL) < end) {
		for (i = 0; i < bytes; i += 64) {
			if (store)
				buf[i] = (unsigned char)i;
			else
				(void)buf[i];
		}
	}
	free((void *)buf);
}

int main(int argc, char **argv)
{
	if (argc < 4) {
		fprintf(stderr,
			"usage: %s <pmu> <percyc_event> <mem_access_rd_event> "
			"[mem_access_wr_event] [load|store] [seconds]\n", argv[0]);
		return 2;
	}
	const char *pmu = argv[1];
	int store = argc > 5 && !strcmp(argv[5], "store");
	int seconds = argc > 6 ? atoi(argv[6]) : 5;
	unsigned long long percyc_code, rd_code, wr_code = 0;
	int type = pmu_type(pmu);

	if (type < 0 || event_code(pmu, argv[2], &percyc_code) ||
	    event_code(pmu, argv[3], &rd_code)) {
		fprintf(stderr, "cannot read the PMU type or event codes\n");
		return 2;
	}
	if (argc > 4 && event_code(pmu, argv[4], &wr_code)) {
		fprintf(stderr, "cannot read the write-access event code\n");
		return 2;
	}

	long fd_percyc = open_counter(type, percyc_code, 0);
	long fd_rd = open_counter(type, rd_code, 0);
	long fd_wr = argc > 4 ? open_counter(type, wr_code, 0) : -1;
	if (fd_percyc < 0 || fd_rd < 0 || (argc > 4 && fd_wr < 0)) {
		fprintf(stderr, "perf_event_open failed: %s\n", strerror(errno));
		return 1;
	}

	workload(store, 64 * 1024 * 1024, seconds);

	unsigned long long percyc = 0, rd = 0, wr = 0;
	if (read(fd_percyc, &percyc, sizeof(percyc)) < 0 ||
	    read(fd_rd, &rd, sizeof(rd)) < 0 ||
	    (fd_wr >= 0 && read(fd_wr, &wr, sizeof(wr)) < 0)) {
		perror("read");
		return 1;
	}

	printf("pmu=%s mode=%s\n", pmu, store ? "store" : "load");
	printf("  %s = %llu\n", argv[2], percyc);
	printf("  %s = %llu\n", argv[3], rd);
	if (fd_wr >= 0)
		printf("  %s = %llu\n", argv[4], wr);
	double old = rd + wr ? (double)percyc / (double)(rd + wr) : 0.0;
	double fixed = rd ? (double)percyc / (double)rd : 0.0;
	printf("  old formula (RD_PERCYC / (RD+WR)) = %.4f\n", old);
	printf("  fixed formula (RD_PERCYC / RD)    = %.4f\n", fixed);
	return 0;
}
