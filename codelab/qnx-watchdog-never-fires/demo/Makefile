# Standalone demo tool for the "Why Your QNX Watchdog Never Fires" codelab.
# Leaves drivers/wdt-i6300esb untouched; reuses esb_hw.c and pcimap.c read-only.
#
# QNX build:  source ~/qnx800/qnxsdp-env.sh && make -C codelab/qnx-watchdog-never-fires/demo
# Host test:  make -C codelab/qnx-watchdog-never-fires/demo test-host

QCC      := qcc
TARGET   ?= gcc_ntox86_64
HOST_CC  ?= cc

ESB_DIR  := ../../../drivers/wdt-i6300esb
CMN_DIR  := ../../../drivers/common

QCFLAGS  := -V$(TARGET) -std=gnu11 -O2 -Wall -Wextra -Werror -I$(ESB_DIR) -I$(CMN_DIR)
QLDLIBS  := -lpci

HCFLAGS  := -std=c11 -O2 -Wall -Wextra -Werror -Wconversion -I$(ESB_DIR) -I$(ESB_DIR)/test

all: wdt-lab

wdt-lab: wdt_lab.c $(ESB_DIR)/esb_hw.c $(ESB_DIR)/esb_hw.h $(CMN_DIR)/pcimap.c $(CMN_DIR)/pcimap.h
	$(QCC) $(QCFLAGS) -o $@ wdt_lab.c $(ESB_DIR)/esb_hw.c $(CMN_DIR)/pcimap.c $(QLDLIBS)

test-host: test_wdt_lab_host.c $(ESB_DIR)/esb_hw.c $(ESB_DIR)/test/fake_esb.c
	$(HOST_CC) $(HCFLAGS) -o test-wdt-lab-host test_wdt_lab_host.c $(ESB_DIR)/esb_hw.c $(ESB_DIR)/test/fake_esb.c
	./test-wdt-lab-host

clean:
	rm -f wdt-lab test-wdt-lab-host

.PHONY: all test-host clean
