<!-- SPDX-License-Identifier: BSD-2-Clause-Patent -->
# Lenovo TB378FC (`zhiyu`) Vendor Firmware Staging Directory

This repository **does not commit or distribute** any proprietary Lenovo or Qualcomm vendor firmware binaries.

Before building locally, extract the required stock firmware from your own Lenovo Xiaoxin Pad Pro GT 13 (`TB378FC`) device or official ZUXOS factory image directory (`NON-HLOS.bin` + `super_7.img` / `vendor.img`) into this directory:

```bash
python3 tools/extract-zuxos-fw.py \
  --images-dir /path/to/TB378_ZUXOS_2.0.10.252_Tool/image \
  --out firmware/vendor/zhiyu
```

Expected files (manifest in `boards/zhiyu/vendor-firmware.toml` and `pins/vendor-firmware.lock.toml`):
- `Adreno830/gen80000_{gmu.bin,sqe.fw,aqe.fw,zap.mbn}`
- `Sm8750Video/vpu35_4v.mbn`
- `WCN7860/{amss20.bin,phy_ucode20.elf,aux_ucode20.elf,bdwlan.elf,regdb.bin,qdss_trace_config_v2.cfg}`
- `novatek/novatek_ts_fw.bin`
- `audio/aw882xx_acf.bin`
- `sensors/{sns_reg_config,config/**}` (extracted from `super_7.img:/etc/sensors` for `drivers/soc/sensors/make-erhai-sensor-pack.py`)
- `SecParti.cfg` (extracted from stock `uefi` / `xbl` if building board UEFI from source)
