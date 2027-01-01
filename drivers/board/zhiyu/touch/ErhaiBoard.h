// SPDX-License-Identifier: BSD-2-Clause-Patent
// Lenovo Xiaoxin Pad Pro GT 13 (TB378FC / zhiyu) NT36526E-THP SPI touch & AP501U pen constants.
// Portrait sensor coordinates: 2190x3504 (raw 21900x35040 in tenths of a pixel) -> 3504x2190 landscape panel.
#pragma once
#include <stdint.h>
#include "TouchBoard.h"

namespace erhai {
using sm8750touchboard::miso, sm8750touchboard::mosi, sm8750touchboard::clk, sm8750touchboard::cs, sm8750touchboard::irq,
    sm8750touchboard::spiMaxHz;
constexpr unsigned panelReset = 98;
constexpr int width = 2190, height = 3504;
constexpr uint16_t penPressureMax = 4095u;
}
