#pragma once

#include "esphome/components/i2c/i2c.h"
#include "esphome/core/component.h"

#include <cstddef>
#include <cstdint>

namespace esphome::icm20948 {

/// One coherent 9-axis sample, all three sensors in the accel/gyro chip frame
/// (right-handed; +Z out of the package top).
struct Sample {
  float accel_g[3];
  float gyro_dps[3];
  float mag_ut[3];
  float temp_c;
  /// False when the magnetometer is absent or the reading overflowed.
  bool mag_valid;
};

/// ICM-20948 driver. The AK09916 magnetometer sits on the chip's auxiliary bus
/// and is read through the chip's own I2C master, so a sample is one burst read
/// and the same code path survives a later move of the host link to SPI.
class ICM20948Component final : public PollingComponent, public i2c::I2CDevice {
 public:
  /// Reset the chip, verify its identity and start all three sensors.
  void setup() override;
  /// Read one sample and log it.
  void update() override;
  /// Log the static configuration.
  void dump_config() override;

 protected:
  /// Switch the register bank if it differs from the cached one; false on a bus error.
  bool select_bank_(uint8_t bank);
  /// Write one register in the given bank; false on a bus error.
  bool write_reg_(uint8_t bank, uint8_t reg, uint8_t value);
  /// Read `len` consecutive registers from the given bank; false on a bus error.
  bool read_reg_(uint8_t bank, uint8_t reg, uint8_t *data, size_t len);
  /// Run one single-byte transaction with the magnetometer over the auxiliary
  /// bus. Reads land in `*value`; writes send `*value`. False on NACK or timeout.
  bool aux_transfer_(uint8_t reg, bool read, uint8_t *value);
  /// Wake the chip and set accel/gyro range, filter and output rate.
  bool setup_motion_();
  /// Bring up the auxiliary I2C master and start continuous magnetometer reads.
  bool setup_magnetometer_();
  /// Burst-read accel, gyro, temperature and the mirrored magnetometer block.
  bool read_sample_(Sample &sample);

  uint8_t bank_{0xFF};
  bool mag_ready_{false};
};

}  // namespace esphome::icm20948
