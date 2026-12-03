# Host unit tests for bridge_core.c (fake shared memory). Uses the host C compiler, not qcc.
# Usage: make -C drivers/devp-ivshmem/test check
CC     ?= cc
CFLAGS ?= -std=c11 -O2 -Wall -Wextra -Werror -Wconversion -I.. -I../../../include

test_bridge_core: test_bridge_core.c ../bridge_core.c ../bridge_core.h ../../../include/tether_bridge.h ../../../include/tether_devctl.h
	$(CC) $(CFLAGS) -o $@ test_bridge_core.c ../bridge_core.c

check: test_bridge_core
	./test_bridge_core

clean:
	rm -f test_bridge_core test_bridge_core.exe

.PHONY: check clean
