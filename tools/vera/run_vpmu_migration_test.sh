#!/bin/bash
# vPMU live-migration validation: migrate a continuously counting guest from
# one QEMU instance to another and require the destination to keep counting
# while the source remains paused. No host config changes or reboot.
set -euo pipefail

WORK=${1:-/root/vpmu-migrate}
KREL=$(uname -r)
VMLINUZ=/boot/vmlinuz-$KREL

command -v qemu-system-aarch64 >/dev/null || { echo "FAIL: qemu-system-aarch64 not found"; exit 2; }
test -r /dev/kvm || { echo "FAIL: /dev/kvm not available"; exit 2; }
test -r "$VMLINUZ" || { echo "FAIL: $VMLINUZ not readable"; exit 2; }

mkdir -p "$WORK/rootfs"
SRC=/root/GreenLiT/tools/vera/vpmu_migrate_test.c
if test -r "$SRC"; then
  gcc -nostdlib -static -ffreestanding -fno-builtin -O2 -o "$WORK/rootfs/init" "$SRC"
else
  test -x /root/vpmu_migrate_test || { echo "FAIL: no migration guest source or binary"; exit 2; }
  cp /root/vpmu_migrate_test "$WORK/rootfs/init"
fi
zcat "$VMLINUZ" > "$WORK/Image"
( cd "$WORK/rootfs" && find . | cpio -o -H newc --quiet | gzip ) > "$WORK/initramfs.gz"

QEMU_BASE=(-M virt -enable-kvm -cpu host,pmu=on -m 2G -smp 2 -nographic -no-reboot
  -kernel "$WORK/Image" -initrd "$WORK/initramfs.gz" -append "console=ttyAMA0 rdinit=/init")

qemu-system-aarch64 "${QEMU_BASE[@]}" \
  -monitor "unix:$WORK/src.mon,server,nowait" > "$WORK/src.log" 2>&1 &
SRC_PID=$!
qemu-system-aarch64 "${QEMU_BASE[@]}" \
  -incoming tcp:127.0.0.1:4444 \
  -monitor "unix:$WORK/dst.mon,server,nowait" > "$WORK/dst.log" 2>&1 &
DST_PID=$!
trap 'kill $SRC_PID $DST_PID 2>/dev/null || true' EXIT

sleep 3
src_before=$(grep -c GUEST_MIGRATE_TICK "$WORK/src.log" || true)
dst_before=$(grep -c GUEST_MIGRATE_TICK "$WORK/dst.log" || true)

python3 - "$WORK" <<'PY'
import socket, sys, time
work = sys.argv[1]
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.connect(work + '/src.mon')
s.sendall(b'migrate tcp:127.0.0.1:4444\n')
time.sleep(1)
try:
    print(s.recv(4096).decode(errors='replace'))
finally:
    s.close()
PY

sleep 3
src_after=$(grep -c GUEST_MIGRATE_TICK "$WORK/src.log" || true)
dst_after=$(grep -c GUEST_MIGRATE_TICK "$WORK/dst.log" || true)
printf 'ticks before: src=%s dst=%s; after: src=%s dst=%s\n' \
  "$src_before" "$dst_before" "$src_after" "$dst_after"

if test "$dst_after" -gt "$dst_before" && test "$src_after" -eq "$src_before"; then
  echo "VPMU_MIGRATION_PASS: destination continued counting while source stayed paused"
else
  echo "VPMU_MIGRATION_FAIL: see $WORK/src.log and $WORK/dst.log"
  exit 1
fi
