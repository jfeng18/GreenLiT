# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

HOST_ARCH := $(shell uname -m)
ifeq ($(origin CC), default)
ifeq ($(HOST_ARCH),aarch64)
CC := gcc
else
CC := aarch64-linux-gnu-gcc
endif
endif

CFLAGS += -std=gnu11 -O2 -g -Wall -Wextra -Werror -fPIE
LDFLAGS += -pie

.PHONY: all

all:
	@set -eu; \
	output='$(OUTPUT)'; \
	case "$$output" in \
	/*) ;; \
	*) echo "OUTPUT must be an absolute executable path" >&2; exit 2 ;; \
	esac; \
	output_dir=$$(dirname -- "$$output"); \
	mkdir -p -- "$$output_dir"; \
	build_dir=$$(mktemp -d "$$output_dir/.glt-olympus-pmccntr.XXXXXX"); \
	trap 'rm -rf -- "$$build_dir"' EXIT HUP INT TERM; \
	$(CC) $(CPPFLAGS) $(CFLAGS) -c -o "$$build_dir/probe.o" \
		olympus_pmccntr_probe.c; \
	$(CC) $(LDFLAGS) -o "$$build_dir/olympus_pmccntr_probe" \
		"$$build_dir/probe.o"; \
	mv -f -- "$$build_dir/olympus_pmccntr_probe" "$$output"
