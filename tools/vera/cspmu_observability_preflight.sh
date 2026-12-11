#!/bin/bash
# cspmu observability preflight for the (suspended) filter2/reset test cases.
# Checks whether the symbols and format attributes those cases would rely on
# actually exist and are probe-able on this kernel. Read-only except a
# temporary kprobe registration which is removed immediately.
set -uo pipefail

say() { printf '%-42s %s\n' "$1" "$2"; }

SYMS="nv_cspmu_event_filter2 nv_cspmu_reset_ev_filter pcie_tgt_pmu_reset_ev_filter"
KPROBES=/sys/kernel/debug/tracing/kprobe_events

for sym in $SYMS; do
  if grep -qw "$sym" /proc/kallsyms 2>/dev/null; then
    say "symbol $sym" "present"
  else
    say "symbol $sym" "MISSING (inlined?)"
  fi
done

if test -w "$KPROBES"; then
  if echo 'p:cspmu_preflight nv_cspmu_event_filter2' >> "$KPROBES" 2>/dev/null; then
    say "kprobe nv_cspmu_event_filter2" "attachable"
    echo '-:cspmu_preflight' >> "$KPROBES" 2>/dev/null || \
      echo 'p:cspmu_preflight nv_cspmu_event_filter2' > /dev/null
    sed -i '/cspmu_preflight/d' "$KPROBES" 2>/dev/null || true
  else
    say "kprobe nv_cspmu_event_filter2" "NOT attachable"
  fi
else
  say "kprobe_events" "not writable (debugfs?)"
fi

for dev in /sys/bus/event_source/devices/nvidia_pcie_tgt_pmu*; do
  test -d "$dev" || continue
  say "device $(basename "$dev")" "present"
  for f in "$dev"/format/*; do
    printf '  format %-30s %s\n' "$(basename "$f")" "$(cat "$f")"
  done
done

echo "NOTE: preflight only reports observability; it is not a functional verdict."
