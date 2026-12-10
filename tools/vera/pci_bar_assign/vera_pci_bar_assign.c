// SPDX-License-Identifier: GPL-2.0
/*
 * Test-only MMIO BAR assignment for a classless hot-added PCI endpoint.
 *
 * The Linux PCI resource allocator deliberately skips devices whose base class
 * is PCI_CLASS_NOT_DEFINED (__dev_sort_resources()), so a hot-added endpoint
 * reporting class 0x000000 never receives MMIO BARs and pci_enable_device()
 * fails with -EINVAL, which in turn makes VFIO_DEVICE_BIND_IOMMUFD fail before
 * any iommufd operation. This module performs the assignment the platform would
 * normally have done, so that an unrelated subsystem (arm-smmu-v3 nested STE)
 * can be exercised through vfio-pci.
 *
 * Only BAR0..ROM are relevant: pci_enable_device_flags() explicitly skips
 * SR-IOV VF BARs ("only skip sriov related"), so those are never touched here.
 *
 * This is a test fixture, not a platform fix: never ship it, and never use a
 * result obtained with it to claim that vfio passthrough works out of the box.
 */

#include <linux/bitops.h>
#include <linux/errno.h>
#include <linux/ioport.h>
#include <linux/module.h>
#include <linux/pci.h>
#include <linux/string.h>
#include <linux/types.h>

static char *bdf;
module_param(bdf, charp, 0400);
MODULE_PARM_DESC(bdf, "Endpoint to assign BARs for, as dddd:bb:dd.f (mandatory)");

static struct pci_dev *target;
static unsigned int assigned_mask;
static u32 saved_lo[PCI_ROM_RESOURCE + 1];
static u32 saved_hi[PCI_ROM_RESOURCE + 1];

static int vera_bar_offset(int index)
{
	return index == PCI_ROM_RESOURCE ? PCI_ROM_ADDRESS
					 : PCI_BASE_ADDRESS_0 + index * 4;
}

/* Restore the config registers before dropping the resource claims, so no BAR
 * is left pointing at an address the kernel may hand to another device. */
static void vera_rollback(struct pci_dev *pdev, unsigned int mask)
{
	int i;

	for (i = PCI_ROM_RESOURCE; i >= 0; i--) {
		struct resource *r = &pdev->resource[i];

		if (!(mask & BIT(i)))
			continue;
		pci_write_config_dword(pdev, vera_bar_offset(i), saved_lo[i]);
		if (r->flags & IORESOURCE_MEM_64)
			pci_write_config_dword(pdev, vera_bar_offset(i) + 4, saved_hi[i]);
		pci_release_resource(pdev, i);
	}
}

/* Called with the rescan/remove lock and the device lock held. */
static int vera_assign_bars(struct pci_dev *pdev)
{
	u16 cmd;
	int i, ret;

	/* Never touch a device the allocator is willing to handle itself. */
	if ((pdev->class >> 8) != PCI_CLASS_NOT_DEFINED) {
		pci_err(pdev, "vera_pci_bar_assign: class %#08x is not classless\n",
			pdev->class);
		return -EOPNOTSUPP;
	}
	if (pdev->driver) {
		pci_err(pdev, "vera_pci_bar_assign: already bound to %s\n",
			pdev->driver->name);
		return -EBUSY;
	}
	pci_read_config_word(pdev, PCI_COMMAND, &cmd);
	if (cmd & PCI_COMMAND_MEMORY) {
		pci_err(pdev, "vera_pci_bar_assign: memory decode already enabled\n");
		return -EBUSY;
	}

	for (i = 0; i <= PCI_ROM_RESOURCE; i++) {
		struct resource *r = &pdev->resource[i];
		int offset = vera_bar_offset(i);

		if (!(r->flags & IORESOURCE_MEM) || !resource_size(r) || r->parent)
			continue;
		/* An unassigned ROM only blocks pci_enable_device() when enabled. */
		if (i == PCI_ROM_RESOURCE && !(r->flags & IORESOURCE_ROM_ENABLE))
			continue;

		pci_read_config_dword(pdev, offset, &saved_lo[i]);
		if (r->flags & IORESOURCE_MEM_64)
			pci_read_config_dword(pdev, offset + 4, &saved_hi[i]);

		ret = pci_assign_resource(pdev, i);
		if (ret) {
			pci_err(pdev, "vera_pci_bar_assign: BAR%d failed: %d\n", i, ret);
			vera_rollback(pdev, assigned_mask);
			assigned_mask = 0;
			return ret;
		}
		/* PCI_FIXED BARs make pci_assign_resource() a no-op success. */
		if (!r->parent || (r->flags & IORESOURCE_UNSET)) {
			pci_err(pdev, "vera_pci_bar_assign: BAR%d still unassigned\n", i);
			vera_rollback(pdev, assigned_mask);
			assigned_mask = 0;
			return -EIO;
		}
		assigned_mask |= BIT(i);
	}
	return 0;
}

static int __init vera_bar_assign_init(void)
{
	unsigned int domain, bus, dev, fn;
	struct pci_dev *pdev;
	bool keep;
	int consumed = 0;
	int ret;

	target = NULL;
	assigned_mask = 0;

	if (!bdf || !*bdf) {
		pr_err("vera_pci_bar_assign: refusing to run without bdf=\n");
		return -EINVAL;
	}
	if (sscanf(bdf, "%x:%x:%x.%x%n", &domain, &bus, &dev, &fn, &consumed) != 4 ||
	    consumed != (int)strlen(bdf) ||
	    domain > 0xffff || bus > 0xff || dev > 0x1f || fn > 7) {
		pr_err("vera_pci_bar_assign: malformed bdf '%s'\n", bdf);
		return -EINVAL;
	}

	/* The device must not be re-scanned, removed or bound while we work. */
	pci_lock_rescan_remove();

	pdev = pci_get_domain_bus_and_slot(domain, bus, PCI_DEVFN(dev, fn));
	if (!pdev) {
		pr_err("vera_pci_bar_assign: %s is not present\n", bdf);
		pci_unlock_rescan_remove();
		return -ENODEV;
	}

	pci_dev_lock(pdev);

	ret = vera_assign_bars(pdev);
	keep = !ret && assigned_mask;

	if (keep) {
		target = pdev;
		pci_info(pdev, "vera_pci_bar_assign: assigned BAR mask %#x\n",
			 assigned_mask);
	} else if (!ret) {
		pci_info(pdev, "vera_pci_bar_assign: BARs already assigned, no action\n");
	}

	pci_dev_unlock(pdev);
	if (!keep)
		pci_dev_put(pdev);
	pci_unlock_rescan_remove();
	return ret;
}

static void __exit vera_bar_assign_exit(void)
{
	/*
	 * Leave the BAR assignments in place: the endpoint may be bound to
	 * vfio-pci with nested translation active, and reclaiming them here
	 * would corrupt that setup. Recovery is a reboot, or an explicit
	 * release once the device is provably idle and unbound.
	 */
	if (target)
		pci_dev_put(target);
	pr_info("vera_pci_bar_assign: unloaded, BAR assignments left in place\n");
}

module_init(vera_bar_assign_init);
module_exit(vera_bar_assign_exit);

MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Test-only MMIO BAR assignment for a classless PCI endpoint");
