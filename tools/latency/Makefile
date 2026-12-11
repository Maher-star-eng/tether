# Build tether-latency for an x86_64 QNX 8.0 guest.
# Usage: source ~/qnx800/qnxsdp-env.sh && make -C tools/latency
CC     := qcc
TARGET ?= gcc_ntox86_64
CFLAGS := -V$(TARGET) -std=gnu11 -O2 -Wall -Wextra -Werror

tether-latency: tether_latency.c
	$(CC) $(CFLAGS) -o $@ tether_latency.c

clean:
	rm -f tether-latency

.PHONY: clean
