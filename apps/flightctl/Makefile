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

# Optional, not part of "all": flightctl with the advisory SOFIE predictor (SOFIE-03).
# gen/ is written by tools/sofie/predictor/build_header.sh; obj-ai/ holds the object files.
ai: flightctl-ai

flightctl-ai: $(SRCS) $(HDRS) predictor.cpp predictor.h gen/predictor_model.hxx gen/predictor_config.h
	mkdir -p obj-ai
	set -e; for f in $(SRCS); do $(CC) $(CFLAGS) -DTETHER_PREDICTOR -c -o obj-ai/$${f%.c}.o $$f; done
	$(CC) -V$(TARGET) -std=gnu11 -O2 -c -o obj-ai/sgemm.o ../../tools/sofie/precheck/sgemm.c
	q++ -V$(TARGET) -std=gnu++17 -O2 -Wall -I. -Igen -c -o obj-ai/predictor.o predictor.cpp
	q++ -V$(TARGET) -o $@ obj-ai/*.o $(LDLIBS)

clean:
	rm -f flightctl

.PHONY: all ai clean
