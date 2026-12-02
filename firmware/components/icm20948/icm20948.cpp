#include "icm20948.h"

#include "esphome/core/hal.h"
#include "esphome/core/log.h"

#include <cmath>
#include <numbers>

namespace esphome::icm20948 {

ESPHOME_LOG_TAG(TAG, "icm20948");

namespace {

constexpr uint8_t REG_BANK_SEL = 0x7F;

constexpr uint8_t B0_WHO_AM_I = 0x00;
constexpr uint8_t B0_USER_CTRL = 0x03;
constexpr uint8_t B0_LP_CONFIG = 0x05;
constexpr uint8_t B0_PWR_MGMT_1 = 0x06;
constexpr uint8_t B0_PWR_MGMT_2 = 0x07;
constexpr uint8_t B0_I2C_MST_STATUS = 0x17;
constexpr uint8_t B0_ACCEL_XOUT_H = 0x2D;

constexpr uint8_t B2_GYRO_SMPLRT_DIV = 0x00;
constexpr uint8_t B2_GYRO_CONFIG_1 = 0x01;
constexpr uint8_t B2_ACCEL_SMPLRT_DIV_1 = 0x10;
constexpr uint8_t B2_ACCEL_SMPLRT_DIV_2 = 0x11;
constexpr uint8_t B2_ACCEL_CONFIG = 0x14;

constexpr uint8_t B3_I2C_MST_ODR_CONFIG = 0x00;
constexpr uint8_t B3_I2C_MST_CTRL = 0x01;
constexpr uint8_t B3_I2C_SLV0_ADDR = 0x03;
constexpr uint8_t B3_I2C_SLV0_REG = 0x04;
constexpr uint8_t B3_I2C_SLV0_CTRL = 0x05;
constexpr uint8_t B3_I2C_SLV4_ADDR = 0x13;
constexpr uint8_t B3_I2C_SLV4_REG = 0x14;
constexpr uint8_t B3_I2C_SLV4_CTRL = 0x15;
constexpr uint8_t B3_I2C_SLV4_DO = 0x16;
constexpr uint8_t B3_I2C_SLV4_DI = 0x17;

constexpr uint8_t WHO_AM_I_VALUE = 0xEA;
constexpr uint8_t PWR_DEVICE_RESET = 0x80;
constexpr uint8_t PWR_CLKSEL_AUTO = 0x01;
constexpr uint8_t USER_I2C_MST_EN = 0x20;
constexpr uint8_t USER_I2C_MST_RST = 0x02;
constexpr uint8_t LP_I2C_MST_CYCLE = 0x40;
constexpr uint8_t MST_CTRL_STOP_BETWEEN_READS = 0x10;
constexpr uint8_t MST_CTRL_CLK_345KHZ = 0x07;
constexpr uint8_t MST_STATUS_SLV4_DONE = 0x40;
constexpr uint8_t MST_STATUS_SLV4_NACK = 0x10;
constexpr uint8_t SLV_ENABLE = 0x80;
constexpr uint8_t SLV_READ = 0x80;
constexpr uint8_t DLPF_ENABLE = 0x01;

constexpr uint8_t AK09916_ADDR = 0x0C;
constexpr uint8_t AK09916_WIA2 = 0x01;
constexpr uint8_t AK09916_ST1 = 0x10;
constexpr uint8_t AK09916_CNTL2 = 0x31;
constexpr uint8_t AK09916_CNTL3 = 0x32;
constexpr uint8_t AK09916_WIA2_VALUE = 0x09;
constexpr uint8_t AK09916_SOFT_RESET = 0x01;
constexpr uint8_t AK09916_MODE_100HZ = 0x08;
constexpr uint8_t AK09916_ST2_OVERFLOW = 0x08;
/// ST1, six data bytes, one reserved byte, ST2. ST2 must be read to unlatch the
/// data registers, so the mirrored block always runs through it.
constexpr uint8_t AK09916_BLOCK_LEN = 9;
constexpr float AK09916_UT_PER_LSB = 0.15f;

/// ±4 g: headroom over road shock without giving up much resolution.
constexpr uint8_t ACCEL_FS_SEL = 1;
constexpr float ACCEL_LSB_PER_G = 8192.0f;
/// ±500 dps.
constexpr uint8_t GYRO_FS_SEL = 1;
constexpr float GYRO_LSB_PER_DPS = 65.5f;
/// DLPF setting 4 is a ~24 Hz 3 dB bandwidth on both sensors.
constexpr uint8_t ACCEL_DLPFCFG = 4;
constexpr uint8_t GYRO_DLPFCFG = 4;
/// Divider 10: accel 1125/11 = 102 Hz, gyro 1100/11 = 100 Hz.
constexpr uint8_t SAMPLE_RATE_DIV = 10;
/// Aux master rate 1100 / 2^3 = 137.5 Hz, above the magnetometer's 100 Hz.
constexpr uint8_t I2C_MST_ODR = 3;

constexpr float TEMP_LSB_PER_C = 333.87f;
constexpr float TEMP_OFFSET_C = 21.0f;

constexpr size_t MOTION_BLOCK_LEN = 14;
constexpr uint8_t MAG_INIT_ATTEMPTS = 3;
constexpr uint8_t AUX_TIMEOUT_MS = 30;
constexpr uint8_t MAG_FIRST_SAMPLE_MS = 25;

/// Decode a big-endian signed 16-bit register pair.
constexpr int16_t be16(const uint8_t *p) { return static_cast<int16_t>((p[0] << 8) | p[1]); }

/// Decode a little-endian signed 16-bit register pair.
constexpr int16_t le16(const uint8_t *p) { return static_cast<int16_t>((p[1] << 8) | p[0]); }

/// Euclidean length of a 3-vector.
float norm3(const float v[3]) { return std::sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2]); }

}  // namespace

