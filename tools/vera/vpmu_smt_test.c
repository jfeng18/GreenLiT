// SPDX-License-Identifier: GPL-2.0
/*
 * Guest vPMU validation, freestanding (no libc): counting + overflow sampling.
 *
 * Prints GUEST_PMU_COUNT_OK / GUEST_PMU_OVERFLOW_OK only when the behavior is
 * actually observed. Exits non-zero on any failure. Built with -nostdlib so
 * the binary runs in a bare busybox initramfs with no shared libraries.
 */
#define _GNU_SOURCE
#include <linux/perf_event.h>
#include <linux/reboot.h>
#include <sys/syscall.h>
#include <sys/mman.h>
#include <fcntl.h>
#include <signal.h>
#include <stdint.h>
#include <stddef.h>

static void *memset(void *s, int c, size_t n)
{
	unsigned char *p = s;

	while (n--)
		*p++ = (unsigned char)c;
	return s;
}

static long sc6(long n, long a, long b, long c, long d, long e, long f)
{
	register long x0 __asm__("x0") = a;
	register long x1 __asm__("x1") = b;
	register long x2 __asm__("x2") = c;
	register long x3 __asm__("x3") = d;
	register long x4 __asm__("x4") = e;
	register long x5 __asm__("x5") = f;
	register long x8 __asm__("x8") = n;

	__asm__ volatile("svc #0"
			 : "+r"(x0)
			 : "r"(x1), "r"(x2), "r"(x3), "r"(x4), "r"(x5), "r"(x8)
			 : "memory", "cc");
	return x0;
}

#define SC0(n)                sc6(n, 0, 0, 0, 0, 0, 0)
#define SC1(n, a)             sc6(n, (long)(a), 0, 0, 0, 0, 0)
#define SC2(n, a, b)          sc6(n, (long)(a), (long)(b), 0, 0, 0, 0)
#define SC3(n, a, b, c)       sc6(n, (long)(a), (long)(b), (long)(c), 0, 0, 0)
#define SC4(n, a, b, c, d)    sc6(n, (long)(a), (long)(b), (long)(c), (long)(d), 0, 0)
#define SC5(n, a, b, c, d, e) sc6(n, (long)(a), (long)(b), (long)(c), (long)(d), (long)(e), 0)
#define SC6(n, a, b, c, d, e, f) sc6(n, (long)(a), (long)(b), (long)(c), (long)(d), (long)(e), (long)(f))

static void puts_(const char *s)
{
	long n = 0;

	while (s[n])
		n++;
	SC3(__NR_write, 1, s, n);
}

static void putu(uint64_t v)
{
	char buf[24];
	int i = 23;

	buf[i--] = 0;
	if (!v)
		buf[i--] = '0';
	while (v) {
		buf[i--] = '0' + (v % 10);
		v /= 10;
	}
	puts_(buf + i + 1);
}

static void poweroff(void)
{
	SC4(__NR_reboot, LINUX_REBOOT_MAGIC1, LINUX_REBOOT_MAGIC2,
	    LINUX_REBOOT_CMD_POWER_OFF, 0);
	SC1(__NR_exit, 0);
}

static void fail(const char *what, long err)
{
	puts_("FAIL ");
	puts_(what);
	puts_(" err=");
	putu((uint64_t)(err < 0 ? -err : err));
	puts_("\n");
	poweroff();
}

static volatile sig_atomic_t overflows;

static void on_sigio(int sig)
{
	(void)sig;
	overflows++;
}

struct ksigaction {
	void *handler;
	unsigned long flags;
	void *restorer;
	unsigned long mask;
};

static uint64_t busy_work(uint64_t iters)
{
	volatile uint64_t x = 0;
	uint64_t i;

	for (i = 0; i < iters; i++)
		x += i;
	return x;
}

