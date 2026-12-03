# Build the kill-test programs (gate Nov 28) for an x86_64 QNX 8.0 guest.
# Usage: source ~/qnx800/qnxsdp-env.sh && make -C tools/killtest
# UNTESTED: qcc target name is VERIFY-QNX-05; PCI API names are VERIFY-QNX-01.
CC     := qcc
TARGET ?= gcc_ntox86_64
CFLAGS := -V$(TARGET) -std=gnu11 -O2 -Wall -Wextra -Werror -I../../include -I../../drivers/wdt-i6300esb
LDLIBS := -lpci

all: shm-pingpong wdt-bite clock-tick cfg-width

cfg-width: cfg-width.c pcimap.c pcimap.h
	$(CC) $(CFLAGS) -o $@ cfg-width.c pcimap.c $(LDLIBS)

# The lower-level candidate. Fails to link with SDP 8.0.6 (see cfg-width.c); not part of `all`.
cfg-width-hwlib: cfg-width.c pcimap.c pcimap.h
	$(CC) $(CFLAGS) -DWITH_HWLIB -o $@ cfg-width.c pcimap.c -lpci_hw_common $(LDLIBS)

clock-tick: clock-tick.c
	$(CC) $(CFLAGS) -o $@ clock-tick.c

shm-pingpong: shm-pingpong.c pcimap.c pcimap.h dsummary.h ../../include/tether_bridge.h
	$(CC) $(CFLAGS) -o $@ shm-pingpong.c pcimap.c $(LDLIBS)

wdt-bite: wdt-bite.c pcimap.c pcimap.h ../../drivers/wdt-i6300esb/esb_hw.c ../../drivers/wdt-i6300esb/esb_hw.h
	$(CC) $(CFLAGS) -o $@ wdt-bite.c pcimap.c ../../drivers/wdt-i6300esb/esb_hw.c $(LDLIBS)

clean:
	rm -f shm-pingpong wdt-bite clock-tick cfg-width cfg-width-hwlib

.PHONY: all clean