bool ICM20948Component::select_bank_(uint8_t bank) {
  if (this->bank_ == bank)
    return true;
  if (!this->write_byte(REG_BANK_SEL, static_cast<uint8_t>(bank << 4)))
    return false;
  this->bank_ = bank;
  return true;
}

bool ICM20948Component::write_reg_(uint8_t bank, uint8_t reg, uint8_t value) {
  return this->select_bank_(bank) && this->write_byte(reg, value);
}

bool ICM20948Component::read_reg_(uint8_t bank, uint8_t reg, uint8_t *data, size_t len) {
  return this->select_bank_(bank) && this->read_bytes(reg, data, static_cast<uint8_t>(len));
}

bool ICM20948Component::aux_transfer_(uint8_t reg, bool read, uint8_t *value) {
  const uint8_t addr = AK09916_ADDR | (read ? SLV_READ : 0);
  if (!this->write_reg_(3, B3_I2C_SLV4_ADDR, addr) || !this->write_reg_(3, B3_I2C_SLV4_REG, reg))
    return false;
  if (!read && !this->write_reg_(3, B3_I2C_SLV4_DO, *value))
    return false;
  if (!this->write_reg_(3, B3_I2C_SLV4_CTRL, SLV_ENABLE))
    return false;

  for (uint8_t waited = 0; waited < AUX_TIMEOUT_MS; waited++) {
    delay(1);  // NOLINT
    uint8_t status = 0;
    if (!this->read_reg_(0, B0_I2C_MST_STATUS, &status, 1) || (status & MST_STATUS_SLV4_NACK))
      return false;
    if (status & MST_STATUS_SLV4_DONE)
      return !read || this->read_reg_(3, B3_I2C_SLV4_DI, value, 1);
  }
  return false;
}

