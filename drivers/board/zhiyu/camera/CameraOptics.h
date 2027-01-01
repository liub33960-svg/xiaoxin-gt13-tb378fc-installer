// SPDX-License-Identifier: BSD-2-Clause-Patent
// Lenovo Xiaoxin Pad Pro GT 13 (TB378FC / zhiyu) camera modules (OV13B10 rear, GC08A8 front).
// No OnePlus lens shading tables apply to these optics; shading is left NULL so the ISP skips LSC.
#pragma once
#include "CameraIsp.h"
#include "Sm8750CameraABI.h"

#define ERHAI_CAMERA_CCM {424, -132, -36, -68, 392, -68, -24, -132, 412}

static const ErhaiIspOptics kCameraOptics[] = {
    {kSm8750CameraRear, ERHAI_CAMERA_CCM, {NULL, NULL, NULL, 0u, 0.0f}},
    {kSm8750CameraFront, ERHAI_CAMERA_CCM, {NULL, NULL, NULL, 0u, 0.0f}},
};
