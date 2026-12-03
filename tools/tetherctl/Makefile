# Build tetherctl: QNX 8.0 guest CLI for /dev/tether0 (devp-ivshmem).
# Usage: source ~/qnx800/qnxsdp-env.sh && make -C tools/tetherctl
CC     := qcc
TARGET ?= gcc_ntox86_64
CFLAGS := -V$(TARGET) -std=gnu11 -O2 -Wall -Wextra -Werror -I../../include

all: tetherctl

tetherctl: tetherctl.c ../../include/tether_bridge.h ../../include/tether_devctl.h
	$(CC) $(CFLAGS) -o $@ tetherctl.c

clean:
	rm -f tetherctl

.PHONY: all clean