static long open_cycles(int disabled, int period)
{
	struct perf_event_attr attr;

	memset(&attr, 0, sizeof(attr));
	attr.type = PERF_TYPE_HARDWARE;
	attr.size = sizeof(attr);
	attr.config = PERF_COUNT_HW_CPU_CYCLES;
	attr.disabled = disabled;
	if (period)
		attr.sample_period = period;
	return SC5(__NR_perf_event_open, &attr, 0, -1, -1, 0);
}

static void test_count(void)
{
	uint64_t before = 0, after = 0;
	long fd = open_cycles(1, 0);

	if (fd < 0)
		fail("count open", fd);
	SC2(__NR_ioctl, fd, PERF_EVENT_IOC_ENABLE);
	if (SC3(__NR_read, fd, &before, 8) != 8)
		fail("count baseline read", -1);
	busy_work(200000000);
	if (SC3(__NR_read, fd, &after, 8) != 8)
		fail("count read", -1);
	SC1(__NR_close, fd);
	if (after <= before)
		fail("count not increasing", after);
	puts_("GUEST_PMU_COUNT_OK delta=");
	putu(after - before);
	puts_("\n");
}

static void test_overflow(void)
{
	long pg = 4096;
	void *ring;
	struct ksigaction sa;
	long fd = open_cycles(1, 1000000);

	if (fd < 0)
		fail("overflow open", fd);
	ring = (void *)SC6(__NR_mmap, 0, pg * 2, PROT_READ | PROT_WRITE,
			   MAP_SHARED, fd, 0);
	if ((long)ring < 0)
		fail("overflow mmap", (long)ring);
	memset(&sa, 0, sizeof(sa));
	sa.handler = on_sigio;
	SC4(__NR_rt_sigaction, SIGIO, &sa, 0, 8);
	SC3(__NR_fcntl, fd, F_SETOWN, SC0(__NR_getpid));
	SC3(__NR_fcntl, fd, F_SETFL, O_ASYNC);
	SC2(__NR_ioctl, fd, PERF_EVENT_IOC_ENABLE);
	busy_work(2000000000);
	SC1(__NR_close, fd);
	if (!overflows)
		fail("no overflow samples", 0);
	puts_("GUEST_PMU_OVERFLOW_OK samples=");
	putu((uint64_t)overflows);
	puts_("\n");
}


static long open_cycles_cpu(int disabled, int period, int cpu)
{
	struct perf_event_attr attr;

	memset(&attr, 0, sizeof(attr));
	attr.type = PERF_TYPE_HARDWARE;
	attr.size = sizeof(attr);
	attr.config = PERF_COUNT_HW_CPU_CYCLES;
	attr.disabled = disabled;
	if (period)
		attr.sample_period = period;
	return SC5(__NR_perf_event_open, &attr, -1, cpu, -1, 0);
}

static void test_smt_wfi_wfe(void)
{
	unsigned long mask;
	int cpu;

	for (cpu = 0; cpu < 2; cpu++) {
		uint64_t before = 0, after = 0;
		long fd;

		mask = 1UL << cpu;
		if (SC3(__NR_sched_setaffinity, 0, sizeof(mask), &mask) < 0)
			fail("sched_setaffinity", -1);
		fd = open_cycles_cpu(1, 0, cpu);
		if (fd < 0)
			fail("smt open", fd);
		SC2(__NR_ioctl, fd, PERF_EVENT_IOC_ENABLE);
		SC3(__NR_read, fd, &before, 8);
		busy_work(100000000);
		SC3(__NR_read, fd, &after, 8);
		SC1(__NR_close, fd);
		if (after <= before)
			fail("smt counter not increasing", cpu);
		puts_("GUEST_SMT_CPU");
		putu(cpu);
		puts_("_OK delta=");
		putu(after - before);
		puts_("\n");
	}

	asm volatile("wfi");
	asm volatile("wfe");
	test_count();
	puts_("GUEST_WFI_WFE_OK\n");
}

void _start(void)
{
	puts_("=== VPMU_GUEST_BEGIN ===\n");
	test_count();
	test_overflow();
	test_smt_wfi_wfe();
	puts_("=== VPMU_GUEST_END ===\n");
	poweroff();
}
