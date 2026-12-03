# Build wdtctl: QNX 8.0 guest CLI for /dev/wdt0 (wdt-i6300esb).
# Usage: source ~/qnx800/qnxsdp-env.sh && make -C tools/wdtctl
CC     := qcc
TARGET ?= gcc_ntox86_64
CFLAGS := -V$(TARGET) -std=gnu11 -O2 -Wall -Wextra -Werror -I../../include

all: wdtctl

wdtctl: wdtctl.c ../../include/tether_devctl.h
	$(CC) $(CFLAGS) -o $@ wdtctl.c

clean:
	rm -f wdtctl

.PHONY: all clean