bool ICM20948Component::setup_motion_() {
  if (!this->write_reg_(0, B0_PWR_MGMT_1, PWR_CLKSEL_AUTO))
    return false;
  delay(30);  // NOLINT
  return this->write_reg_(0, B0_PWR_MGMT_2, 0x00) && this->write_reg_(2, B2_GYRO_SMPLRT_DIV, SAMPLE_RATE_DIV) &&
         this->write_reg_(2, B2_GYRO_CONFIG_1, (GYRO_DLPFCFG << 3) | (GYRO_FS_SEL << 1) | DLPF_ENABLE) &&
         this->write_reg_(2, B2_ACCEL_SMPLRT_DIV_1, 0x00) &&
         this->write_reg_(2, B2_ACCEL_SMPLRT_DIV_2, SAMPLE_RATE_DIV) &&
         this->write_reg_(2, B2_ACCEL_CONFIG, (ACCEL_DLPFCFG << 3) | (ACCEL_FS_SEL << 1) | DLPF_ENABLE);
}

bool ICM20948Component::setup_magnetometer_() {
  if (!this->write_reg_(3, B3_I2C_MST_CTRL, MST_CTRL_STOP_BETWEEN_READS | MST_CTRL_CLK_345KHZ) ||
      !this->write_reg_(0, B0_LP_CONFIG, LP_I2C_MST_CYCLE) || !this->write_reg_(3, B3_I2C_MST_ODR_CONFIG, I2C_MST_ODR) ||
      !this->write_reg_(0, B0_USER_CTRL, USER_I2C_MST_EN))
    return false;
  delay(10);  // NOLINT

  // The aux master is known to come up wedged now and then; a master reset clears it.
  bool found = false;
  for (uint8_t attempt = 0; attempt < MAG_INIT_ATTEMPTS && !found; attempt++) {
    uint8_t id = 0;
    found = this->aux_transfer_(AK09916_WIA2, true, &id) && id == AK09916_WIA2_VALUE;
    if (!found) {
      this->write_reg_(0, B0_USER_CTRL, USER_I2C_MST_EN | USER_I2C_MST_RST);
      delay(10);  // NOLINT
    }
  }
  if (!found)
    return false;

  uint8_t reset = AK09916_SOFT_RESET;
  if (!this->aux_transfer_(AK09916_CNTL3, false, &reset))
    return false;
  delay(10);  // NOLINT
  uint8_t mode = AK09916_MODE_100HZ;
  if (!this->aux_transfer_(AK09916_CNTL2, false, &mode))
    return false;

  if (!this->write_reg_(3, B3_I2C_SLV0_ADDR, AK09916_ADDR | SLV_READ) ||
      !this->write_reg_(3, B3_I2C_SLV0_REG, AK09916_ST1) ||
      !this->write_reg_(3, B3_I2C_SLV0_CTRL, SLV_ENABLE | AK09916_BLOCK_LEN))
    return false;
  // The mirrored block reads all-zero until the first conversion (10 ms) has
  // been fetched by an aux master cycle (7 ms).
  delay(MAG_FIRST_SAMPLE_MS);  // NOLINT
  return true;
}

bool ICM20948Component::read_sample_(Sample &sample) {
  uint8_t raw[MOTION_BLOCK_LEN + AK09916_BLOCK_LEN];
  if (!this->read_reg_(0, B0_ACCEL_XOUT_H, raw, sizeof(raw)))
    return false;

  for (size_t axis = 0; axis < 3; axis++) {
    sample.accel_g[axis] = be16(&raw[2 * axis]) / ACCEL_LSB_PER_G;
    sample.gyro_dps[axis] = be16(&raw[6 + 2 * axis]) / GYRO_LSB_PER_DPS;
  }
  sample.temp_c = be16(&raw[12]) / TEMP_LSB_PER_C + TEMP_OFFSET_C;

  // The AK09916 die is mounted with Y and Z opposed to the accel/gyro axes
  // (datasheet "Orientation of Axes"); negate both to land in the chip frame.
  const uint8_t *mag = &raw[MOTION_BLOCK_LEN];
  sample.mag_ut[0] = le16(&mag[1]) * AK09916_UT_PER_LSB;
  sample.mag_ut[1] = -le16(&mag[3]) * AK09916_UT_PER_LSB;
  sample.mag_ut[2] = -le16(&mag[5]) * AK09916_UT_PER_LSB;
  sample.mag_valid = this->mag_ready_ && !(mag[8] & AK09916_ST2_OVERFLOW);
  return true;
}

