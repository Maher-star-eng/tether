# Host unit tests for kicker_core.c, tether_health.h, and tether_kicker.h.
# Uses the host C compiler, not qcc.
# Usage: make -C apps/kicker/test check
CC     ?= cc
CFLAGS ?= -std=c11 -O2 -Wall -Wextra -Werror -Wconversion -I.. -I../../../include

DEPS := test_kicker_core.c ../kicker_core.c ../kicker_core.h \
        ../../../include/tether_health.h ../../../include/tether_kicker.h

test_kicker_core: $(DEPS)
	$(CC) $(CFLAGS) -o $@ test_kicker_core.c ../kicker_core.c

check: test_kicker_core
	./test_kicker_core

clean:
	rm -f test_kicker_core test_kicker_core.exe

.PHONY: check clean
