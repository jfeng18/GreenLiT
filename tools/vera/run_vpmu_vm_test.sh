#!/bin/bash
# core vPMU real-VM validation on the Vera DUT.
# Builds a minimal busybox initramfs containing the freestanding guest PMU
# test, boots it under QEMU/KVM with vPMU enabled, and checks the guest
# output. Read-only against the host: no config changes, no reboot.
set -euo pipefail

WORK=${1:-/root/vpmu}
KREL=$(uname -r)
VMLINUZ=/boot/vmlinuz-$KREL

command -v qemu-system-aarch64 >/dev/null || { echo "FAIL: qemu-system-aarch64 not found"; exit 2; }
command -v busybox >/dev/null || { echo "FAIL: busybox not found (dnf install busybox)"; exit 2; }
test -r /dev/kvm || { echo "FAIL: /dev/kvm not available"; exit 2; }
test -r "$VMLINUZ" || { echo "FAIL: $VMLINUZ not readable"; exit 2; }

mkdir -p "$WORK/rootfs/bin" "$WORK/rootfs/proc" "$WORK/rootfs/sys" "$WORK/rootfs/dev"
cp "$(command -v busybox)" "$WORK/rootfs/bin/busybox"
for app in sh mount poweroff; do
  ln -sf busybox "$WORK/rootfs/bin/$app"
done

# Guest test binary: build freestanding if the source tree is present.
SRC=/root/GreenLiT/tools/vera/vpmu_guest_test.c
if test -r "$SRC"; then
  gcc -nostdlib -static -ffreestanding -fno-builtin -O2 \
    -o "$WORK/rootfs/vpmu_guest_test" "$SRC"
else
  test -x "$WORK/vpmu_guest_test" || { echo "FAIL: no guest test source or prebuilt binary"; exit 2; }
  cp "$WORK/vpmu_guest_test" "$WORK/rootfs/vpmu_guest_test"
fi

cat > "$WORK/rootfs/init" <<'EOF'
#!/bin/busybox sh
/bin/busybox --install -s
mount -t proc proc /proc
mount -t sysfs sysfs /sys
echo "=== VPMU_GUEST_BEGIN ==="
/vpmu_guest_test
echo "VPMU_GUEST_RC=$?"
echo "=== VPMU_GUEST_END ==="
poweroff -f
EOF
chmod +x "$WORK/rootfs/init"

# vmlinuz is gzip-compressed on aarch64; QEMU needs the raw Image.
zcat "$VMLINUZ" > "$WORK/Image"
( cd "$WORK/rootfs" && find . | cpio -o -H newc --quiet | gzip ) > "$WORK/initramfs.gz"

qemu-system-aarch64 \
  -M virt -enable-kvm -cpu host,pmu=on \
  -m 2G -smp 2 -nographic -no-reboot \
  -kernel "$WORK/Image" \
  -initrd "$WORK/initramfs.gz" \
  -append "console=ttyAMA0 rdinit=/init" \
  > "$WORK/guest-console.log" 2>&1 || true

cat "$WORK/guest-console.log"

pass=1
for marker in GUEST_PMU_COUNT_OK GUEST_PMU_OVERFLOW_OK; do
  if ! grep -q "$marker" "$WORK/guest-console.log"; then
    echo "MISSING: $marker"
    pass=0
  fi
done
if test "$pass" = 1; then
  echo "VPMU_VM_VALIDATION_PASS: counting and overflow observed inside a real KVM guest"
else
  echo "VPMU_VM_VALIDATION_FAIL: see $WORK/guest-console.log"
fi
test "$pass" = 1
