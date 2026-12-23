# mia2ios -- the Xiaomi Mi A2 (jasmine_sprout) XNU bring-up toolchain
#
#   make test        run the test suite
#   make shim        assemble the boot shim into out/bootshim.bin
#   make payload     build an XNUP payload with this phone's command line
#   make bootimg     build an Android boot image for `fastboot boot`
#   make vm          boot the shim in the bring-up VM
#   make preflight   check everything before it goes near the phone
#   make report      print the whole picture
#   make doctor      what this host needs
#   make all         everything, in order

PYTHON  ?= python3
DTB     ?= tests/fixtures/jasmine_sprout-vendor.dtb
OUT     ?= out
MIA     ?= ./mia

.PHONY: all test doctor report shim payload bootimg boardpkg vm preflight-report check clean

all: doctor report test shim payload bootimg boardpkg vm preflight-report

test:
	$(PYTHON) -m unittest discover -s tests -v

doctor:
	$(MIA) doctor

report:
	$(MIA) report $(DTB)

shim: $(OUT)/bootshim.bin

$(OUT)/bootshim.bin: vm/shim.S
	$(MIA) shim --src vm/shim.S --out $@

payload: $(OUT)/payload.bin

$(OUT)/payload.bin: $(OUT)/bootshim.bin
	$(MIA) payload --out $@ kernel=$(OUT)/bootshim.bin \
		--cmdline "$$($(MIA) cmdline $(DTB))"

bootimg: $(OUT)/boot.img

$(OUT)/boot.img: $(OUT)/bootshim.bin
	$(MIA) bootimg --out $@ --kernel $(OUT)/bootshim.bin \
		--dtb $(DTB) --header-version 2 \
		--cmdline "debug=0x8 serial=3"

# Generate the board package the common kernel builds from.  Drop the result into
# arch/arm64/boot/dts/jasmine_sprout/ of oosexgang/hakios-xnu-kernel.
boardpkg: $(OUT)/jasmine_sprout/soc.dtsi

$(OUT)/jasmine_sprout/soc.dtsi: $(DTB)
	$(MIA) boardpkg $(DTB) --out $(OUT)/jasmine_sprout

vm:
	$(MIA) vm --dtb $(DTB) --payload $(OUT)/payload.bin

# Print the report without failing, so `make all` shows the whole pipeline.  The two
# errors it reports today are real and upstream's to fix (docs/PORT-PLAN.md, M2).
preflight-report:
	-$(MIA) preflight --dtb $(DTB) --payload $(OUT)/payload.bin \
		--bootimg $(OUT)/boot.img --shim $(OUT)/bootshim.bin \
		--boardpkg $(OUT)/jasmine_sprout/soc.dtsi

# The gate: this one fails while there are errors, and it is what has to pass before an
# image is handed to `fastboot boot`.
check:
	$(MIA) preflight --dtb $(DTB) --payload $(OUT)/payload.bin \
		--bootimg $(OUT)/boot.img --shim $(OUT)/bootshim.bin

clean:
	rm -rf $(OUT)
