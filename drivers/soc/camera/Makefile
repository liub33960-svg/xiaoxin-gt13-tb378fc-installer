# SPDX-License-Identifier: BSD-2-Clause-Patent
# OUT is an external build directory; PACKAGE is the pinned upstream package tree.
CXX ?= c++
OUT ?= build
BOARD ?= ../../../boards/zhiyu/board.toml
BOARD_NAME := $(notdir $(patsubst %/,%,$(dir $(BOARD))))
CPPFLAGS += -I. -Itests -I$(OUT) -I../../board/$(BOARD_NAME)/camera -I../../common/rpmh -I../../common/include
CXXFLAGS += -std=c++20 -O2 -Wall -Wextra -Werror -pthread
HEADERS := $(wildcard *.h tests/*.h ../../board/$(BOARD_NAME)/camera/*.h)
.PHONY: test
$(OUT)/ErhaiCameraBoard.h: board-header.py $(BOARD)
	python3 board-header.py $(BOARD) $@
$(OUT)/camera_host: tests/camera_host.cpp $(HEADERS) $(OUT)/ErhaiCameraBoard.h
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) $< -o $@
$(OUT)/camera_sensor_host: tests/camera_sensor_host.cpp $(HEADERS) $(OUT)/ErhaiCameraBoard.h
	$(CXX) $(CPPFLAGS) $(CXXFLAGS) $< -o $@
test: $(OUT)/camera_host $(OUT)/camera_sensor_host
	$(OUT)/camera_sensor_host
	$(OUT)/camera_host
	python3 tests/check-readonly.py
