# Build the kicker QNX 8.0 watchdog-kicker process.
# Usage: source ~/qnx800/qnxsdp-env.sh && make -C apps/kicker
CC     := qcc
TARGET ?= gcc_ntox86_64
CFLAGS := -V$(TARGET) -std=gnu11 -O2 -Wall -Wextra -Werror -I. -I../../include
LDLIBS := -ltracelog

SRCS := kicker_qnx.c kicker_core.c
HDRS := kicker_core.h \
        ../../include/tether_bridge.h ../../include/tether_devctl.h \
        ../../include/tether_health.h ../../include/tether_kicker.h

all: kicker

kicker: $(SRCS) $(HDRS)
	$(CC) $(CFLAGS) -o $@ $(SRCS) $(LDLIBS)

clean:
	rm -f kicker

.PHONY: all clean
