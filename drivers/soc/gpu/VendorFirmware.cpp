// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "VendorFirmware.h"
#include "NativeAdrenoSha256.h"
#include "StockFirmware.h"
#include <libkern/c++/OSData.h>
#include <string.h>

Adreno830Firmware gpuFirmware[4];
static OSDictionary *owner;

IOReturn retainVendorFirmware(OSDictionary *files)
{
    Adreno830Firmware images[4] = {};
    static_assert(sizeof(images) == sizeof(gpuFirmware));
    static_assert(sizeof(kFiles) / sizeof(kFiles[0]) == sizeof(images) / sizeof(images[0]));
    if (!files || files->getCount() != 4) return kIOReturnBadArgument;
    for (unsigned i = 0; i < 4; ++i) {
        const auto &spec = kFiles[i];
        auto *data = OSDynamicCast(OSData, files->getObject(spec.name));
        if (!data) return kIOReturnBadArgument;
        const unsigned len = data->getLength();
        auto &image = images[i];
        image.bytes = static_cast<const uint8_t *>(data->getBytesNoCopy());
        image.length = len;
        NativeAdrenoSha256::hash(image.bytes, len, image.sha256);
        bool lengthOk = (len == spec.length);
        bool digestOk = lengthOk && !memcmp(image.sha256, spec.digest, sizeof(image.sha256));
        if (!digestOk) {
            for (const auto &alt : kAltFiles) {
                if (strcmp(alt.name, spec.name)) continue;
                if (len == alt.length) {
                    lengthOk = true;
                    if (!memcmp(image.sha256, alt.digest, sizeof(image.sha256))) {
                        digestOk = true;
                        break;
                    }
                }
            }
        }
        if (!lengthOk) return kIOReturnBadArgument;
        if (!digestOk) return kIOReturnBadMedia;
    }
    OSDictionary *expected = nullptr;
    files->retain();
    if (!__atomic_compare_exchange_n(&owner, &expected, files, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
        files->release();
        return kIOReturnExclusiveAccess;
    }
    memcpy(gpuFirmware, images, sizeof(images));
    return kIOReturnSuccess;
}

// Called only when creation of the worker failed, before a GPU access.
void releaseVendorFirmware()
{
    memset(gpuFirmware, 0, sizeof(gpuFirmware));
    OSDictionary *files = __atomic_exchange_n(&owner, nullptr, __ATOMIC_ACQ_REL);
    if (files) files->release();
}
