// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

#define _GNU_SOURCE
#include <errno.h>
#include <inttypes.h>
#include <sched.h>
#include <setjmp.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

#include <linux/perf_event.h>

#if !defined(__aarch64__)
#error "This probe requires AArch64"
#endif

#define ARRAY_SIZE(array) (sizeof(array) / sizeof((array)[0]))
#define ARMV8_PMU_CYCLE_IDX 31U
#define BUSY_WAIT_NANOSECONDS 100000000L
#define CONFIG1_LONG (1ULL << 0)
#define CONFIG1_RDPMC (1ULL << 1)
#define SEQLOCK_RETRIES 1000

struct observation {
	int open_errno;
	uint32_t before_index;
	uint32_t index;
	uint16_t before_width;
	uint16_t width;
	int64_t before_offset;
	int64_t offset;
	uint64_t before_enabled;
	uint64_t enabled;
	uint64_t before_running;
	uint64_t running;
	uint64_t before;
	uint64_t after;
	uint64_t delta;
	int pmccntr_sigill;
};

#define READ_PMEVCNTR(index)                                                   \
	static uint64_t read_pmevcntr_##index(void)                              \
	{                                                                          \
		uint64_t value;                                                        \
		asm volatile("mrs %0, pmevcntr" #index "_el0" : "=r"(value));      \
		return value;                                                          \
	}

READ_PMEVCNTR(0);
READ_PMEVCNTR(1);
READ_PMEVCNTR(2);
READ_PMEVCNTR(3);
READ_PMEVCNTR(4);
READ_PMEVCNTR(5);
READ_PMEVCNTR(6);
READ_PMEVCNTR(7);
READ_PMEVCNTR(8);
READ_PMEVCNTR(9);
READ_PMEVCNTR(10);
READ_PMEVCNTR(11);
READ_PMEVCNTR(12);
READ_PMEVCNTR(13);
READ_PMEVCNTR(14);
READ_PMEVCNTR(15);
READ_PMEVCNTR(16);
READ_PMEVCNTR(17);
READ_PMEVCNTR(18);
READ_PMEVCNTR(19);
READ_PMEVCNTR(20);
READ_PMEVCNTR(21);
READ_PMEVCNTR(22);
READ_PMEVCNTR(23);
READ_PMEVCNTR(24);
READ_PMEVCNTR(25);
READ_PMEVCNTR(26);
READ_PMEVCNTR(27);
READ_PMEVCNTR(28);
READ_PMEVCNTR(29);
READ_PMEVCNTR(30);

static uint64_t read_pmccntr(void)
{
	uint64_t value;

	asm volatile("mrs %0, pmccntr_el0" : "=r"(value));
	return value;
}

static uint64_t (*const counter_readers[])(void) = {
	read_pmevcntr_0, read_pmevcntr_1, read_pmevcntr_2, read_pmevcntr_3,
	read_pmevcntr_4, read_pmevcntr_5, read_pmevcntr_6, read_pmevcntr_7,
	read_pmevcntr_8, read_pmevcntr_9, read_pmevcntr_10, read_pmevcntr_11,
	read_pmevcntr_12, read_pmevcntr_13, read_pmevcntr_14, read_pmevcntr_15,
	read_pmevcntr_16, read_pmevcntr_17, read_pmevcntr_18, read_pmevcntr_19,
	read_pmevcntr_20, read_pmevcntr_21, read_pmevcntr_22, read_pmevcntr_23,
	read_pmevcntr_24, read_pmevcntr_25, read_pmevcntr_26, read_pmevcntr_27,
	read_pmevcntr_28, read_pmevcntr_29, read_pmevcntr_30, read_pmccntr,
};

static sigjmp_buf counter_fault_jump;
static volatile sig_atomic_t counter_fault_armed;

static void sigill_handler(int signal_number)
{
	if (!counter_fault_armed)
		_exit(128 + signal_number);
	siglongjmp(counter_fault_jump, 1);
}

static int read_counter(uint32_t counter, uint64_t *value)
{
	if (counter >= ARRAY_SIZE(counter_readers))
		return -ERANGE;
	if (sigsetjmp(counter_fault_jump, 1)) {
		counter_fault_armed = 0;
		return -EFAULT;
	}
	counter_fault_armed = 1;
	*value = counter_readers[counter]();
	counter_fault_armed = 0;
	return 0;
}

static int pin_to_current_cpu(void)
{
	cpu_set_t mask;
	int cpu = sched_getcpu();

	if (cpu < 0)
		return -errno;
	CPU_ZERO(&mask);
	CPU_SET(cpu, &mask);
	if (sched_setaffinity(0, sizeof(mask), &mask))
		return -errno;
	return 0;
}

static int busy_wait(void)
{
	struct timespec start;
	struct timespec now;

	if (clock_gettime(CLOCK_MONOTONIC, &start))
		return -errno;
	do {
		asm volatile("" ::: "memory");
		if (clock_gettime(CLOCK_MONOTONIC, &now))
			return -errno;
	} while ((now.tv_sec - start.tv_sec) * 1000000000L +
		 now.tv_nsec - start.tv_nsec < BUSY_WAIT_NANOSECONDS);
	return 0;
}

static int read_self(volatile struct perf_event_mmap_page *pc,
		     struct observation *observation)
{
	uint64_t value = 0;

	for (int retry = 0; retry < SEQLOCK_RETRIES; retry++) {
		uint32_t sequence = pc->lock;
		uint32_t index;
		uint16_t width;
		int64_t offset;
		uint64_t enabled;
		uint64_t running;
		int rc;

		if (sequence & 1)
			continue;
		__atomic_thread_fence(__ATOMIC_SEQ_CST);
		if (!pc->cap_user_rdpmc)
			return -EACCES;
		index = pc->index;
		width = pc->pmc_width;
		offset = pc->offset;
		enabled = pc->time_enabled;
		running = pc->time_running;
		if (!index)
			return -EAGAIN;
		if (index > ARMV8_PMU_CYCLE_IDX + 1)
			return -ERANGE;
		if (width != 32 && width != 64)
			return -EOPNOTSUPP;
		rc = read_counter(index - 1, &value);
		__atomic_thread_fence(__ATOMIC_SEQ_CST);
		if (rc)
			return rc;
		if (pc->lock == sequence) {
			observation->index = index;
			observation->width = width;
			observation->offset = offset;
			observation->enabled = enabled;
			observation->running = running;
			observation->after = value;
			return 0;
		}
	}
	return -EAGAIN;
}

static int observe_event(uint64_t config, bool long_event, bool probe_pmccntr,
			 struct observation *observation)
{
	struct perf_event_attr attr;
	volatile struct perf_event_mmap_page *pc = MAP_FAILED;
	bool enabled = false;
	long page_size;
	uint64_t ignored;
	int fd;
	int rc = 0;

	memset(observation, 0, sizeof(*observation));
	observation->pmccntr_sigill = -1;
	memset(&attr, 0, sizeof(attr));
	attr.size = sizeof(attr);
	attr.type = PERF_TYPE_HARDWARE;
	attr.config = config;
	attr.config1 = CONFIG1_RDPMC | (long_event ? CONFIG1_LONG : 0);
	attr.disabled = 1;
	attr.pinned = 1;
	attr.exclude_kernel = 1;
	attr.exclude_hv = 1;

	fd = syscall(SYS_perf_event_open, &attr, 0, -1, -1, 0);
	if (fd < 0) {
		observation->open_errno = errno;
		return 0;
	}
	page_size = sysconf(_SC_PAGESIZE);
	if (page_size <= 0) {
		rc = -EINVAL;
		goto out;
	}
	pc = mmap(NULL, (size_t)page_size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
	if (pc == MAP_FAILED) {
		rc = -errno;
		goto out;
	}
	if (ioctl(fd, PERF_EVENT_IOC_RESET, 0)) {
		rc = -errno;
		goto out;
	}
	if (ioctl(fd, PERF_EVENT_IOC_ENABLE, 0)) {
		rc = -errno;
		goto out;
	}
	enabled = true;
	rc = read_self(pc, observation);
	if (rc)
		goto out;
	observation->before = observation->after;
	observation->before_index = observation->index;
	observation->before_width = observation->width;
	observation->before_offset = observation->offset;
	observation->before_enabled = observation->enabled;
	observation->before_running = observation->running;
	rc = busy_wait();
	if (rc)
		goto out;
	rc = read_self(pc, observation);
	if (rc)
		goto out;
	if (observation->before_index == observation->index &&
	    observation->before_width == observation->width &&
	    observation->before_offset == observation->offset) {
		observation->delta = observation->width == 64
			? observation->after - observation->before
			: (observation->after - observation->before) & 0xffffffffULL;
	}

	/* Keep the general counter active so this probes CR while ER is enabled. */
	if (probe_pmccntr) {
		rc = read_counter(ARMV8_PMU_CYCLE_IDX, &ignored);
		if (rc == -EFAULT) {
			observation->pmccntr_sigill = 1;
			rc = 0;
		} else if (!rc) {
			observation->pmccntr_sigill = 0;
		}
	}

out:
	if (enabled && ioctl(fd, PERF_EVENT_IOC_DISABLE, 0) && !rc)
		rc = -errno;
	if (pc != MAP_FAILED && munmap((void *)pc, (size_t)page_size) && !rc)
		rc = -errno;
	if (close(fd) && !rc)
		rc = -errno;
	return rc;
}

static void print_observation(const char *prefix,
			      const struct observation *observation)
{
	printf("\"%sopen_errno\":%d", prefix, observation->open_errno);
	if (observation->open_errno)
		return;
	printf(",\"%sbefore_index\":%u,\"%sindex\":%u", prefix,
	       observation->before_index, prefix, observation->index);
	printf(",\"%sbefore_width\":%u,\"%swidth\":%u", prefix,
	       observation->before_width, prefix, observation->width);
	printf(",\"%sbefore_offset\":%" PRId64 ",\"%soffset\":%" PRId64,
	       prefix, observation->before_offset, prefix, observation->offset);
	printf(",\"%sbefore_enabled\":%" PRIu64 ",\"%senabled\":%" PRIu64,
	       prefix, observation->before_enabled, prefix, observation->enabled);
	printf(",\"%sbefore_running\":%" PRIu64 ",\"%srunning\":%" PRIu64,
	       prefix, observation->before_running, prefix, observation->running);
	printf(",\"%sbefore\":%" PRIu64 ",\"%safter\":%" PRIu64,
	       prefix, observation->before, prefix, observation->after);
	printf(",\"%sdelta\":%" PRIu64, prefix, observation->delta);
	if (observation->pmccntr_sigill >= 0)
		printf(",\"%spmccntr_sigill\":%s", prefix,
		       observation->pmccntr_sigill ? "true" : "false");
}

int main(int argc, char **argv)
{
	struct sigaction action;
	struct sigaction old_action;
	struct observation probe;
	struct observation target;
	int rc;

	if (argc != 2 || (strcmp(argv[1], "el0") && strcmp(argv[1], "long64"))) {
		fprintf(stderr, "usage: %s el0|long64\n", argv[0]);
		return 2;
	}
	memset(&action, 0, sizeof(action));
	action.sa_handler = sigill_handler;
	sigemptyset(&action.sa_mask);
	if (sigaction(SIGILL, &action, &old_action)) {
		perror("sigaction");
		return 2;
	}
	rc = pin_to_current_cpu();
	if (rc) {
		errno = -rc;
		perror("sched_setaffinity");
		return 2;
	}

	if (!strcmp(argv[1], "el0")) {
		rc = observe_event(PERF_COUNT_HW_CPU_CYCLES, false, true, &target);
		if (!rc) {
			printf("{\"mode\":\"el0\",");
			print_observation("", &target);
			printf("}\n");
		}
	} else {
		rc = observe_event(PERF_COUNT_HW_INSTRUCTIONS, true, false, &probe);
		if (!rc)
			rc = observe_event(PERF_COUNT_HW_CPU_CYCLES, true, true, &target);
		if (!rc) {
			printf("{\"mode\":\"long64\",");
			print_observation("probe_", &probe);
			printf(",");
			print_observation("target_", &target);
			printf("}\n");
		}
	}
	if (rc) {
		errno = -rc;
		perror("olympus_pmccntr_probe");
	}
	if (sigaction(SIGILL, &old_action, NULL)) {
		perror("sigaction restore");
		return 2;
	}
	return rc ? (rc == -EAGAIN ? 3 : 2) : 0;
}
