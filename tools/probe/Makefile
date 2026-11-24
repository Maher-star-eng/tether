# Build pci-probe for an x86_64 QNX 8.0 target.
# Usage: source ~/qnx800/qnxsdp-env.sh && make
# UNTESTED: the qcc target name is VERIFY-QNX-05 in docs/decisions.md.
CC     := qcc
TARGET ?= gcc_ntox86_64
CFLAGS := -V$(TARGET) -std=gnu11 -O2 -Wall -Wextra -Werror
LDLIBS := -lpci

pci-probe: pci-probe.c
	$(CC) $(CFLAGS) -o $@ $< $(LDLIBS)

clean:
	rm -f pci-probe

.PHONY: clean
