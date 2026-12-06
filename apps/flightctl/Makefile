# Build the flightctl QNX 8.0 flight controller.
# Usage: source ~/qnx800/qnxsdp-env.sh && make -C apps/flightctl
CC     := qcc
TARGET ?= gcc_ntox86_64
CFLAGS := -V$(TARGET) -std=gnu11 -O2 -Wall -Wextra -Werror -I. -I../../include
LDLIBS := -lham -ltracelog -lm

SRCS := flightctl_qnx.c flightctl_core.c hover_ctl.c
HDRS := flightctl_core.h hover_ctl.h \
        ../../include/tether_bridge.h ../../include/tether_devctl.h \
        ../../include/tether_health.h ../../include/tether_fault.h \
        ../../include/tether_kicker.h

all: flightctl

flightctl: $(SRCS) $(HDRS)
	$(CC) $(CFLAGS) -o $@ $(SRCS) $(LDLIBS)

clean:
	rm -f flightctl

.PHONY: all clean
