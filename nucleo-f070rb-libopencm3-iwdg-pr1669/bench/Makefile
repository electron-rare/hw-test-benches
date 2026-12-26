# Bench firmware for libopencm3 PR 1669: one binary per library clone.
# The libraries must already be built (make -C <clone> TARGETS=stm32/f0).

TOOLCHAIN ?= $(HOME)/.platformio/packages/toolchain-gccarmnoneeabi/bin
CROSS     := $(TOOLCHAIN)/arm-none-eabi-
CC        := $(CROSS)gcc
OBJCOPY   := $(CROSS)objcopy
SIZE      := $(CROSS)size

ROOT      := ..
VARIANTS  := base pr
BUILD     := build

# Identifies the bench source; host/analyze.py checks it.
SRC_SHA   := $(shell shasum -a 256 main.c | cut -c1-16)

ARCH      := -mcpu=cortex-m0 -mthumb -msoft-float
CFLAGS    := $(ARCH) -DSTM32F0 -Os -g -std=c11 -Wall -Wextra -Wshadow -Werror \
             -ffunction-sections -fdata-sections -fno-common

all: $(VARIANTS:%=$(BUILD)/iwdg-%.bin)

$(BUILD):
	mkdir -p $@

define variant_rules
$(BUILD)/iwdg-$(1).elf: main.c nucleo_f070rb.ld Makefile $(ROOT)/lcm3-$(1)/lib/libopencm3_stm32f0.a | $(BUILD)
	$(CC) $(CFLAGS) -I$(ROOT)/lcm3-$(1)/include \
		-DBENCH_VARIANT='"$(1)"' \
		-DBENCH_LIB_SHA='"$$(shell git -C $(ROOT)/lcm3-$(1) rev-parse HEAD)"' \
		-DBENCH_SRC_SHA='"$(SRC_SHA)"' \
		main.c -o $$@ \
		-nostartfiles -Wl,--gc-sections -Wl,-Map=$(BUILD)/iwdg-$(1).map \
		-L$(ROOT)/lcm3-$(1)/lib -Tnucleo_f070rb.ld \
		-lopencm3_stm32f0 -Wl,--start-group -lc -lgcc -lnosys -Wl,--end-group
	$(SIZE) $$@
endef
$(foreach v,$(VARIANTS),$(eval $(call variant_rules,$(v))))

$(BUILD)/%.bin: $(BUILD)/%.elf
	$(OBJCOPY) -O binary $< $@

clean:
	rm -rf $(BUILD)

.PHONY: all clean
.SECONDARY:
