#pragma once

#include "esphome/components/json/json_util.h"
#include "esphome/core/time.h"

/// Stamp a reading payload with a whole-second UTC `ts`. An unsynced clock
/// leaves the key out, so ingest falls back to receipt time (counted as
/// ts_missing) instead of storing a 1970 epoch. Callers pass `utcnow()`, never
/// `now()`: local time would be mislabelled as Z.
inline void stamp_utc(JsonObject root, esphome::ESPTime utc) {
  if (!utc.is_valid())
    return;
  char buf[21];
  utc.strftime(buf, sizeof(buf), "%Y-%m-%dT%H:%M:%SZ");
  root["ts"] = buf;
}
