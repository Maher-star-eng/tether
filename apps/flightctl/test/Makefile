# Host unit tests for flightctl_core.c, tether_health.h, and tether_fault.h.
# Uses the host C compiler, not qcc.
# Usage: make -C apps/flightctl/test check
CC     ?= cc
CFLAGS ?= -std=c11 -O2 -Wall -Wextra -Werror -Wconversion -I.. -I../../../include
LDLIBS ?= -lm

DEPS := test_flightctl_core.c ../flightctl_core.c ../flightctl_core.h \
        ../hover_ctl.c ../hover_ctl.h \
        ../../../include/tether_bridge.h ../../../include/tether_devctl.h \
        ../../../include/tether_health.h ../../../include/tether_fault.h

test_flightctl_core: $(DEPS)
	$(CC) $(CFLAGS) -o $@ test_flightctl_core.c ../flightctl_core.c ../hover_ctl.c $(LDLIBS)

check: test_flightctl_core
	./test_flightctl_core

clean:
	rm -f test_flightctl_core test_flightctl_core.exe

.PHONY: check clean
