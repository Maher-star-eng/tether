# Build the devp-ivshmem QNX 8.0 resource manager (/dev/tether0).
# Usage: source ~/qnx800/qnxsdp-env.sh && make -C drivers/devp-ivshmem
CC     := qcc
TARGET ?= gcc_ntox86_64
CFLAGS := -V$(TARGET) -std=gnu11 -O2 -Wall -Wextra -Werror -I. -I../common -I../../include
LDLIBS := -lpci -lslog2 -lham

SRCS := ivshmem_qnx.c bridge_core.c ktrace_core.c ../common/pcimap.c
HDRS := bridge_core.h ktrace_core.h ../common/pcimap.h ../../include/tether_bridge.h ../../include/tether_devctl.h ../../include/tether_ktrace.h

all: devp-ivshmem

devp-ivshmem: $(SRCS) $(HDRS)
	$(CC) $(CFLAGS) -o $@ $(SRCS) $(LDLIBS)

clean:
	rm -f devp-ivshmem

.PHONY: all clean
