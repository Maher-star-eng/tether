# Build seu-inject: QNX 8.0 fault sender for flightctl.
# Usage: source ~/qnx800/qnxsdp-env.sh && make -C apps/seu-inject
CC     := qcc
TARGET ?= gcc_ntox86_64
CFLAGS := -V$(TARGET) -std=gnu11 -O2 -Wall -Wextra -Werror -I../../include

all: seu-inject

seu-inject: seu_inject.c seu_ramp.h ../../include/tether_fault.h ../../include/tether_health.h \
            ../../include/tether_devctl.h ../../include/tether_bridge.h
	$(CC) $(CFLAGS) -o $@ seu_inject.c

clean:
	rm -f seu-inject

.PHONY: all clean