void ICM20948Component::setup() {
  if (!this->write_reg_(0, B0_PWR_MGMT_1, PWR_DEVICE_RESET)) {
    this->mark_failed(LOG_STR(ESP_LOG_MSG_COMM_FAIL));
    return;
  }
  delay(100);  // NOLINT
  this->bank_ = 0xFF;

  uint8_t who_am_i = 0;
  if (!this->read_reg_(0, B0_WHO_AM_I, &who_am_i, 1) || who_am_i != WHO_AM_I_VALUE) {
    ESP_LOGE(TAG, "Unexpected WHO_AM_I 0x%02X (expected 0x%02X)", who_am_i, WHO_AM_I_VALUE);
    this->mark_failed(LOG_STR("Wrong chip ID"));
    return;
  }
  if (!this->setup_motion_()) {
    this->mark_failed(LOG_STR(ESP_LOG_MSG_COMM_FAIL));
    return;
  }

  this->mag_ready_ = this->setup_magnetometer_();
  if (!this->mag_ready_) {
    ESP_LOGW(TAG, "AK09916 magnetometer did not come up; continuing with accel/gyro only");
    this->status_set_warning();
  }
}

void ICM20948Component::update() {
  Sample s{};
  if (!this->read_sample_(s)) {
    ESP_LOGW(TAG, "Sample read failed");
    this->status_set_warning();
    return;
  }

  const float accel_norm = norm3(s.accel_g);
  ESP_LOGD(TAG, "a=[%+.3f %+.3f %+.3f]g |a|=%.3f  w=[%+.2f %+.2f %+.2f]dps  T=%.1fC", s.accel_g[0], s.accel_g[1],
           s.accel_g[2], accel_norm, s.gyro_dps[0], s.gyro_dps[1], s.gyro_dps[2], s.temp_c);
  if (!s.mag_valid)
    return;

  // At rest the accel vector points up, so the field's angle below horizontal
  // falls out of the accel/mag dot product: a frame-consistency check that
  // needs no knowledge of where north is.
  const float mag_norm = norm3(s.mag_ut);
  const float dot = s.accel_g[0] * s.mag_ut[0] + s.accel_g[1] * s.mag_ut[1] + s.accel_g[2] * s.mag_ut[2];
  const float dip_deg = std::asin(-dot / (accel_norm * mag_norm)) * (180.0f / std::numbers::pi_v<float>);
  ESP_LOGD(TAG, "m=[%+.1f %+.1f %+.1f]uT |m|=%.1f dip=%.1fdeg", s.mag_ut[0], s.mag_ut[1], s.mag_ut[2], mag_norm,
           dip_deg);
}

void ICM20948Component::dump_config() {
  ESP_LOGCONFIG(TAG, "ICM20948:");
  LOG_I2C_DEVICE(this);
  LOG_UPDATE_INTERVAL(this);
  if (this->is_failed())
    return;
  ESP_LOGCONFIG(TAG,
                "  Accel: +/-4 g, %u Hz\n"
                "  Gyro: +/-500 dps, %u Hz\n"
                "  Magnetometer: %s",
                1125 / (SAMPLE_RATE_DIV + 1), 1100 / (SAMPLE_RATE_DIV + 1),
                this->mag_ready_ ? "AK09916, 100 Hz" : "NOT RESPONDING");
}

}  // namespace esphome::icm20948
