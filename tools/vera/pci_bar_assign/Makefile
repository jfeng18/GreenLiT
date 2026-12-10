obj-m += vera_pci_bar_assign.o

# KDIR must point at a build tree matching the running kernel
# (/lib/modules/$(uname -r)/build on the DUT), never at a guessed source tree.
KDIR ?=

modules:
	test -n "$(KDIR)"
	$(MAKE) -C "$(KDIR)" M=$(CURDIR) modules

clean:
	test -n "$(KDIR)"
	$(MAKE) -C "$(KDIR)" M=$(CURDIR) clean
