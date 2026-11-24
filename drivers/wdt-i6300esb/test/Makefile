# Host unit tests for esb_hw.c (fake MMIO). Uses the host C compiler, not qcc.
# Usage: make -C drivers/wdt-i6300esb/test check
CC     ?= cc
CFLAGS ?= -std=c11 -O2 -Wall -Wextra -Werror -Wconversion -I..

test_esb_hw: test_esb_hw.c fake_esb.c ../esb_hw.c ../esb_hw.h fake_esb.h
	$(CC) $(CFLAGS) -I. -o $@ test_esb_hw.c fake_esb.c ../esb_hw.c

check: test_esb_hw
	./test_esb_hw

clean:
	rm -f test_esb_hw test_esb_hw.exe

.PHONY: check clean
