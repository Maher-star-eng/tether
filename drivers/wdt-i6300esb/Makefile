# Build the wdt-i6300esb QNX 8.0 resource manager (/dev/wdt0).
# Usage: source ~/qnx800/qnxsdp-env.sh && make -C drivers/wdt-i6300esb
CC     := qcc
TARGET ?= gcc_ntox86_64
CFLAGS := -V$(TARGET) -std=gnu11 -O2 -Wall -Wextra -Werror -I. -I../common -I../../include
LDLIBS := -lpci -lslog2

SRCS := wdt_qnx.c wdt_core.c esb_hw.c ../common/pcimap.c
HDRS := wdt_core.h esb_hw.h ../common/pcimap.h ../../include/tether_devctl.h

all: wdt-i6300esb

wdt-i6300esb: $(SRCS) $(HDRS)
	$(CC) $(CFLAGS) -o $@ $(SRCS) $(LDLIBS)

clean:
	rm -f wdt-i6300esb

.PHONY: all clean
